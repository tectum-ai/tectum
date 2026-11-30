"""Open LAN on every module (docs/LAN.md), with no LAN, GPU or database.

For core, gateway, fetch, memory, reason, sense, arbiter and pulse, built with
TECTUM_LAN=open:

* a brand-new caller sending no headers at all gets the same answer as a labelled
  one, on the module's API and on its /mcp: never refused, never degraded;
* a stale or wrong key is not refused either; admin routes answer too;
* a request carrying a Cloudflare header is refused (421) on the LAN listener, in
  either mode;
* with TECTUM_LAN=keyed (the default) the same request with no key is refused (401);
* direct LAN calls are recorded for the call log, labelled `lan:<name>` or
  `lan@<source address>`;
* no reply ever carries the root key, the gateway's master key or a module secret.
"""

from __future__ import annotations

import contextlib
import json
from pathlib import Path

import httpx
import pytest

from tectum_common.lan import CALLER_HEADER

ROOT_KEY = "lan-test-root-key-" + "r" * 30
GATEWAY_KEY = "lan-test-gateway-master-key-" + "g" * 30
GATEWAY_SECRET = "lan-test-gateway-secret-" + "s" * 30
UNREACHABLE = {"CORE_URL": "http://127.0.0.1:1", "DATABASE_HOST": "127.0.0.1", "DATABASE_PORT": "1"}
NOBODY: dict[str, str] = {}
LABELLED = {CALLER_HEADER: "brand-new-app"}
STALE_KEY = {"Authorization": "Bearer a-key-nobody-ever-issued-0000000000"}
CF_HEADERS = [{"Cf-Access-Jwt-Assertion": "x.y.z"}, {"Cf-Connecting-Ip": "203.0.113.7"},
              {"CF-Ray": "8a1b2c3d4e5f-LHR"}]
MCP_HEADERS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
# Values that differ between two identical requests made a moment apart.
VOLATILE = {"token", "expires_at", "age_s", "last_seen", "first_seen", "at", "now", "generated_at",
            "uptime_s", "took_ms", "latency_ms", "elapsed_ms", "ts", "time"}


def rpc(method, params=None):
    body = {"jsonrpc": "2.0", "id": 1, "method": method}
    if params is not None:
        body["params"] = params
    return body


TOOLS_LIST = ("POST", "/mcp", rpc("tools/list"))
INITIALIZE = ("POST", "/mcp", rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                                 "clientInfo": {"name": "curl", "version": "0"}}))


class DownPool:
    """A connection pool whose database is down: fails at once instead of after 5 s."""

    async def open(self, *a, **kw):
        return None

    async def close(self, *a, **kw):
        return None

    def connection(self, *a, **kw):
        from psycopg_pool import PoolTimeout
        raise PoolTimeout("database down (test)")

    def __getattr__(self, name):
        if name.startswith("__"):
            raise AttributeError(name)
        async def unavailable(*a, **kw):
            from psycopg_pool import PoolTimeout
            raise PoolTimeout("database down (test)")
        return unavailable


def _core(environ, tmp_path):
    from tectum_core.app import create_core_app
    from tectum_core.config_store import ConfigStore
    from tectum_core.db import PostgresDatabase

    config = tmp_path / "tectum.yaml"
    config.write_text("core: {token_ttl_s: 120}\n")
    db = PostgresDatabase(host="127.0.0.1", port=1, user="tectum", password="unused-" + "x" * 20,
                          dbname="tectum", migrations_dir=tmp_path)
    return create_core_app(root_key=ROOT_KEY, config=ConfigStore(config), db=db, run_keeper=False,
                           configure_logging=False, module_secrets={"fetch": "fetch-secret-" + "f" * 30},
                           environ={**environ, "TECTUM_LAN_HOST": "tectum-host.example"})


def _gateway(environ, tmp_path):
    from tectum_gateway.app import create_gateway_app
    return create_gateway_app(gateway_key=GATEWAY_KEY, secret=GATEWAY_SECRET,
                              environ={**UNREACHABLE, **environ}, run_loops=False,
                              configure_logging=False, heartbeat=False)


def _fetch(environ, tmp_path):
    from tectum_fetch.api import create_app
    from tectum_fetch.config import Env
    from tectum_fetch.testing import BASE_ENV
    return create_app(Env(), environ={**BASE_ENV, **UNREACHABLE, **environ}, pool=DownPool(),
                      background=False, heartbeat=False)


def _memory(environ, tmp_path):
    from tectum_memory.api import create_app
    from tectum_memory.config import Env
    from tectum_memory.testing import BASE_ENV
    return create_app(Env(), environ={**BASE_ENV, **UNREACHABLE, **environ}, pool=DownPool(),
                      background=False, heartbeat=False)


def _reason(environ, tmp_path):
    from tectum_reason.api import create_app
    from tectum_reason.config import Env
    from tectum_reason.testing import BASE_ENV
    return create_app(Env(), environ={**BASE_ENV, **UNREACHABLE, **environ}, pool=DownPool(),
                      background=False, heartbeat=False)


def _sense(environ, tmp_path):
    from tectum_sense.api import create_app
    from tectum_sense.config import Env
    from tectum_sense.testing import BASE_ENV
    return create_app(Env(), environ={**BASE_ENV, **UNREACHABLE, "TECTUM_SENSE_SYSLOG_PORT": "0", **environ},
                      pool=DownPool(), background=False, heartbeat=False)


def _arbiter(environ, tmp_path):
    from tectum_arbiter.api import create_app
    from tectum_arbiter.config import Env
    from tectum_arbiter.testing import COMFY, MODULE_SECRET, OLLAMA, FakeHost
    fake = FakeHost()
    env = {"TECTUM_MODULE_SECRET": MODULE_SECRET, **UNREACHABLE,
           "TECTUM_ARBITER__ENDPOINT": json.dumps({"name": "local", "kind": "ollama", "url": OLLAMA}),
           "TECTUM_ARBITER__COMFYUI": json.dumps({"url": COMFY}), **environ}
    return create_app(Env(), environ=env, probe_transport=fake.transport, runner=fake.run,
                      background=False, heartbeat=False)


def _pulse(environ, tmp_path):
    from tectum_pulse.app import create_app
    from tectum_pulse.config import Env
    from tectum_pulse.testing import ENVIRON
    backend = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(503)))
    return create_app(Env(), environ={**ENVIRON, **UNREACHABLE, **environ}, http_client=backend, heartbeat=False)


# name -> (factory, requests that answer the same for anyone, a route that needs a key when keyed)
MODULES = {
    "core": (_core, [("GET", "/registry", None), ("GET", "/registry/core", None), ("GET", "/config", None),
                     ("GET", "/config/fetch", None), ("POST", "/token", {"aud": "fetch", "sub": "fetch"})],
             ("GET", "/registry", None)),
    "gateway": (_gateway, [INITIALIZE, ("GET", "/status", None), ("GET", "/tools", None)],
                ("GET", "/status", None)),
    "fetch": (_fetch, [INITIALIZE, TOOLS_LIST, ("GET", "/fetch/1", None),
                       ("POST", "/classify", {"query": "what is a bridge"})], TOOLS_LIST),
    "memory": (_memory, [INITIALIZE, TOOLS_LIST, ("GET", "/memory", None),
                         ("POST", "/memory/recall", {"query": "bridges"})], TOOLS_LIST),
    "reason": (_reason, [INITIALIZE, TOOLS_LIST, ("GET", "/runs", None), ("GET", "/models", None)],
               TOOLS_LIST),
    "sense": (_sense, [INITIALIZE, TOOLS_LIST, ("GET", "/events/stats", None), ("GET", "/events", None)],
              TOOLS_LIST),
    "arbiter": (_arbiter, [INITIALIZE, TOOLS_LIST, ("GET", "/state", None)], ("GET", "/state", None)),
    "pulse": (_pulse, [("GET", "/status", None), ("GET", "/calls", None)], ("GET", "/status", None)),
}


def scrub(value):
    if isinstance(value, dict):
        return {k: scrub(v) for k, v in value.items() if k not in VOLATILE}
    if isinstance(value, list):
        return [scrub(v) for v in value]
    return value


def answer(resp: httpx.Response):
    try:
        body = scrub(resp.json())
    except ValueError:
        body = "<html>" if resp.headers.get("content-type", "").startswith("text/html") else resp.text
    return resp.status_code, resp.headers.get("location"), body


@contextlib.asynccontextmanager
async def serving(name, environ, tmp_path):
    app = MODULES[name][0](environ, tmp_path)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=("192.0.2.10", 5000)),
                                     base_url=f"http://{name}.test") as client:
            yield app, client


async def send(client, request, headers):
    method, path, body = request
    hdrs = {**(MCP_HEADERS if path == "/mcp" else {}), **headers}
    return await client.request(method, path, json=body, headers=hdrs)


@pytest.mark.parametrize("name", sorted(MODULES))
async def test_a_caller_nobody_has_heard_of_gets_the_same_answers_as_a_labelled_one(name, tmp_path):
    async with serving(name, {"TECTUM_LAN": "open"}, tmp_path) as (app, client):
        for request in MODULES[name][1]:
            nobody = await send(client, request, NOBODY)
            labelled = await send(client, request, LABELLED)
            stale = await send(client, request, STALE_KEY)
            assert nobody.status_code not in (401, 403, 421, 429), (name, request[:2], nobody.text[:200])
            assert answer(nobody) == answer(labelled) == answer(stale), (name, request[:2])
            if name == "pulse":   # no login on an open LAN
                assert "/login" not in (nobody.headers.get("location") or "")


@pytest.mark.parametrize("name", sorted(MODULES))
async def test_with_keyed_lan_the_same_request_needs_a_key(name, tmp_path):
    async with serving(name, {}, tmp_path) as (app, client):
        resp = await send(client, MODULES[name][2], NOBODY)
        if name == "pulse":
            assert resp.status_code == 303 and "/login" in resp.headers["location"]
        else:
            assert resp.status_code == 401


@pytest.mark.parametrize("mode", ["open", "keyed"])
@pytest.mark.parametrize("name", sorted(MODULES))
async def test_the_lan_listener_refuses_anything_that_came_through_cloudflare(name, mode, tmp_path):
    async with serving(name, {"TECTUM_LAN": mode}, tmp_path) as (app, client):
        for cf in CF_HEADERS:
            for request in (("GET", "/health", None), MODULES[name][2]):
                resp = await send(client, request, cf)
                assert resp.status_code == 421, (name, cf, request[:2])
                assert resp.json()["error"] == "edge_request_on_lan_listener"


@pytest.mark.parametrize("name", ["fetch", "memory", "reason", "sense", "arbiter"])
async def test_direct_lan_calls_are_recorded_by_label_or_source_address(name, tmp_path):
    async with serving(name, {"TECTUM_LAN": "open"}, tmp_path) as (app, client):
        tool = app.state.tectum.manifest.tools[0]
        for headers in (NOBODY, LABELLED):
            await send(client, ("POST", "/mcp", rpc("tools/call", {"name": tool, "arguments": {}})), headers)
            await send(client, MODULES[name][1][-1], headers)
        await send(client, TOOLS_LIST, NOBODY)            # listing tools is not a call
        records = list(app.state.tectum.calls._buffer)
    assert [(r["caller"], r["target"]) for r in records] == [
        ("lan@192.0.2.10", name), ("lan@192.0.2.10", name),
        ("lan:brand-new-app", name), ("lan:brand-new-app", name)]
    assert records[0]["tool"] == tool and " /" in records[1]["tool"]


async def test_core_lists_every_module_with_port_mcp_path_and_lan_url(tmp_path):
    from tectum_common import Manifest
    async with serving("core", {"TECTUM_LAN": "open"}, tmp_path) as (app, client):
        manifest = Manifest(name="fetch", version="1.0.0", port=4730, tools=("fetch_sources",),
                            endpoints=({"method": "POST", "path": "/fetch"}, {"method": "POST", "path": "/mcp"}))
        beat = await client.post("/registry/heartbeat", json={
            "manifest": manifest.to_dict(), "health": {"ok": True}, "url": "http://fetch:4730"})
        assert beat.status_code == 200        # an open LAN registers without a key
        body = (await client.get("/registry")).json()
    assert body["lan_host"] == "tectum-host.example"
    fetch = next(s for s in body["services"] if s["name"] == "fetch")
    assert (fetch["port"], fetch["mcp"]) == (4730, "/mcp")
    assert fetch["lan_url"] == "http://tectum-host.example:4730"
    assert fetch["lan_mcp_url"] == "http://tectum-host.example:4730/mcp"
    assert {"method": "POST", "path": "/fetch"} in fetch["endpoints"]


@pytest.mark.parametrize("name", ["core", "gateway"])
async def test_no_reply_carries_a_key_or_secret(name, tmp_path):
    from tectum_common.app import route_endpoints
    async with serving(name, {"TECTUM_LAN": "open"}, tmp_path) as (app, client):
        paths = [e["path"] for e in route_endpoints(app) if e["method"] == "GET" and "{" not in e["path"]]
        texts = [(await client.get(p)).text for p in paths + ["/health", "/manifest", "/metrics"]]
        texts.append((await client.post("/token", json={"aud": "fetch", "sub": "x"})).text)
    for secret in (ROOT_KEY, GATEWAY_KEY, GATEWAY_SECRET, "fetch-secret-" + "f" * 30):
        assert not any(secret in t for t in texts)


async def test_a_module_lists_its_routes_after_the_endpoints_it_declares(tmp_path):
    async with serving("sense", {"TECTUM_LAN": "open"}, tmp_path) as (app, client):
        endpoints = app.state.tectum.manifest.endpoints
    paths = [e.get("path") for e in endpoints]
    from tectum_sense.manifest import build_manifest
    declared = [dict(e) for e in build_manifest().endpoints]
    assert [dict(e) for e in endpoints[:len(declared)]] == declared      # declared ones first
    assert "/events" in paths and "/mcp" in paths and len(endpoints) > len(declared)


def test_this_file_is_collected():
    assert "tests" in Path(__file__).parts
