"""Gateway test doubles: a fake core and a transport that routes by host, all in-process.

Imported by name (the tests directory is put on sys.path by conftest.py): each
module's tests live in a directory called `tests`, so they cannot be packages.

`echo` is a real module built on tectum_common (with real token verification),
reached through httpx.ASGITransport, so the gateway -> module leg is exercised
for real. Nothing here opens a socket except the loopback server in the SDK test.
"""

import json
import time

import httpx

from tectum_common import Manifest, McpServer, ToolError, create_module_app, tokens

GATEWAY_KEY = "master-key-for-gateway-tests-0123456789"
GATEWAY_SECRET = "gateway-module-secret-0123456789abcdef"
ECHO_SECRET = "echo-module-secret-0123456789abcdefgh"
ROOT = "root-key-for-fake-core-0123456789abcdef"
SCOPED_KEY = "scoped-key-reader-0123456789abcdefgh"
SECRETS = {"gateway": GATEWAY_SECRET, "echo": ECHO_SECRET, "other": "other-module-secret-0123456789abcdef"}
MASTER = {"Authorization": f"Bearer {GATEWAY_KEY}"}
SCOPED = {"Authorization": f"Bearer {SCOPED_KEY}"}
ENV = {"READER_KEY": SCOPED_KEY, "PEER_TOKEN": "peer-token-value"}


def make_echo_module(name="echo", secret=ECHO_SECRET, extra_tool=False):
    tool_names = ["echo", "add", "fail", "whoami"] + (["extra"] if extra_tool else [])
    manifest = Manifest(name=name, version="1.0.0", port=4799, tools=tuple(tool_names))
    mcp = McpServer(name, "1.0.0")

    @mcp.tool(description="Echo the text back.",
              input_schema={"type": "object", "required": ["text"],
                            "properties": {"text": {"type": "string"}}})
    async def echo(args):
        return args["text"]

    @mcp.tool(description="Add two integers.",
              input_schema={"type": "object", "required": ["a", "b"],
                            "properties": {"a": {"type": "integer"}, "b": {"type": "integer"}}})
    async def add(args):
        return {"sum": args["a"] + args["b"]}

    @mcp.tool(description="Always fails.")
    async def fail(args):
        raise ToolError("this tool always fails")

    @mcp.tool(description="Who does the module think is calling?")
    async def whoami(args, ctx):
        return ctx.principal.sub

    if extra_tool:
        @mcp.tool(description="Appears in a later version.")
        async def extra(args):
            return "extra"

    app = create_module_app(manifest, secret=secret, heartbeat=False, configure_logging=False, environ={})
    mcp.mount(app)
    return app


class FakeCore:
    """Speaks the slices of core the gateway uses: /token, /registry, /config, /call-log, heartbeat."""

    def __init__(self):
        self.up = True
        self.services = []
        self.config = {}
        self.config_rev = "r1"
        self.call_batches = []
        self.call_log_status = 201
        self.token_requests = []
        self.heartbeats = 0
        self.config_status = 200          # 503: core cannot read tectum.yaml
        self.registry_rev = None          # set to make /registry report a rev (a core that long-polls)
        self.registry_queries = []        # query parameters of every /registry read

    def add_module(self, name, status="up", url=None, tools=("echo",), version="1.0.0", instance=None):
        self.services.append({
            "name": name, "instance": instance or f"{name}-1", "status": status,
            "url": url if url is not None else f"http://{name}.test:4799", "version": version,
            "manifest": {"name": name, "version": version, "port": 4799, "tools": list(tools)},
        })

    def remove_module(self, name):
        self.services = [s for s in self.services if s["name"] != name]

    @property
    def calls(self):
        return [e for batch in self.call_batches for e in batch]

    def handle(self, request: httpx.Request) -> httpx.Response:
        if not self.up:
            raise httpx.ConnectError("core is down", request=request)
        path, auth = request.url.path, request.headers.get("authorization", "")
        if path == "/token":
            module = next((n for n, s in SECRETS.items() if auth == f"Bearer {s}"), None)
            if module is None:
                return httpx.Response(401)
            aud = json.loads(request.content)["aud"]
            self.token_requests.append((module, aud))
            key = tokens.derive_signing_key(ROOT if aud == "core" else SECRETS.get(aud, "unknown-" + aud))
            token, claims = tokens.issue(key, module, aud, ttl_s=300)
            return httpx.Response(200, json={"token": token, "expires_at": claims["exp"], "ttl_s": 300})
        try:
            claims = tokens.verify(tokens.derive_signing_key(ROOT), auth.removeprefix("Bearer "), "core")
        except tokens.TokenError:
            return httpx.Response(401)
        if path == "/registry":
            self.registry_queries.append(dict(request.url.params))
            body = {"services": self.services, "persisted": True}
            if self.registry_rev is not None:
                body["rev"] = self.registry_rev
            return httpx.Response(200, json=body)
        if path == "/registry/heartbeat":
            self.heartbeats += 1
            return httpx.Response(200, json={"ok": True, "config_rev": self.config_rev})
        if path == "/config/gateway":
            if self.config_status != 200:
                return httpx.Response(self.config_status,
                                      json={"detail": "config unavailable: permission_denied"})
            return httpx.Response(200, json={"name": "gateway", "config": self.config, "present": True})
        if path == "/call-log":
            if claims["sub"] != "gateway":
                return httpx.Response(403)
            if self.call_log_status != 201:
                return httpx.Response(self.call_log_status)
            entries = json.loads(request.content)["entries"]
            self.call_batches.append(entries)
            return httpx.Response(201, json={"received": len(entries), "inserted": len(entries)})
        return httpx.Response(404)


class Router(httpx.AsyncBaseTransport):
    """Dispatch by host to a sub-transport; an unknown host is unreachable."""

    def __init__(self, routes):
        self.routes = dict(routes)
        self.down = set()

    async def handle_async_request(self, request):
        host = request.url.host
        transport = self.routes.get(host)
        if transport is None or host in self.down:
            raise httpx.ConnectError(f"no route to {host}", request=request)
        return await transport.handle_async_request(request)


def rpc(method, params=None, msg_id=1):
    body = {"jsonrpc": "2.0", "id": msg_id, "method": method}
    if params is not None:
        body["params"] = params
    return body


INIT = rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                          "clientInfo": {"name": "pytest", "version": "0"}})
MCP_HEADERS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}


class Session:
    """A minimal MCP client over an httpx client bound to the gateway app."""

    def __init__(self, http, auth):
        self.http = http
        self.headers = {**MCP_HEADERS, **auth}

    async def start(self):
        resp = await self.http.post("/mcp", json=INIT, headers=self.headers)
        assert resp.status_code == 200, resp.text
        self.headers["Mcp-Session-Id"] = resp.headers["mcp-session-id"]
        self.headers["MCP-Protocol-Version"] = resp.json()["result"]["protocolVersion"]
        note = await self.http.post("/mcp", json={"jsonrpc": "2.0", "method": "notifications/initialized"},
                                    headers=self.headers)
        assert note.status_code == 202
        return resp.json()["result"]

    async def request(self, method, params=None):
        resp = await self.http.post("/mcp", json=rpc(method, params, msg_id=int(time.time() * 1000) % 100000),
                                    headers=self.headers)
        assert resp.status_code == 200, resp.text
        return resp.json()

    async def tools(self):
        return [t["name"] for t in (await self.request("tools/list"))["result"]["tools"]]

    async def call(self, name, arguments=None):
        return (await self.request("tools/call", {"name": name, "arguments": arguments or {}}))["result"]
