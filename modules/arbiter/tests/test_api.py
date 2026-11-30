"""The arbiter over HTTP and MCP: the contract endpoints, the busy reply, who may read what."""

import json

import httpx
import pytest

from tectum_arbiter.api import create_app
from tectum_arbiter.config import Env, load_env
from tectum_arbiter.manifest import build_manifest
from tectum_arbiter.testing import COMFY, MODULE_SECRET, OLLAMA, FakeHost
from tectum_arbiter.testing import test_token as make_token
from tectum_common.settings import MissingSetting

MODELS = {"max_model_gb": 64, "clients": {
    "trade": {"max_model_gb": 36, "exclusive_allowed": True,
              "schedule": [{"cron": "35 9 * * 1-5", "tz": "America/New_York", "label": "Trade research"}]}}}


def environ(fake, **arbiter):
    section = {"endpoint": {"name": "local", "kind": "ollama", "url": OLLAMA},
               "comfyui": {"url": COMFY}, "models": MODELS, **arbiter}
    env = {"TECTUM_MODULE_SECRET": MODULE_SECRET, "CORE_URL": "http://core.test"}
    env.update({f"TECTUM_ARBITER__{k.upper()}": json.dumps(v) for k, v in section.items()})
    return env


def bearer(sub="reason", **kw):
    return {"Authorization": f"Bearer {make_token(sub, **kw)}"}


class Harness:
    def __init__(self, app, client, fake):
        self.app, self.client, self.fake = app, client, fake

    async def rpc(self, name, args, sub="gateway"):
        resp = await self.client.post("/mcp", headers=bearer(sub), json={
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": name, "arguments": args}})
        return resp.json()["result"]


@pytest.fixture
async def api(fake):
    app = create_app(Env(), environ=environ(fake), probe_transport=fake.transport, runner=fake.run,
                     background=False, heartbeat=False)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://arbiter.test") as c:
            yield Harness(app, c, fake)


def test_boot_fails_naming_the_missing_variable_and_the_manifest_is_right():
    with pytest.raises(MissingSetting, match="TECTUM_MODULE_SECRET"):
        load_env({})
    with pytest.raises(RuntimeError, match="lease_ttl_s"):
        load_env({"TECTUM_MODULE_SECRET": "module-sec-s7" * 4, "TECTUM_ARBITER__LEASE_TTL_S": "0"})
    env = load_env({"TECTUM_MODULE_SECRET": "module-sec-s7" * 4, "TECTUM_ARBITER_PORT": "4771"})
    assert env.port == 4771 and "sss" not in repr(env)
    manifest = build_manifest().to_dict()
    assert manifest["name"] == "arbiter" and manifest["port"] == 4770 and manifest["schema"] is None
    assert manifest["tools"] == ["arbiter_state", "arbiter_lease", "arbiter_renew", "arbiter_release"]
    assert "comfyui" in manifest["config_schema"]["properties"] and manifest["needs"] == []


async def test_contract_endpoints_and_auth(api):
    health = await api.client.get("/health")
    assert health.status_code == 200 and health.json()["ok"] is True
    assert (await api.client.get("/manifest")).json()["name"] == "arbiter"
    assert "tectum_requests_total" in (await api.client.get("/metrics")).text
    for method, path in (("GET", "/state"), ("POST", "/lease"), ("POST", "/lease/x/renew"),
                         ("DELETE", "/lease/x"), ("POST", "/mcp")):
        for headers in ({}, bearer(aud="memory"), bearer(secret="someone-elses-secret" + "x" * 30),
                        {"Authorization": "Bearer " + MODULE_SECRET}):
            resp = await api.client.request(method, path, headers=headers, json={"purpose": "p"})
            assert resp.status_code == 401, (path, headers)
    listed = (await api.client.post("/mcp", headers=bearer("gateway"), json={
        "jsonrpc": "2.0", "id": 1, "method": "tools/list"})).json()["result"]["tools"]
    assert [t["name"] for t in listed] == ["arbiter_state", "arbiter_lease", "arbiter_renew", "arbiter_release"]


async def test_lease_over_http_granted_then_the_busy_reply_then_renew_and_release(api):
    ask = {"purpose": "answering a question", "models": ["small:9b", "mid:12b"], "vram_gb": 30, "run_id": 5}
    first = await api.client.post("/lease", headers=bearer("reason"), json=ask)
    assert first.status_code == 200 and first.json()["granted"] is True
    lease_id = first.json()["lease"]["id"]

    # the busy contract: HTTP 202 and {busy, holder, purpose, eta_s, position, run_id?, message}
    second = await api.client.post("/lease", headers=bearer("fetch"), json={
        "purpose": "classifying a query", "models": ["mid:12b", "embed"], "vram_gb": 30, "run_id": "q-1"})
    assert second.status_code == 202
    busy = second.json()
    assert {k: busy[k] for k in ("busy", "holder", "purpose", "position", "run_id")} == {
        "busy": True, "holder": "reason", "purpose": "answering a question", "position": 1, "run_id": "q-1"}
    assert busy["eta_s"] == 600
    assert busy["message"] == ("Model host busy: answering a question; back in about 10 min. "
                               "Your request is #1 in line.")
    waiting_id = busy["lease_id"]

    # a status page reads /state with its own token: holder, queue, and the schedule
    state = (await api.client.get("/state", headers=bearer("pulse"))).json()
    assert state["busy"] is True and state["holders"][0]["run_id"] == 5
    assert state["queue"][0] == {**state["queue"][0], "position": 1, "holder": "fetch", "run_id": "q-1"}
    assert state["schedules"][0]["label"] == "Trade research"

    renewed = await api.client.post(f"/lease/{lease_id}/renew", headers=bearer("reason"))
    assert renewed.status_code == 200 and renewed.json()["lease"]["id"] == lease_id
    still = await api.client.post(f"/lease/{waiting_id}/renew", headers=bearer("fetch"))
    assert still.status_code == 202 and still.json()["position"] == 1
    # not yours: 404, for renew and for release
    assert (await api.client.post(f"/lease/{lease_id}/renew", headers=bearer("fetch"))).status_code == 404
    assert (await api.client.delete(f"/lease/{lease_id}", headers=bearer("fetch"))).status_code == 404

    api.fake.loads(first.json())
    released = await api.client.delete(f"/lease/{lease_id}", headers=bearer("reason"))
    # small was this lease's alone; mid is wanted by the lease that is next
    assert released.json() == {"released": True, "unloaded": ["small:9b"]}
    now_mine = await api.client.post(f"/lease/{waiting_id}/renew", headers=bearer("fetch"))
    assert now_mine.status_code == 200 and now_mine.json()["granted"] is True
    assert (await api.client.delete(f"/lease/{lease_id}", headers=bearer("reason"))).status_code == 404


async def test_refusals_say_why(api):
    for body, status, said in (
        ({"models": ["small:9b"]}, 422, "purpose is required"),
        ({"purpose": "p", "priority": "urgent"}, 422, "priority must be one of"),
        ({"purpose": "p", "models": ["small:9b"], "vram_gb": 8, "exclusive": True}, 403, "exclusive_allowed"),
        ({"purpose": "p", "models": ["small:9b"], "vram_gb": 900}, 422, "can never fit"),
    ):
        resp = await api.client.post("/lease", headers=bearer("reason"), json=body)
        assert resp.status_code == status and said in resp.json()["error"], body
    # per client: the trading client may not go past its own cap either
    resp = await api.client.post("/lease", headers=bearer("trade"), json={
        "purpose": "p", "models": ["deep:70b"], "vram_gb": 44})
    assert resp.status_code == 403 and "over models.max_model_gb (36)" in resp.json()["error"]


async def test_mcp_tools_do_the_same_and_busy_is_a_result_not_an_error(api):
    state = await api.rpc("arbiter_state", {})
    assert state["isError"] is False and state["structuredContent"]["message"] == "Model host free."
    got = await api.rpc("arbiter_lease", {"purpose": "an agent's batch job", "models": ["mid:12b"],
                                          "vram_gb": 40, "holder": "night agent"})
    lease = got["structuredContent"]
    assert got["isError"] is False and lease["granted"] is True and lease["lease"]["holder"] == "night agent"
    waiting = await api.rpc("arbiter_lease", {"purpose": "a second job", "models": ["small:9b"], "vram_gb": 40})
    assert waiting["isError"] is False                     # busy is an answer, not a failure
    busy = waiting["structuredContent"]
    assert busy["busy"] is True and busy["holder"] == "night agent" and busy["position"] == 1
    assert busy["message"].startswith("Model host busy: an agent's batch job")
    renewed = await api.rpc("arbiter_renew", {"lease_id": lease["lease"]["id"]})
    assert renewed["structuredContent"]["granted"] is True
    released = await api.rpc("arbiter_release", {"lease_id": lease["lease"]["id"]})
    assert released["structuredContent"]["released"] is True
    for name, args in (("arbiter_renew", {"lease_id": "nope"}), ("arbiter_release", {"lease_id": "nope"}),
                       ("arbiter_lease", {"purpose": ""}), ("arbiter_lease", {"purpose": "p", "exclusive": True})):
        assert (await api.rpc(name, args))["isError"] is True
    # a lease taken through one identity cannot be released through another
    again = (await api.rpc("arbiter_lease", {"purpose": "p", "models": ["embed"], "vram_gb": 1}))["structuredContent"]
    assert (await api.rpc("arbiter_release", {"lease_id": again["lease"]["id"]}, sub="pulse"))["isError"] is True


async def test_health_stays_ok_and_says_what_is_missing(fake):
    fake.nvidia, fake.ollama_up = False, False
    app = create_app(Env(), environ=environ(fake), probe_transport=fake.transport, runner=fake.run,
                     background=False, heartbeat=False)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://a") as c:
            await app.state.service.tick()
            health = await c.get("/health")
            assert health.status_code == 200 and health.json()["ok"] is True
            assert health.json()["degraded"] == ["capacity_unknown", "nvidia_smi", "ollama"]
            state = (await c.get("/state", headers=bearer("pulse"))).json()
            assert state["degraded"] == ["capacity_unknown", "nvidia_smi", "ollama"] and state["cards"] == []
            # still usable: the queue is kept in order even blind
            assert (await c.post("/lease", headers=bearer(), json={"purpose": "p"})).status_code == 200


async def test_the_background_loop_keeps_looking_and_survives_core_being_away(fake):
    import asyncio

    app = create_app(Env(), environ={**environ(fake), "TECTUM_ARBITER__POLL_S": "1"},
                     probe_transport=fake.transport, runner=fake.run, background=True, heartbeat=False,
                     http_client=httpx.AsyncClient(transport=httpx.MockTransport(
                         lambda request: (_ for _ in ()).throw(httpx.ConnectError("core is away")))))
    async with app.router.lifespan_context(app):
        for _ in range(100):
            if app.state.arbiter.snap.at:
                break
            await asyncio.sleep(0.02)
        assert app.state.arbiter.snap.cards is not None    # it looked, with core unreachable
        assert app.state.arbiter.total_gb() > 40
