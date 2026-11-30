"""The gateway as a whole: a real module behind it, a fake core beside it."""

import asyncio
import contextlib

import httpx
import pytest
from fastapi.testclient import TestClient

from tectum_common import tokens

from helpers_gateway import (
    ECHO_SECRET, GATEWAY_KEY, GATEWAY_SECRET, INIT, MASTER, MCP_HEADERS, SCOPED, Session,
    make_echo_module, rpc,
)


@contextlib.asynccontextmanager
async def running(app):
    """Run the app's lifespan and hand back an httpx client bound to it."""
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://gw") as http:
            yield app.state.gateway, http


# -- authentication at the HTTP layer -------------------------------------------------


@pytest.mark.parametrize("headers,presented", [
    ({}, False),
    ({"Authorization": "Bearer wrong-key-wrong-key-wrong-key"}, True),
    ({"Authorization": "Basic dXNlcjpwYXNz"}, False),
    ({"X-API-Key": GATEWAY_KEY}, False),
])
@pytest.mark.parametrize("method,body", [("POST", INIT), ("POST", rpc("tools/list")),
                                         ("POST", rpc("tools/call", {"name": "echo__echo"})),
                                         ("GET", None), ("DELETE", None)])
def test_unauthenticated_request_is_http_401_never_a_wrapped_error(make_gateway, headers, presented,
                                                                   method, body):
    with TestClient(make_gateway()) as client:
        resp = client.request(method, "/mcp", json=body, headers={**MCP_HEADERS, **headers})
    assert resp.status_code == 401
    challenge = resp.headers["www-authenticate"]
    assert challenge.startswith('Bearer realm="tectum-gateway"')
    assert ('error="invalid_token"' in challenge) is presented
    assert "jsonrpc" not in resp.text and "isError" not in resp.text
    assert "mcp-session-id" not in resp.headers          # no session for strangers
    assert GATEWAY_KEY not in resp.text


def test_key_in_arguments_or_query_is_not_a_credential(make_gateway):
    with TestClient(make_gateway()) as client:
        body = rpc("tools/call", {"name": "echo__echo", "arguments": {"agent_key": GATEWAY_KEY, "text": "x"}})
        assert client.post("/mcp", json=body, headers=MCP_HEADERS).status_code == 401
        assert client.post(f"/mcp?key={GATEWAY_KEY}", json=INIT, headers=MCP_HEADERS).status_code == 401


def test_there_is_no_oauth_surface(make_gateway):
    with TestClient(make_gateway()) as client:
        for path in ("/.well-known/oauth-authorization-server", "/.well-known/oauth-protected-resource",
                     "/oauth/register", "/oauth/authorize", "/oauth/token", "/register", "/token", "/authorize"):
            for method in ("GET", "POST"):
                resp = client.request(method, path, headers=MASTER)
                assert resp.status_code in (404, 405), path
                assert GATEWAY_KEY not in resp.text


def test_status_surface_needs_auth_except_health_and_manifest(make_gateway):
    with TestClient(make_gateway()) as client:
        assert client.get("/health").status_code == 200
        manifest = client.get("/manifest").json()
        assert manifest["name"] == "gateway" and manifest["port"] == 4710
        for path in ("/status", "/tools", "/metrics"):
            anon = client.get(path)
            assert anon.status_code == 401 and anon.headers["www-authenticate"].startswith("Bearer"), path
            assert client.get(path, headers=MASTER).status_code == 200, path
        # a module (pulse) may read status with a core-issued token addressed to the gateway
        token, _ = tokens.issue(tokens.derive_signing_key(GATEWAY_SECRET), "pulse", "gateway")
        assert client.get("/status", headers={"Authorization": f"Bearer {token}"}).status_code == 200
        # ...but that token is not a client credential for tools
        resp = client.post("/mcp", json=INIT, headers={**MCP_HEADERS, "Authorization": f"Bearer {token}"})
        assert resp.status_code == 401
        other, _ = tokens.issue(tokens.derive_signing_key(ECHO_SECRET), "pulse", "echo")
        assert client.get("/status", headers={"Authorization": f"Bearer {other}"}).status_code == 401


# -- modules from the registry -----------------------------------------------------------


async def test_registry_is_read_by_long_poll_so_a_change_is_seen_when_it_happens(make_gateway, core):
    core.registry_rev = "rev-1"
    async with running(make_gateway()) as (gw, http):
        await gw.tick()                       # first read: plain, learns the rev
        assert core.registry_queries[-1] == {} and gw.registry_rev == "rev-1"
        core.add_module("echo")
        core.registry_rev = "rev-2"
        await gw.tick()                       # asks core to hold the reply until rev-1 is history
        assert core.registry_queries[-1] == {"after": "rev-1", "wait_s": "10.0"}
        assert gw.registry_rev == "rev-2" and "echo" in gw.targets.entries
        assert len(gw.targets.entries["echo"].tools) > 0     # tools listed in the same pass
        core.up = False
        await gw.tick()
        assert gw.registry_rev is None        # core away: back to plain reads
    # a core that reports no rev is read on the plain interval
    core.up, core.registry_rev = True, None
    async with running(make_gateway()) as (gw, http):
        await gw.tick()
        await gw.tick()
        assert core.registry_queries[-1] == {} and gw.registry_rev is None


async def test_registered_module_appears_namespaced_and_is_called_with_a_core_token(make_gateway, core):
    core.add_module("echo", tools=("echo", "add", "fail", "whoami"))
    async with running(make_gateway()) as (gw, http):
        await gw.tick()
        s = Session(http, MASTER)
        init = await s.start()
        assert init["capabilities"]["tools"] == {"listChanged": True}
        assert init["serverInfo"]["name"] == "tectum-gateway"
        assert await s.tools() == ["echo__echo", "echo__add", "echo__fail", "echo__whoami"]

        listing = (await s.request("tools/list"))["result"]["tools"]
        add = next(t for t in listing if t["name"] == "echo__add")
        assert add["description"] == "Add two integers." and add["inputSchema"]["required"] == ["a", "b"]

        result = await s.call("echo__add", {"a": 2, "b": 3})
        assert result["isError"] is False and result["structuredContent"] == {"sum": 5}
        assert (await s.call("echo__echo", {"text": "hello"}))["content"][0]["text"] == "hello"
        # the module verified a token addressed to it, issued for the gateway's identity
        assert (await s.call("echo__whoami"))["content"][0]["text"] == "gateway"
        assert ("gateway", "echo") in core.token_requests
        # a tool's own failure passes through as a tool error
        failed = await s.call("echo__fail")
        assert failed["isError"] is True and failed["content"][0]["text"] == "this tool always fails"
        missing = await s.call("echo__nope")
        assert missing["isError"] is True and "unknown tool" in missing["content"][0]["text"]


async def test_module_disappears_when_it_goes_down_and_returns_when_it_is_back(make_gateway, core):
    core.add_module("echo", tools=("echo",))
    async with running(make_gateway()) as (gw, http):
        changes = []
        gw.targets._on_change = lambda: changes.append(len(gw.targets.tools()))
        await gw.tick()
        s = Session(http, MASTER)
        await s.start()
        assert "echo__echo" in await s.tools()

        core.services[0]["status"] = "down"
        await gw.tick()
        assert await s.tools() == []
        gone = await s.call("echo__echo", {"text": "x"})
        assert gone["isError"] is True

        core.services[0]["status"] = "degraded"      # degraded modules stay available
        await gw.tick()
        assert "echo__echo" in await s.tools()

        core.remove_module("echo")
        await gw.tick()
        assert await s.tools() == []
        assert changes == [4, 0, 4, 0]               # one notice per change, none in between
        await gw.tick()
        assert len(changes) == 4


async def test_only_modules_with_tools_and_a_url_are_fronted(make_gateway, core):
    core.add_module("echo")
    core.add_module("core", tools=())
    core.add_module("gateway", tools=("x",))                  # never itself
    core.add_module("worker", url="", tools=("x",))           # portless: nothing to call
    core.add_module("silent", tools=())                       # no tools
    core.add_module("sick", status="unhealthy", tools=("x",))
    async with running(make_gateway()) as (gw, _):
        await gw.tick()
        assert list(gw.targets.entries) == ["echo"]


async def test_core_down_keeps_the_last_known_modules_and_buffers_the_call_log(make_gateway, core):
    core.add_module("echo", tools=("echo",))
    async with running(make_gateway()) as (gw, http):
        await gw.tick()
        s = Session(http, MASTER)
        await s.start()
        assert (await s.call("echo__echo", {"text": "a"}))["isError"] is False   # token now cached

        core.up = False
        await gw.tick()
        assert gw.registry_ok is False and "echo__echo" in await s.tools()
        assert (await s.call("echo__echo", {"text": "b"}))["content"][0]["text"] == "b"
        assert await gw.calls.flush_once() is False
        assert len(gw.calls) == 2 and core.calls == []
        health = (await http.get("/health")).json()
        assert health["ok"] is True and {"registry", "call_log"} <= set(health["degraded"])

        core.up = True
        assert await gw.calls.flush_once() is True
        assert [(c["caller"], c["target"], c["tool"], c["ok"]) for c in core.calls] == [
            ("master", "echo", "echo", True), ("master", "echo", "echo", True)]
        assert all(c["id"] and c["latency_ms"] >= 0 and c["at"] > 0 for c in core.calls)
        await gw.tick()
        assert (await http.get("/health")).json()["degraded"] == []


async def test_every_call_is_logged_with_its_outcome(make_gateway, core):
    core.add_module("echo", tools=("echo", "add", "fail", "whoami"))
    core.config = {"keys": [{"label": "reader", "key_env": "READER_KEY", "namespaces": ["other"]}]}
    async with running(make_gateway()) as (gw, http):
        gw.rt.config.apply_core(core.config)
        await gw.tick()
        s = Session(http, MASTER)
        await s.start()
        await s.call("echo__add", {"a": 1, "b": 1})
        await s.call("echo__fail")
        await s.call("echo__nope")
        r = Session(http, SCOPED)
        await r.start()
        await r.call("echo__add", {"a": 1, "b": 1})
        while len(gw.calls):
            assert await gw.calls.flush_once()
        assert [(c["caller"], c["tool"], c["ok"], c["error_kind"]) for c in core.calls] == [
            ("master", "add", True, None),
            ("master", "fail", False, "tool_error"),
            ("master", "nope", False, "unknown_tool"),
            ("reader", "add", False, "not_permitted"),
        ]
        assert GATEWAY_KEY not in str(core.calls)


async def test_allow_large_is_passed_on_only_for_the_master_key_or_a_key_marked_for_it(make_gateway, core):
    core.add_module("echo", tools=("echo", "add", "fail", "whoami"))
    core.config = {"keys": [{"label": "reader", "key_env": "READER_KEY", "namespaces": ["echo"]}]}
    async with running(make_gateway()) as (gw, http):
        gw.rt.config.apply_core(core.config)
        await gw.tick()
        reader = Session(http, SCOPED)
        await reader.start()
        refused = await reader.call("echo__echo", {"text": "hi", "allow_large": True})
        assert refused["isError"] is True and "allow_large needs the master key" in refused["content"][0]["text"]
        assert (await reader.call("echo__echo", {"text": "hi", "allow_large": False}))["isError"] is False
        assert (await reader.call("echo__echo", {"text": "hi"}))["isError"] is False
        master = Session(http, MASTER)
        await master.start()
        assert (await master.call("echo__echo", {"text": "hi", "allow_large": True}))["isError"] is False
        # the owner marks the scoped key: now it may
        gw.rt.config.apply_core({"keys": [{"label": "reader", "key_env": "READER_KEY",
                                           "namespaces": ["echo"], "allow_large": True}]})
        await gw.tick()
        allowed = Session(http, SCOPED)
        await allowed.start()
        assert (await allowed.call("echo__echo", {"text": "hi", "allow_large": True}))["isError"] is False
        while len(gw.calls):
            assert await gw.calls.flush_once()
        assert ("reader", "echo", False, "not_permitted") in [
            (c["caller"], c["tool"], c["ok"], c["error_kind"]) for c in core.calls]


# -- scoped keys ------------------------------------------------------------------------


async def test_scoped_key_sees_and_reaches_only_its_namespaces(make_gateway, core, router):
    router.routes["other.test"] = httpx.ASGITransport(
        app=make_echo_module("other", secret="other-module-secret-0123456789abcdef"))
    core.add_module("echo", tools=("echo",))
    core.add_module("other", tools=("echo",))
    core.config = {"keys": [{"label": "reader", "key_env": "READER_KEY", "namespaces": ["other"]}]}
    async with running(make_gateway()) as (gw, http):
        gw.rt.config.apply_core(core.config)
        await gw.tick()
        master, reader = Session(http, MASTER), Session(http, SCOPED)
        await master.start()
        await reader.start()
        assert {t.split("__")[0] for t in await master.tools()} == {"echo", "other"}
        assert {t.split("__")[0] for t in await reader.tools()} == {"other"}
        assert (await reader.call("other__echo", {"text": "ok"}))["isError"] is False
        denied = await reader.call("echo__echo", {"text": "no"})
        assert denied["isError"] is True
        # told the same as for a tool that does not exist: namespaces cannot be probed
        absent = await reader.call("echo__nonexistent")
        assert absent["content"][0]["text"].replace("nonexistent", "echo") == denied["content"][0]["text"]
        assert "unknown tool" in denied["content"][0]["text"]
        # scoped keys do not open the status surface
        assert (await http.get("/status", headers=SCOPED)).status_code == 403
        status = (await http.get("/status", headers=MASTER)).json()
        assert status["auth"]["scoped_keys"] == ["reader"]
        assert "scoped-key" not in str(status)


# -- limits ------------------------------------------------------------------------------


async def test_rate_limit_is_per_caller_per_target(make_gateway, core, router):
    router.routes["other.test"] = httpx.ASGITransport(
        app=make_echo_module("other", secret="other-module-secret-0123456789abcdef"))
    core.add_module("echo", tools=("echo",))
    core.add_module("other", tools=("echo",))
    core.config = {"rate_limit_rpm": 3,
                   "keys": [{"label": "reader", "key_env": "READER_KEY", "namespaces": ["echo", "other"]}]}
    async with running(make_gateway()) as (gw, http):
        gw.rt.config.apply_core(core.config)
        await gw.tick()
        master, reader = Session(http, MASTER), Session(http, SCOPED)
        await master.start()
        await reader.start()
        outcomes = [(await master.call("echo__echo", {"text": "x"}))["isError"] for _ in range(5)]
        assert outcomes == [False, False, False, True, True]
        limited = await master.call("echo__echo", {"text": "x"})
        assert "rate limit" in limited["content"][0]["text"]
        assert (await master.call("other__echo", {"text": "x"}))["isError"] is False   # other target
        assert (await reader.call("echo__echo", {"text": "x"}))["isError"] is False    # other caller


async def test_breaker_opens_on_a_dead_target_and_closes_when_it_recovers(make_gateway, core, router):
    core.add_module("echo", tools=("echo",))
    core.config = {"breaker": {"threshold": 3, "reset_s": 30}}
    async with running(make_gateway()) as (gw, http):
        gw.rt.config.apply_core(core.config)
        await gw.tick()
        now = [0.0]
        gw.breaker._clock = lambda: now[0]
        s = Session(http, MASTER)
        await s.start()
        router.down.add("echo.test")
        texts = [(await s.call("echo__echo", {"text": "x"}))["content"][0]["text"] for _ in range(5)]
        assert all("unreachable" in t for t in texts[:3])
        assert all("unavailable" in t and "retry in" in t for t in texts[3:])   # failing fast now
        assert "echo" in (await http.get("/status", headers=MASTER)).json()["breakers"]

        router.down.clear()
        assert (await s.call("echo__echo", {"text": "x"}))["isError"] is True   # still open
        now[0] += 31
        assert (await s.call("echo__echo", {"text": "back"}))["content"][0]["text"] == "back"
        assert (await http.get("/status", headers=MASTER)).json()["breakers"] == {}
        while len(gw.calls):
            await gw.calls.flush_once()
        kinds = [c["error_kind"] for c in core.calls]
        assert kinds == ["unreachable"] * 3 + ["circuit_open"] * 3 + [None]


async def test_a_tool_error_does_not_trip_the_breaker(make_gateway, core):
    core.add_module("echo", tools=("echo", "add", "fail", "whoami"))
    async with running(make_gateway()) as (gw, http):
        await gw.tick()
        s = Session(http, MASTER)
        await s.start()
        for _ in range(6):
            assert (await s.call("echo__fail"))["isError"] is True
        assert gw.breaker.state() == {}
        assert (await s.call("echo__echo", {"text": "fine"}))["isError"] is False


# -- external targets ---------------------------------------------------------------------


async def test_external_mcp_peer_with_header_from_env_and_rest_target(make_gateway, core, router):
    seen = {}

    def peer(request: httpx.Request) -> httpx.Response:
        import json
        seen["auth"] = request.headers.get("x-api-key")
        msg = json.loads(request.content)
        if msg.get("method") == "initialize":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": msg["id"], "result": {
                "protocolVersion": "2025-06-18", "capabilities": {}, "serverInfo": {"name": "p", "version": "1"}}},
                headers={"Mcp-Session-Id": "peer-session"})
        if "id" not in msg:
            return httpx.Response(202)
        if msg["method"] == "tools/list":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": msg["id"], "result": {"tools": [
                {"name": "lookup", "description": "Look something up", "inputSchema": {"type": "object"}}]}})
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": msg["id"], "result": {
            "content": [{"type": "text", "text": "from the peer"}], "isError": False}})

    def api(request: httpx.Request) -> httpx.Response:
        raw = request.url.raw_path.decode().split("?")[0]     # as sent on the wire
        return httpx.Response(200, json={"path": raw, "q": request.url.params.get("q")})

    router.routes["peer.test"] = httpx.MockTransport(peer)
    router.routes["api.test"] = httpx.MockTransport(api)
    core.config = {"external": [
        {"name": "peer", "url": "https://peer.test/mcp", "headers_env": {"X-API-Key": "PEER_TOKEN"}},
        {"name": "search", "kind": "rest", "url": "http://api.test",
         "tools": [{"name": "query", "path": "/find/{kind}", "params": {"q": "{q}"},
                    "args": {"kind": {"type": "string"}, "q": {"type": "string"}}}]},
        {"name": "locked", "url": "https://peer.test/mcp", "headers_env": {"X-API-Key": "UNSET_VARIABLE"}},
        {"name": "inline", "url": "https://peer.test/mcp", "headers": {"X-API-Key": "pasted-secret"}},
        {"name": "shell", "kind": "ssh", "host": "h", "user": "u"},
    ]}
    async with running(make_gateway()) as (gw, http):
        gw.rt.config.apply_core(core.config)
        await gw.tick()
        s = Session(http, MASTER)
        await s.start()
        assert await s.tools() == ["peer__lookup", "search__query"]
        assert (await s.call("peer__lookup"))["content"][0]["text"] == "from the peer"
        assert seen["auth"] == "peer-token-value"
        found = await s.call("search__query", {"kind": "a/b", "q": "tea"})
        assert found["structuredContent"] == {"path": "/find/a%2Fb", "q": "tea"}

        status = (await http.get("/status", headers=MASTER)).json()
        problems = " | ".join(status["problems"])
        assert "UNSET_VARIABLE" in problems and "inline" in problems and "known_hosts" in problems
        assert "pasted-secret" not in str(status) and "peer-token-value" not in str(status)
        assert status["targets"]["peer"]["source"] == "external"


async def test_homeassistant_target_and_a_peer_behind_a_host_header(make_gateway, core, router):
    seen = {}

    def hass(request: httpx.Request) -> httpx.Response:
        seen["hass_auth"] = request.headers.get("authorization")
        return httpx.Response(200, json=[{"entity_id": "sensor.outside", "state": "4.5", "attributes": {}}])

    def peer(request: httpx.Request) -> httpx.Response:
        import json
        seen["host"] = request.headers.get("host")
        msg = json.loads(request.content)
        if msg.get("method") == "initialize":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": msg["id"], "result": {
                "protocolVersion": "2025-06-18", "capabilities": {}, "serverInfo": {"name": "p", "version": "1"}}})
        if "id" not in msg:
            return httpx.Response(202)
        if msg["method"] == "tools/call":
            seen.setdefault("called", []).append(msg["params"]["name"])
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": msg["id"], "result": {
                "content": [{"type": "text", "text": "ok"}], "isError": False}})
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": msg["id"], "result": {"tools": [
            {"name": "list_sites"}, {"name": "restart_device"}, {"name": "set_client_block"}]}})

    router.routes["hass.test"] = httpx.MockTransport(hass)
    router.routes["proxy.test"] = httpx.MockTransport(peer)
    core.config = {"external": [
        {"name": "home", "kind": "homeassistant", "url": "https://hass.test:8123", "token_env": "TECTUM_HA_TOKEN"},
        {"name": "net", "url": "http://proxy.test/mcp", "static_headers": {"Host": "net-mcp.internal.test"},
         "deny_tools": ["restart_*", "set_*"]},
        {"name": "badfilter", "url": "http://proxy.test/mcp", "allow_tools": "list_*"},
        {"name": "nas", "kind": "synology", "url": "https://nas.test:5001",
         "username_env": "NAS_USER", "password_env": "UNSET_VARIABLE"},
    ]}
    async with running(make_gateway(environ={"TECTUM_HA_TOKEN": "ha-token-value", "NAS_USER": "reader"})) as (gw, http):
        gw.rt.config.apply_core(core.config)
        await gw.tick()
        s = Session(http, MASTER)
        await s.start()
        # no call_service on home; the peer's changing tools are filtered out
        assert sorted(await s.tools()) == ["home__get_state", "home__list_states", "net__list_sites"]
        assert (await s.call("net__list_sites"))["isError"] is False
        hidden = await s.call("net__restart_device", {"id": "x"})
        assert hidden["isError"] is True and "unknown tool" in hidden["content"][0]["text"]
        assert seen["called"] == ["list_sites"]                       # the denied call never left the gateway
        states = (await s.call("home__list_states", {"domain": "sensor"}))["structuredContent"]
        assert states["total"] == 1 and seen["hass_auth"] == "Bearer ha-token-value"
        assert seen["host"] == "net-mcp.internal.test"
        status = (await http.get("/status", headers=MASTER)).json()
        assert status["targets"]["home"]["kind"] == "homeassistant" and "nas" not in status["targets"]
        assert status["targets"]["net"]["deny_tools"] == ["restart_*", "set_*"]
        assert "badfilter" not in status["targets"] and "allow_tools" in " | ".join(status["problems"])
        assert "UNSET_VARIABLE" in " | ".join(status["problems"]) and "ha-token-value" not in str(status)


async def test_external_targets_are_off_unless_configured(make_gateway, core):
    async with running(make_gateway()) as (gw, http):
        await gw.tick()
        assert gw.targets.entries == {} and gw.settings.external == ()
        status = (await http.get("/status", headers=MASTER)).json()
        assert status["targets"] == {} and status["auth"] == {"lan": "keyed", "scoped_keys": [], "access": False,
                                                          "edge": "refusing everything"}


# -- configuration and boot ------------------------------------------------------------------


async def test_config_arrives_from_core_and_changes_apply_without_restart(make_gateway, core):
    core.config = {"rate_limit_rpm": 7}
    async with running(make_gateway()) as (gw, _):
        assert gw.bucket.rpm == 120
        await gw.rt.heartbeater.beat_once()          # first contact: config fetched
        await gw.tick()
        assert gw.bucket.rpm == 7 and core.heartbeats >= 1
        core.config, core.config_rev = {"rate_limit_rpm": 9, "call_timeout_s": 5}, "r2"
        await gw.rt.heartbeater.beat_once()
        await gw.tick()
        assert gw.bucket.rpm == 9 and gw.dispatcher.call_timeout_s == 5


async def test_timeouts_per_target_and_per_tool(make_gateway, core):
    import asyncio

    core.add_module("echo", tools=("echo", "add"))
    core.config = {"call_timeout_s": 30, "timeouts": {"echo": 40, "echo__add": 90}}
    async with running(make_gateway()) as (gw, http):
        gw.rt.config.apply_core(core.config)
        await gw.tick()
        d = gw.dispatcher
        assert (d.timeout_for("echo", "echo"), d.timeout_for("echo", "add"), d.timeout_for("other", "x")) == (40, 90, 30)
        # the peer's own HTTP timeout never undercuts the longest call allowed to it
        assert gw.targets.entries["echo"].target.timeout_s == 95
        status = (await http.get("/status", headers=MASTER)).json()
        assert status["limits"]["timeouts"] == {"echo": 40, "echo__add": 90}

        # the limit that applies is the tool's: a slow add survives where a slow echo is cut off
        d.timeouts = {"echo": 0.05, "echo__add": 5}
        real = gw.targets.entries["echo"].target.call

        async def slow(tool, arguments):
            await asyncio.sleep(0.3)
            return await real(tool, arguments)

        gw.targets.entries["echo"].target.call = slow
        s = Session(http, MASTER)
        await s.start()
        assert (await s.call("echo__add", {"a": 1, "b": 2}))["isError"] is False
        cut = await s.call("echo__echo", {"text": "a"})
        assert cut["isError"] is True and "did not answer within" in cut["content"][0]["text"]
        assert "may still be going on" in cut["content"][0]["text"]

        # a config change reaches the dispatcher and the peers already built
        core.config, core.config_rev = {"timeouts": {"echo": 200}}, "r3"
        gw.rt.config.apply_core(core.config)
        await gw.tick()
        assert d.timeout_for("echo", "add") == 200 and gw.targets.entries["echo"].target.timeout_s == 205


def test_boot_fails_naming_the_variable():
    from tectum_common import MissingSetting
    from tectum_common.settings import BadSetting
    from tectum_gateway.app import create_gateway_app

    good = {"TECTUM_MODULE_SECRET": "gw-module-s7" * 4, "TECTUM_GATEWAY_KEY": "gw-key-k8" * 5}
    for missing in good:
        with pytest.raises(MissingSetting, match=missing):
            create_gateway_app(environ={**good, missing: ""}, configure_logging=False)
    with pytest.raises(BadSetting, match="TECTUM_GATEWAY_KEY"):
        create_gateway_app(environ={**good, "TECTUM_GATEWAY_KEY": "short"}, configure_logging=False)
    with pytest.raises(BadSetting, match="TECTUM_GATEWAY_KEY"):
        create_gateway_app(environ={**good, "TECTUM_GATEWAY_KEY": "gw-module-s7" * 4}, configure_logging=False)


def test_gateway_does_not_hold_the_root_key_or_db_password():
    from tectum_gateway.app import create_gateway_app

    app = create_gateway_app(environ={"TECTUM_MODULE_SECRET": "gw-module-s7" * 4, "TECTUM_GATEWAY_KEY": "gw-key-k8" * 5},
                             configure_logging=False)
    assert app.state.tectum.db is None   # no database access at all


async def test_an_unreadable_tectum_yaml_shows_on_the_gateway_not_just_in_cores_log(make_gateway, core):
    """The gateway's external targets come from tectum.yaml. With core unable to read it the
    gateway runs on its defaults (no external targets): it says so under degraded."""
    core.config = {"external": [{"name": "unifi", "url": "http://unifi.test/mcp"}]}
    core.config_status = 503
    async with running(make_gateway()) as (gw, http):
        await gw.rt._on_core_up()
        health = (await http.get("/health")).json()
        assert "config" in health["degraded"] and "permission_denied" in health["config_problem"]
        core.config_status = 200
        await gw.rt._on_core_up()
        assert "config" not in (await http.get("/health")).json()["degraded"]
