"""The MCP helper speaks enough Streamable HTTP for a client to list and call tools."""

import pytest
from fastapi.testclient import TestClient

from tectum_common import Manifest, McpServer, ToolError, create_module_app, tokens
from tectum_common.mcp import check_arguments

SECRET = "demo-module-secret-for-unit-tests"
MANIFEST = Manifest(name="demo", version="1.0.0", port=4799, tools=("add", "boom", "whoami", "fail"))


def build():
    mcp = McpServer("demo", "1.0.0", instructions="Demo tools.")

    @mcp.tool(
        description="Add two integers.",
        input_schema={
            "type": "object",
            "required": ["a", "b"],
            "additionalProperties": False,
            "properties": {"a": {"type": "integer"}, "b": {"type": "integer"}},
        },
    )
    async def add(args):
        return {"sum": args["a"] + args["b"]}

    @mcp.tool()
    def whoami(args, ctx):
        """Name the caller."""
        return f"you are {ctx.principal.sub}"

    @mcp.tool()
    async def fail(args):
        raise ToolError("source refused the request")

    @mcp.tool()
    async def boom(args):
        raise RuntimeError("secret internal detail")

    app = create_module_app(
        MANIFEST, secret=SECRET, heartbeat=False, configure_logging=False, environ={}
    )
    mcp.mount(app)
    return app


@pytest.fixture
def client():
    with TestClient(build()) as c:
        token, _ = tokens.issue(tokens.derive_signing_key(SECRET), "gateway", "demo")
        c.headers["Authorization"] = f"Bearer {token}"
        yield c


def rpc(client, method, params=None, msg_id=1):
    body = {"jsonrpc": "2.0", "id": msg_id, "method": method}
    if params is not None:
        body["params"] = params
    resp = client.post("/mcp", json=body)
    assert resp.status_code == 200, resp.text
    assert resp.headers["content-type"].startswith("application/json")
    out = resp.json()
    assert out["jsonrpc"] == "2.0" and out["id"] == msg_id
    return out


def test_requires_a_token():
    with TestClient(build()) as anon:
        resp = anon.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"})
        assert resp.status_code == 401 and resp.headers["www-authenticate"].startswith("Bearer")
        assert anon.get("/mcp").status_code == 401


def test_initialize_negotiates_version_and_declares_tools(client):
    result = rpc(client, "initialize", {
        "protocolVersion": "2025-03-26", "capabilities": {},
        "clientInfo": {"name": "t", "version": "0"},
    })["result"]
    assert result["protocolVersion"] == "2025-03-26"
    assert result["capabilities"] == {"tools": {"listChanged": False}}
    assert result["serverInfo"] == {"name": "demo", "version": "1.0.0"}
    assert result["instructions"] == "Demo tools."
    newest = rpc(client, "initialize", {"protocolVersion": "1999-01-01"})["result"]
    assert newest["protocolVersion"] == "2025-06-18"


def test_initialized_notification_is_accepted_with_202(client):
    resp = client.post("/mcp", json={"jsonrpc": "2.0", "method": "notifications/initialized"})
    assert resp.status_code == 202 and resp.content == b""


def test_ping(client):
    assert rpc(client, "ping", msg_id="abc")["result"] == {}


def test_tools_list(client):
    tools = {t["name"]: t for t in rpc(client, "tools/list")["result"]["tools"]}
    assert set(tools) == {"add", "boom", "fail", "whoami"}
    assert tools["add"]["description"] == "Add two integers."
    assert tools["add"]["inputSchema"]["required"] == ["a", "b"]
    assert tools["whoami"]["description"] == "Name the caller."
    assert tools["whoami"]["inputSchema"] == {"type": "object", "properties": {}}


def test_tools_call_returns_text_and_structured_content(client):
    result = rpc(client, "tools/call", {"name": "add", "arguments": {"a": 2, "b": 3}})["result"]
    assert result["isError"] is False
    assert result["structuredContent"] == {"sum": 5}
    assert result["content"] == [{"type": "text", "text": '{"sum": 5}'}]


def test_tool_sees_the_calling_module(client):
    result = rpc(client, "tools/call", {"name": "whoami"})["result"]
    assert result["content"][0]["text"] == "you are gateway"


def test_bad_arguments_and_tool_failures_are_tool_errors_not_protocol_errors(client):
    for args, needle in (
        ({"a": 1}, "missing required argument: b"),
        ({"a": 1, "b": "2"}, "argument b must be of type integer"),
        ({"a": 1, "b": True}, "argument b must be of type integer"),
        ({"a": 1, "b": 2, "c": 3}, "unknown argument: c"),
    ):
        result = rpc(client, "tools/call", {"name": "add", "arguments": args})["result"]
        assert result["isError"] is True and needle in result["content"][0]["text"]
    failed = rpc(client, "tools/call", {"name": "fail"})["result"]
    assert failed["isError"] is True
    assert failed["content"][0]["text"] == "source refused the request"


def test_unexpected_exception_is_contained_and_not_leaked(client):
    result = rpc(client, "tools/call", {"name": "boom"})["result"]
    assert result["isError"] is True
    assert "secret internal detail" not in result["content"][0]["text"]
    assert rpc(client, "ping")["result"] == {}  # still serving


def test_protocol_errors(client):
    assert rpc(client, "tools/call", {"name": "nope"})["error"]["code"] == -32602
    assert rpc(client, "tools/call", {})["error"]["code"] == -32602
    assert rpc(client, "resources/list")["error"]["code"] == -32601
    bad_json = client.post("/mcp", content=b"{not json", headers={"content-type": "application/json"})
    assert bad_json.status_code == 400 and bad_json.json()["error"]["code"] == -32700
    not_rpc = client.post("/mcp", json={"id": 1, "method": "ping"})
    assert not_rpc.json()["error"]["code"] == -32600
    bad_version = client.post(
        "/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
        headers={"MCP-Protocol-Version": "1999-01-01"},
    )
    assert bad_version.status_code == 400


def test_batch_and_get(client):
    resp = client.post("/mcp", json=[
        {"jsonrpc": "2.0", "id": 1, "method": "ping"},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
    ])
    assert [r["id"] for r in resp.json()] == [1, 2]
    assert client.post("/mcp", json=[]).status_code == 400
    get = client.get("/mcp")
    assert get.status_code == 405 and get.headers["allow"] == "POST"


def test_tool_calls_are_counted(client):
    rpc(client, "tools/call", {"name": "add", "arguments": {"a": 1, "b": 1}})
    rpc(client, "tools/call", {"name": "fail"})
    text = client.get("/metrics").text
    assert 'tectum_tool_calls_total{module="demo",status="ok",tool="add"} 1.0' in text
    assert 'tectum_tool_calls_total{module="demo",status="error",tool="fail"} 1.0' in text


def test_mount_refuses_a_manifest_that_disagrees_with_the_tools():
    mcp = McpServer("demo", "1.0.0")

    @mcp.tool()
    def only(args):
        return "x"

    app = create_module_app(
        MANIFEST, secret=SECRET, heartbeat=False, configure_logging=False, environ={}
    )
    with pytest.raises(ValueError, match="manifest.tools"):
        mcp.mount(app)
    with pytest.raises(ValueError, match="already registered"):
        mcp.tool("only")(lambda args: 1)


def test_check_arguments_ignores_what_it_does_not_understand():
    assert check_arguments({"properties": {"x": {"type": ["string", "null"]}}}, {"x": 5}) is None
    assert check_arguments({}, {"anything": 1}) is None
    assert check_arguments({}, [1]) == "arguments must be an object"
    assert check_arguments({"properties": {"n": {"type": "number"}}}, {"n": 1.5}) is None
