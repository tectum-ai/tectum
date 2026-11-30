"""The HTTP and MCP surface, end to end against the throwaway Postgres."""

import json
from pathlib import Path

import httpx
import pytest
from tectum_memory.api import create_app
from tectum_memory.config import Env
from tectum_memory.testing import (
    BASE_ENV, EMBED_ON, MODULE_SECRET, FakeEmbedServer, test_token as make_token,
)

MIGRATIONS = str(Path(__file__).resolve().parent.parent / "migrations")
ENVIRON = {**EMBED_ON, **BASE_ENV, "TECTUM_MEMORY__EMBED__COOLDOWN_S": "0"}


class Harness:
    def __init__(self, app, client, server):
        self.app, self.client, self.server = app, client, server
        self.auth = {"Authorization": f"Bearer {make_token()}"}
        self.service = app.state.service


@pytest.fixture
async def api(memory_pool):
    server = FakeEmbedServer()
    app = create_app(Env(migrations_dir=MIGRATIONS), environ=ENVIRON, pool=memory_pool,
                     background=False, heartbeat=False, embed_transport=server.transport)
    async with app.router.lifespan_context(app):
        await app.state.tectum.db.migrate_once()  # normally a background task at boot
        await app.state.service.check_db()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url="http://memory.test") as client:
            yield Harness(app, client, server)


async def test_contract_endpoints_need_no_token(api):
    health = await api.client.get("/health")
    assert health.status_code == 200
    assert health.json()["ok"] is True and health.json()["degraded"] == []
    manifest = (await api.client.get("/manifest")).json()
    assert manifest["name"] == "memory" and manifest["port"] == 4740
    assert manifest["schema"] == "tectum_memory" and "hit_threshold" in manifest["config_schema"]["properties"]
    metrics = (await api.client.get("/metrics")).text
    assert 'tectum_requests_total{module="memory",route="/health",status="200"}' in metrics


@pytest.mark.parametrize("method,path", [("POST", "/memory"), ("POST", "/memory/recall"),
                                         ("GET", "/memory"), ("GET", "/memory/1"),
                                         ("DELETE", "/memory/1"), ("DELETE", "/memory?expired=true"),
                                         ("POST", "/mcp")])
async def test_every_other_route_requires_a_valid_token_for_this_module(api, method, path):
    for headers in ({}, {"Authorization": "Bearer nope"},
                    {"Authorization": "Bearer " + make_token(secret="another-modules-secret-" + "x" * 30)},
                    # a token core issued for fetch is signed from fetch's secret: worthless here
                    {"Authorization": "Bearer " + make_token(aud="fetch", secret="fetch-secret-" + "f" * 40)},
                    {"Authorization": "Bearer " + make_token(aud="fetch")},
                    {"Authorization": "Bearer " + MODULE_SECRET}):
        resp = await api.client.request(method, path, headers=headers, json={"query": "q", "content": "c"})
        assert resp.status_code == 401, (path, headers)
        assert resp.headers["www-authenticate"].startswith("Bearer")


async def test_store_recall_browse_delete_over_http(api):
    resp = await api.client.post("/memory", headers=api.auth, json={
        "query": "What is the speed of light in a vacuum?", "content": "299,792,458 m/s",
        "intent": "direct", "fetch_request_id": 12, "fetch_document_ids": [3, 4]})
    assert resp.status_code == 201
    entry_id = resp.json()["id"]
    assert resp.json()["embed_state"] == "ready" and resp.json()["ttl_days"] == 365

    hit = (await api.client.post("/memory/recall", headers=api.auth,
                                 json={"query": "speed of light in vacuum"})).json()
    assert hit["hit"] and hit["results"][0]["id"] == entry_id
    assert hit["results"][0]["provenance"] == {"fetch_request_id": 12, "fetch_document_ids": [3, 4]}
    miss = (await api.client.post("/memory/recall", headers=api.auth,
                                  json={"query": "tallest mountain in Europe"})).json()
    assert miss["hit"] is False and miss["results"] == []

    not_kept = await api.client.post("/memory", headers=api.auth, json={
        "query": "error log line", "content": "x", "intent": "logs"})
    assert not_kept.status_code == 200 and not_kept.json()["stored"] is False

    listing = (await api.client.get("/memory", headers=api.auth, params={"q": "light"})).json()
    assert listing["total"] == 1 and listing["entries"][0]["hit_count"] == 1
    assert (await api.client.get(f"/memory/{entry_id}", headers=api.auth)).json()["intent"] == "direct"
    assert (await api.client.get("/memory", headers=api.auth,
                                 params={"fetch_request_id": 12})).json()["total"] == 1

    assert (await api.client.delete("/memory", headers=api.auth)).status_code == 400  # no filter
    assert (await api.client.delete(f"/memory/{entry_id}", headers=api.auth)).json()["deleted"] == 1
    assert (await api.client.delete(f"/memory/{entry_id}", headers=api.auth)).status_code == 404
    assert (await api.client.get(f"/memory/{entry_id}", headers=api.auth)).status_code == 404
    metrics = (await api.client.get("/metrics")).text
    assert 'tectum_memory_recalls_total{mode="semantic",outcome="hit"} 1.0' in metrics
    assert 'tectum_memory_recalls_total{mode="semantic",outcome="miss"} 1.0' in metrics


async def test_validation(api):
    for bad in ({}, {"query": "q"}, {"query": "", "content": "c"},
                {"query": "q", "content": "c", "intent": "gossip"},
                {"query": "q", "content": "c", "ttl_days": -1},
                {"query": "q", "content": "c", "confidence": 2},
                {"query": "q", "content": "c", "fetch_document_ids": ["a"]}):
        assert (await api.client.post("/memory", headers=api.auth, json=bad)).status_code == 422
    assert (await api.client.post("/memory/recall", headers=api.auth,
                                  json={"query": "q", "limit": 0})).status_code == 422
    assert (await api.client.get("/memory", headers=api.auth, params={"limit": 5000})).status_code == 422
    big = await api.client.post("/memory", headers=api.auth, content=b"x" * 1_100_000)
    assert big.status_code == 413


async def test_model_outage_and_recovery_over_http(api):
    api.server.up = False
    stored = (await api.client.post("/memory", headers=api.auth, json={
        "query": "How do heat pumps move heat?", "content": "With a refrigerant cycle."})).json()
    assert stored["stored"] and stored["embed_state"] == "pending" and stored["embed_job_queued"]
    health = await api.client.get("/health")
    assert health.status_code == 200  # degraded, still able to do its job
    assert health.json()["ok"] is True and health.json()["degraded"] == ["embed"]
    out = (await api.client.post("/memory/recall", headers=api.auth,
                                 json={"query": "how heat pumps move heat"})).json()
    assert out["hit"] and out["mode"] == "fulltext" and out["degraded"] is True

    api.server.up = True
    assert (await api.service.upkeep())["embedded"] == 1
    out = (await api.client.post("/memory/recall", headers=api.auth,
                                 json={"query": "how heat pumps move heat"})).json()
    assert out["mode"] == "semantic" and out["results"][0]["similarity"] == 1.0
    assert (await api.client.get("/health")).json()["degraded"] == []
    metrics = (await api.client.get("/metrics")).text
    assert 'tectum_memory_entries{state="ready"} 1.0' in metrics
    assert "tectum_memory_embed_jobs_queued 0.0" in metrics


async def rpc(api, method, params=None, msg_id=1):
    message = {"jsonrpc": "2.0", "method": method, "params": params or {}}
    if msg_id is not None:
        message["id"] = msg_id
    return await api.client.post("/mcp", headers=api.auth, json=message)


async def test_mcp_tools(api):
    init = (await rpc(api, "initialize", {"protocolVersion": "2025-03-26"})).json()["result"]
    assert init["serverInfo"]["name"] == "tectum-memory" and init["protocolVersion"] == "2025-03-26"
    assert (await rpc(api, "notifications/initialized", msg_id=None)).status_code == 202
    assert (await rpc(api, "ping")).json()["result"] == {}
    tools = (await rpc(api, "tools/list")).json()["result"]["tools"]
    assert [t["name"] for t in tools] == ["memory_store", "memory_recall", "memory_forget"]
    assert [t["name"] for t in tools] == (await api.client.get("/manifest")).json()["tools"]

    call = lambda name, args: rpc(api, "tools/call", {"name": name, "arguments": args})  # noqa: E731
    stored = (await call("memory_store", {"query": "Why is the sky blue?", "intent": "reference",
                                          "content": "Rayleigh scattering.", "fetch_request_id": 5,
                                          "fetch_document_ids": [1]})).json()["result"]
    assert stored["isError"] is False and stored["structuredContent"]["stored"] is True
    entry_id = stored["structuredContent"]["id"]
    assert json.loads(stored["content"][0]["text"])["id"] == entry_id

    recalled = (await call("memory_recall", {"query": "why is the sky blue"})).json()["result"]["structuredContent"]
    assert recalled["hit"] and recalled["results"][0]["content"] == "Rayleigh scattering."
    assert recalled["results"][0]["provenance"]["fetch_request_id"] == 5

    forgot = (await call("memory_forget", {"ids": [entry_id]})).json()["result"]["structuredContent"]
    assert forgot == {"deleted": 1, "requested": 1}
    assert not (await call("memory_recall", {"query": "why is the sky blue"})).json()["result"]["structuredContent"]["hit"]

    for name, args in (("memory_store", {"query": "q"}), ("memory_forget", {}),
                       ("memory_forget", {"ids": ["1"]}), ("memory_forget", {"ids": []}),
                       ("memory_recall", {"query": "q", "limit": 999})):
        assert (await call(name, args)).json()["result"]["isError"] is True, (name, args)
    assert (await call("memory_store", {"query": "q", "content": "c", "surprise": 1}
                       )).json()["result"]["isError"] is True  # unknown argument
    assert (await call("memory_wipe", {})).json()["error"]["code"] == -32602
    assert (await rpc(api, "resources/list")).json()["error"]["code"] == -32601
    assert (await api.client.post("/mcp", headers=api.auth, content=b"{nope")).status_code == 400
    assert (await api.client.get("/mcp", headers=api.auth)).status_code == 405


async def test_embed_endpoint_comes_from_core_resolved_by_name(memory_pool):
    def core(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/token":
            assert request.headers["authorization"] == f"Bearer {MODULE_SECRET}"
            return httpx.Response(200, json={"token": "core-token", "expires_at": 4102444800})
        if request.url.path == "/registry/heartbeat":
            return httpx.Response(200, json={"ok": True, "config_rev": "r"})
        if request.url.path == "/config/memory":
            # tectum.yaml says `embed: {endpoint: local, model: from-core}`; core resolves the name.
            return httpx.Response(200, json={"config": {"hit_threshold": 0.5, "embed": {
                "endpoint": {"name": "local", "kind": "ollama", "url": "http://embed.test:11434"},
                "model": "from-core"}}})
        return httpx.Response(404)

    server = FakeEmbedServer()
    client = httpx.AsyncClient(transport=httpx.MockTransport(core))
    app = create_app(Env(migrations_dir=MIGRATIONS), environ=BASE_ENV, pool=memory_pool,
                     background=False, http_client=client, embed_transport=server.transport)
    async with app.router.lifespan_context(app):
        service = app.state.service
        await app.state.tectum.db.migrate_once()
        await service.check_db()
        # Nothing is configured locally: the endpoint can only have come from core.
        assert await app.state.tectum.heartbeater.beat_once()
        assert service.embedder.model == "from-core" and service.config().hit_threshold == 0.5
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://m") as c:
            auth = {"Authorization": f"Bearer {make_token()}"}
            stored = (await c.post("/memory", headers=auth, json={"query": "tides", "content": "Moon."})).json()
            assert stored["embed_state"] == "ready"
            assert (await c.get(f"/memory/{stored['id']}", headers=auth)).json()["embed_model"] == "from-core"
    await client.aclose()


async def test_starts_and_answers_with_database_and_core_down():
    def core_down(request):
        raise httpx.ConnectError("core is not running")

    client = httpx.AsyncClient(transport=httpx.MockTransport(core_down))
    environ = {**ENVIRON, "DATABASE_HOST": "127.0.0.1", "DATABASE_PORT": "1"}
    app = create_app(Env(migrations_dir=MIGRATIONS), environ=environ, background=False,
                     http_client=client, embed_transport=FakeEmbedServer().transport)
    async with app.router.lifespan_context(app):
        assert await app.state.service.check_db() is False
        assert (await app.state.service.upkeep()) == {"embedded": 0, "requeued": 0, "expired": 0}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://m") as c:
            health = await c.get("/health")
            assert health.status_code == 503 and health.json()["ok"] is False
            assert health.json()["degraded"] == ["core", "db"]
            assert (await c.get("/manifest")).status_code == 200
            auth = {"Authorization": f"Bearer {make_token()}"}
            down = await c.post("/memory/recall", headers=auth, json={"query": "anything"})
            assert down.status_code == 503 and down.headers["retry-after"] == "5"
    await client.aclose()


async def test_task_prefixes_on_store_and_recall_and_reembedding_when_they_change(memory_pool):
    """The stored question and a lookup both get the query prefix (both are questions);
    vectors made under another prefix scheme are re-embedded rather than compared."""
    server = FakeEmbedServer()
    environ = {**ENVIRON, "TECTUM_MEMORY__EMBED__MODEL": "nomic-embed-text"}
    app = create_app(Env(migrations_dir=MIGRATIONS), environ=environ, pool=memory_pool,
                     background=False, heartbeat=False, embed_transport=server.transport)
    async with app.router.lifespan_context(app):
        await app.state.tectum.db.migrate_once()
        service = app.state.service
        await service.check_db()
        auth = {"Authorization": f"Bearer {make_token()}"}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url="http://memory.test") as c:
            stored = (await c.post("/memory", headers=auth, json={
                "query": "What is the boiling point of water at sea level?",
                "content": "100 degrees Celsius.", "intent": "direct"})).json()
            assert stored["embed_state"] == "ready"
            assert server.calls == ["search_query: What is the boiling point of water at sea level?"]
            entry = (await c.get(f"/memory/{stored['id']}", headers=auth)).json()
            assert entry["embed_model"] == "nomic-embed-text|search_query:"

            hit = (await c.post("/memory/recall", headers=auth, json={
                "query": "boiling point of water at sea level", "threshold": 0.5})).json()
            assert server.calls[-1] == "search_query: boiling point of water at sea level"
            assert hit["hit"] and hit["mode"] == "semantic" and hit["results"][0]["id"] == stored["id"]

            # the same question again is the same text under the same prefix: similarity 1
            same = (await c.post("/memory/recall", headers=auth, json={
                "query": "What is the boiling point of water at sea level?", "threshold": 0.99})).json()
            assert same["hit"] and same["results"][0]["similarity"] > 0.999

            # the owner switches the stored side to the document prefix: existing vectors
            # are no longer comparable
            service.config.source.apply_core({"embed": {"stored_as": "document", "prefixes": {
                "nomic-embed-text": {"query": "search_query: ", "document": "passage: "}}}})
            assert service.embedder.label == "nomic-embed-text|passage:"
            miss = (await c.post("/memory/recall", headers=auth, json={
                "query": "boiling point of water at sea level", "threshold": 0.5})).json()
            assert not any(r.get("match") == "semantic" for r in miss["results"])
            round_ = await service.upkeep()
            assert round_["requeued"] == 1 and round_["embedded"] == 1
            assert "passage: What is the boiling point of water at sea level?" in server.calls
            again = (await c.post("/memory/recall", headers=auth, json={
                "query": "boiling point of water at sea level", "threshold": 0.5})).json()
            assert again["hit"] and again["results"][0]["match"] == "semantic"
