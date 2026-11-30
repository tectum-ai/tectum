import json

import httpx
import pytest

from tectum_gateway.connectors import McpPeer, OpenApiTarget, RestTarget, SshTarget, TargetError
from tectum_gateway.connectors.mcp_peer import parse_rpc_body
from tectum_gateway.connectors.openapi import parse_spec, snake
from tectum_gateway.connectors.rest import fill, schema_for


def client(handler):
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def ok(msg, result, **headers):
    return httpx.Response(200, json={"jsonrpc": "2.0", "id": msg["id"], "result": result}, headers=headers)


# -- MCP peer -------------------------------------------------------------------------------


class Peer:
    """A scripted MCP server with sessions that it can forget."""

    def __init__(self):
        self.sessions, self.inits, self.calls, self.auth_seen = set(), 0, [], []
        self.reject_auth_once = False
        self.status = None
        self.sse = False

    def __call__(self, request):
        if request.method == "DELETE":
            self.sessions.discard(request.headers.get("mcp-session-id"))
            return httpx.Response(200)
        self.auth_seen.append(request.headers.get("authorization"))
        if self.status:
            return httpx.Response(self.status)
        msg = json.loads(request.content)
        if msg.get("method") == "initialize":
            self.inits += 1
            sid = f"s{self.inits}"
            self.sessions.add(sid)
            return ok(msg, {"protocolVersion": "2025-06-18", "capabilities": {},
                            "serverInfo": {"name": "peer", "version": "1"}}, **{"Mcp-Session-Id": sid})
        if request.headers.get("mcp-session-id") not in self.sessions:
            return httpx.Response(404)
        if "id" not in msg:
            return httpx.Response(202)
        if self.reject_auth_once:
            self.reject_auth_once = False
            return httpx.Response(401)
        if msg["method"] == "tools/list":
            cursor = (msg.get("params") or {}).get("cursor")
            if cursor is None:
                return ok(msg, {"tools": [{"name": "one", "description": "first",
                                           "inputSchema": {"type": "object", "required": ["x"]},
                                           "annotations": {"readOnlyHint": True}}], "nextCursor": "p2"})
            return ok(msg, {"tools": [{"name": "two"}, {"bad": "entry"}]})
        if msg["method"] == "tools/call":
            self.calls.append(msg["params"])
            if msg["params"]["name"] == "nope":
                return httpx.Response(200, json={"jsonrpc": "2.0", "id": msg["id"],
                                                 "error": {"code": -32602, "message": "unknown tool: nope"}})
            if msg["params"]["name"] == "crash":
                return httpx.Response(200, json={"jsonrpc": "2.0", "id": msg["id"],
                                                 "error": {"code": -32603, "message": "boom"}})
            result = {"content": [{"type": "text", "text": "done"}], "isError": False}
            if self.sse:
                body = f"event: message\r\ndata: {json.dumps({'jsonrpc': '2.0', 'id': msg['id'], 'result': result})}\r\n\r\n"
                return httpx.Response(200, text=body, headers={"content-type": "text/event-stream"})
            return ok(msg, result)
        return httpx.Response(400)


async def test_peer_handshake_paging_and_passthrough():
    peer = Peer()

    async def headers():
        return {"Authorization": "Bearer t1"}

    target = McpPeer("peer", "http://peer.test/mcp", client(peer), headers=headers)
    tools = await target.list_tools()
    assert [(t.name, t.description) for t in tools] == [("one", "first"), ("two", "")]
    assert tools[0].input_schema == {"type": "object", "required": ["x"]}
    assert tools[0].annotations == {"readOnlyHint": True}
    assert tools[1].input_schema == {"type": "object", "properties": {}}
    result = await target.call("one", {"x": 1})
    assert result == {"content": [{"type": "text", "text": "done"}], "isError": False}
    assert peer.calls == [{"name": "one", "arguments": {"x": 1}}]
    assert peer.inits == 1 and set(peer.auth_seen) == {"Bearer t1"}
    await target.close()
    assert peer.sessions == set()


async def test_peer_session_loss_is_repaired_once_and_sse_bodies_are_read():
    peer = Peer()
    target = McpPeer("peer", "http://peer.test/mcp", client(peer))
    await target.call("one", {})
    peer.sessions.clear()                      # the peer restarted
    peer.sse = True
    assert (await target.call("one", {}))["content"][0]["text"] == "done"
    assert peer.inits == 2


async def test_peer_auth_refusal_drops_the_token_and_retries_once():
    peer, dropped = Peer(), []
    target = McpPeer("peer", "http://peer.test/mcp", client(peer), on_unauthorized=lambda: dropped.append(1))
    await target.list_tools()
    peer.reject_auth_once = True
    assert (await target.call("one", {}))["isError"] is False
    assert dropped == [1]
    peer.status = 403
    with pytest.raises(TargetError) as err:
        await target.call("one", {})
    assert err.value.kind == "upstream_auth" and len(dropped) == 2


@pytest.mark.parametrize("fault,kind", [
    (lambda r: httpx.Response(503), "upstream_error"),
    (lambda r: (_ for _ in ()).throw(httpx.ConnectError("x", request=r)), "unreachable"),
    (lambda r: (_ for _ in ()).throw(httpx.ReadTimeout("x", request=r)), "timeout"),
    (lambda r: httpx.Response(200, text="<html>"), "upstream_error"),
    (lambda r: httpx.Response(200, text="event: x\n\n", headers={"content-type": "text/event-stream"}), "upstream_error"),
])
async def test_peer_transport_faults_are_classified(fault, kind):
    target = McpPeer("peer", "http://peer.test/mcp", client(fault))
    with pytest.raises(TargetError) as err:
        await target.list_tools()
    assert err.value.kind == kind and "peer" in err.value.message


async def test_peer_jsonrpc_errors_are_split_into_callers_fault_and_peers_fault():
    target = McpPeer("peer", "http://peer.test/mcp", client(Peer()))
    with pytest.raises(TargetError) as err:
        await target.call("nope", {})
    assert err.value.kind == "rejected"        # does not count against the breaker
    with pytest.raises(TargetError) as err:
        await target.call("crash", {})
    assert err.value.kind == "upstream_error"


def test_parse_rpc_body():
    assert parse_rpc_body("application/json", '{"result": {}}') == {"result": {}}
    assert parse_rpc_body("application/json", "  ") == {}
    stream = 'data: {"method":"notifications/progress"}\n\ndata: {"id":1,\ndata: "result":{"a":1}}\n\n'
    assert parse_rpc_body("text/event-stream", stream) == {"id": 1, "result": {"a": 1}}
    with pytest.raises(TargetError):
        parse_rpc_body("application/json", "[1]")


# -- REST -----------------------------------------------------------------------------------


def test_fill_and_schema():
    assert fill("{n}", {"n": 5}) == 5                                  # type survives
    assert fill("/items/{id}/x", {"id": "a/b c"}, encode=True) == "/items/a%2Fb%20c/x"
    assert fill({"q": "{query}", "fixed": 1, "l": ["{query}!"]}, {"query": "tea"}) == {
        "q": "tea", "fixed": 1, "l": ["tea!"]}
    with pytest.raises(TargetError) as err:
        fill("{missing}", {})
    assert err.value.kind == "rejected"
    with pytest.raises(TargetError):
        fill("{0}{", {})
    assert schema_for({"a": {"type": "integer"}, "b": {"default": 1}, "c": "string"}) == {
        "type": "object", "required": ["a", "c"],
        "properties": {"a": {"type": "integer"}, "b": {"default": 1, "type": "string"}, "c": {"type": "string"}}}


REST = {"url": "http://api.test/", "tools": [
    {"name": "get_item", "path": "/items/{id}", "params": {"verbose": "{verbose}"},
     "args": {"id": {"type": "string"}, "verbose": {"type": "boolean", "default": False}}},
    {"name": "create", "method": "post", "path": "/items", "body": {"name": "{name}", "qty": "{qty}"},
     "headers": {"X-Trace": "{name}"}, "args": {"name": {}, "qty": {"type": "integer"}}},
]}


async def test_rest_target():
    seen = []

    def api(request):
        seen.append(request)
        if request.url.path == "/items/missing":
            return httpx.Response(404, text="no such item")
        if request.url.path == "/items/broken":
            return httpx.Response(502)
        if request.method == "POST":
            return httpx.Response(200, text="created")
        return httpx.Response(200, json={"id": 7})

    target = RestTarget("api", REST, client(api), {"Authorization": "Bearer from-env"})
    tools = {t.name: t for t in await target.list_tools()}
    assert tools["get_item"].input_schema["required"] == ["id"]
    assert tools["get_item"].annotations == {"readOnlyHint": True}
    assert tools["create"].annotations == {"readOnlyHint": False}

    got = await target.call("get_item", {"id": "../admin"})
    assert got["structuredContent"] == {"id": 7} and got["isError"] is False
    assert seen[0].url.raw_path == b"/items/..%2Fadmin?verbose=false"       # no path escape
    assert seen[0].headers["authorization"] == "Bearer from-env"

    made = await target.call("create", {"name": "tea", "qty": 3})
    assert made["content"][0]["text"] == "created"
    assert json.loads(seen[1].content) == {"name": "tea", "qty": 3} and seen[1].headers["x-trace"] == "tea"

    missing = await target.call("get_item", {"id": "missing"})
    assert missing["isError"] is True and "HTTP 404" in missing["content"][0]["text"]
    with pytest.raises(TargetError) as err:
        await target.call("get_item", {"id": "broken"})
    assert err.value.kind == "upstream_error"
    with pytest.raises(TargetError) as err:
        await target.call("get_item", {})
    assert err.value.kind == "rejected"
    with pytest.raises(TargetError):
        await target.call("nope", {})


def test_rest_config_errors():
    c = client(lambda r: httpx.Response(200))
    for bad in ({"url": "ftp://x", "tools": [{"name": "a"}]}, {"url": "http://x"},
                {"url": "http://x", "tools": [{"name": "a", "method": "TRACE"}]}):
        with pytest.raises(ValueError):
            RestTarget("api", bad, c)


# -- OpenAPI -----------------------------------------------------------------------------------

SPEC = {
    "openapi": "3.0.0", "servers": [{"url": "/v1"}],
    "paths": {
        "/pets/{petId}": {
            "parameters": [{"name": "petId", "in": "path", "required": True, "schema": {"type": "integer"}}],
            "get": {"operationId": "getPetById", "summary": "Get a pet",
                    "parameters": [{"name": "fields", "in": "query", "description": "which fields"}]},
            "delete": {"operationId": "deletePet"},
        },
        "/pets": {
            "post": {"operationId": "create-pet", "requestBody": {"content": {"application/json": {"schema": {
                "type": "object", "required": ["name"],
                "properties": {"name": {"type": "string"}, "tag": {"type": "string"}}}}}}},
            "get": {"summary": "List pets"},
        },
    },
}


def test_parse_spec_and_snake():
    assert snake("getPetById") == "get_pet_by_id" and snake("create-pet") == "create_pet"
    parsed = {t.name: (o, t) for o, t in parse_spec(SPEC)}
    assert set(parsed) == {"get_pet_by_id", "delete_pet", "create_pet", "get_pets"}
    op, tool = parsed["get_pet_by_id"]
    assert (op.method, op.path_params, op.query_params) == ("GET", ["petId"], ["fields"])
    assert tool.input_schema["required"] == ["petId"] and tool.description == "Get a pet"
    assert tool.input_schema["properties"]["fields"] == {"type": "string", "description": "which fields"}
    assert parsed["create_pet"][1].input_schema["required"] == ["name"]
    assert parsed["delete_pet"][1].annotations == {"readOnlyHint": False}
    assert parse_spec({"paths": "nonsense"}) == [] and parse_spec({}) == []


async def test_openapi_target():
    seen = []

    def api(request):
        seen.append(request)
        if request.url.path.endswith("openapi.json"):
            return httpx.Response(200, json=SPEC)
        return httpx.Response(200, json={"ok": True})

    target = OpenApiTarget("pets", {"spec_url": "http://pets.test/api/openapi.json",
                                    "include": ["get_*", "create_*"]}, client(api), {"X-Key": "k"})
    assert sorted(t.name for t in await target.list_tools()) == ["create_pet", "get_pet_by_id", "get_pets"]
    await target.call("get_pet_by_id", {"petId": "7/../8", "fields": "name"})
    assert seen[-1].url.raw_path == b"/v1/pets/7%2F..%2F8?fields=name" and seen[-1].headers["x-key"] == "k"
    await target.call("create_pet", {"name": "Rex", "ignored": 1})
    assert seen[-1].method == "POST" and json.loads(seen[-1].content) == {"name": "Rex"}
    with pytest.raises(TargetError) as err:
        await target.call("delete_pet", {"petId": 1})          # filtered out by include
    assert err.value.kind == "rejected"
    with pytest.raises(TargetError):
        await target.call("get_pet_by_id", {})

    down = OpenApiTarget("pets", {"spec_url": "http://pets.test/openapi.json"},
                         client(lambda r: httpx.Response(500)))
    with pytest.raises(TargetError) as err:
        await down.list_tools()
    assert err.value.kind == "upstream_error"
    with pytest.raises(ValueError):
        OpenApiTarget("pets", {}, client(api))


# -- SSH ------------------------------------------------------------------------------------------


def ssh(options=None, password=None):
    ran = []

    async def runner(command, stdin, timeout_s):
        ran.append((command, stdin))
        return (3, "partial", "it broke") if "false" in command else (0, f"ran: {command}", "")

    opts = {"host": "box", "user": "op", "allowed_commands": ["docker ps( -a)?", "uptime", "sudo systemctl status \\w+", "false"],
            **(options or {})}
    return SshTarget("box", opts, password, runner=runner), ran


async def test_ssh_allow_list_matches_the_whole_command():
    target, ran = ssh()
    assert (await target.call("exec", {"command": "docker ps -a"}))["content"][0]["text"] == "ran: docker ps -a"
    for blocked in ("docker ps -a; rm -rf /", "docker ps && reboot", "docker ps | sh", "uptime `id`",
                    "uptime $(id)", "docker ps -a extra", "docker rm x", "xuptime", "uptime\nreboot",
                    "uptime > /etc/passwd"):
        with pytest.raises(TargetError) as err:
            await target.call("exec", {"command": blocked})
        assert err.value.kind == "blocked", blocked
    assert [c for c, _ in ran] == ["docker ps -a"]
    failed = await target.call("exec", {"command": "false"})
    assert failed["isError"] is True and failed["content"][0]["text"].startswith("[exit 3]")
    with pytest.raises(TargetError) as err:
        await target.call("exec", {})
    assert err.value.kind == "rejected"


async def test_ssh_with_no_patterns_runs_nothing():
    target, ran = ssh({"allowed_commands": []})
    with pytest.raises(TargetError) as err:
        await target.call("exec", {"command": "uptime"})
    assert err.value.kind == "blocked" and ran == []


async def test_ssh_tools_and_docker_shortcuts_are_opt_in():
    plain, _ = ssh()
    assert [t.name for t in await plain.list_tools()] == ["exec"]
    with pytest.raises(TargetError):
        await plain.call("docker_ps", {})
    target, ran = ssh({"docker": True, "docker_sudo": True})
    assert [t.name for t in await target.list_tools()] == ["exec", "docker_ps", "docker_logs"]
    assert "box" not in json.dumps([t.description for t in await target.list_tools()])  # no host names in tool text
    await target.call("docker_logs", {"container": "web-1", "tail": 20})
    assert ran[-1][0] == "sudo docker logs web-1 --tail 20"
    for bad in ("web; reboot", "$(id)", "", "-rf"):
        with pytest.raises(TargetError):
            await target.call("docker_logs", {"container": bad})
    with pytest.raises(TargetError):
        await target.call("docker_logs", {"container": "web", "tail": "many"})


async def test_ssh_password_goes_to_sudo_on_stdin_never_on_the_command_line():
    target, ran = ssh(password="pw-from-env")
    await target.call("exec", {"command": "sudo systemctl status nginx"})
    command, stdin = ran[-1]
    assert command == "sudo -S -p '' systemctl status nginx" and stdin == "pw-from-env\n"
    assert "pw-from-env" not in command and "pw-from-env" not in json.dumps(target.describe())


def test_ssh_requires_host_key_checking_unless_explicitly_waived():
    base = {"host": "box", "user": "op", "allowed_commands": ["uptime"]}
    with pytest.raises(ValueError, match="known_hosts"):
        SshTarget("box", base)
    assert SshTarget("box", {**base, "known_hosts": "/etc/kh"}).describe()["host_key_checked"] is True
    assert SshTarget("box", {**base, "insecure_skip_host_key_check": True}).describe()["host_key_checked"] is False
    with pytest.raises(ValueError):
        SshTarget("box", {"host": "box"})
    with pytest.raises(ValueError, match="bad pattern"):
        SshTarget("box", {**base, "known_hosts": "/kh", "allowed_commands": ["("]})
