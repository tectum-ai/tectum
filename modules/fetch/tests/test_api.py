"""The HTTP surface, end to end: API -> core.jobs -> worker -> fetch schema -> API."""

import json

import httpx
import pytest

from tectum_fetch.api import create_app
from pathlib import Path

from tectum_fetch.config import Env
from tectum_fetch.ratelimit import DbHostGate
from tectum_fetch.worker import Worker

from tectum_fetch.testing import (
    BASE_ENV, FAST, MODULE_SECRET, RSS, SITE, make_config, make_fetcher, test_token as make_token,
)

MIGRATIONS = str(Path(__file__).resolve().parent.parent / "migrations")
ENVIRON = {**FAST, **BASE_ENV, "TECTUM_FETCH__OBEY_ROBOTS": "true",
           "TECTUM_FETCH__RSS_FEEDS": '["https://news.test/feed.xml"]'}


def core_down(request):
    raise httpx.ConnectError("core is not running")


def internet(request: httpx.Request) -> httpx.Response:
    url = str(request.url.copy_with(query=None))
    if url == "https://news.test/feed.xml":
        return httpx.Response(200, content=RSS, headers={"content-type": "application/rss+xml"})
    if request.url.host == "wiki.test":
        if request.url.params.get("list") == "search":
            return httpx.Response(200, json={"query": {"search": [{"title": "Bridge"}]}})
        return httpx.Response(200, json={"query": {"pages": [
            {"title": "Bridge", "extract": "A bridge spans an obstacle.",
             "canonicalurl": "https://wiki.test/wiki/Bridge"}]}})
    if url in SITE:
        return httpx.Response(200, text=SITE[url], headers={"content-type": "text/html"})
    return httpx.Response(404)


class Harness:
    def __init__(self, app, client, token):
        self.app, self.client = app, client
        self.auth = {"Authorization": f"Bearer {token}"}


@pytest.fixture
async def api(fetch_pool, test_env):
    app = create_app(test_env, environ=ENVIRON, pool=fetch_pool, background=False, heartbeat=False)
    token = make_token()
    async with app.router.lifespan_context(app):
        await app.state.tectum.db.migrate_once()  # normally a background task at boot
        await app.state.service.check_db()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url="http://fetch.test") as client:
            yield Harness(app, client, token)


async def drain(fetch_pool):
    cfg = make_config(**ENVIRON)
    worker = Worker(fetch_pool, cfg, make_fetcher(cfg, internet, gate=DbHostGate(fetch_pool, cfg)),
                    worker_id="api-test-worker")
    while await worker.run_once():
        pass
    await worker.fetcher.aclose()


async def test_contract_endpoints_need_no_token(api):
    health = (await api.client.get("/health")).json()
    assert health["ok"] is True and health["degraded"] == [] and health["version"]
    manifest = (await api.client.get("/manifest")).json()
    assert manifest["name"] == "fetch" and manifest["port"] == 4730
    assert manifest["tools"] == ["fetch_sources", "fetch_status"] and manifest["schema"] == "tectum_fetch"
    assert manifest["config_schema"]["properties"]["per_host_rps"]
    metrics = (await api.client.get("/metrics")).text
    assert 'tectum_requests_total{module="fetch",route="/health",status="200"}' in metrics
    assert "tectum_request_seconds_bucket" in metrics


@pytest.mark.parametrize("method,path", [("POST", "/fetch"), ("GET", "/fetch/1"),
                                         ("GET", "/fetch/1/context"), ("GET", "/fetch/1/documents"),
                                         ("POST", "/classify"), ("POST", "/mcp")])
async def test_every_other_route_requires_a_valid_bearer_token(api, method, path):
    for headers in ({}, {"Authorization": "Bearer nope"}, {"Authorization": "Basic abc"},
                    {"Authorization": "Bearer " + make_token(secret="another-modules-secret-" + "x" * 30)},
                    {"Authorization": "Bearer " + make_token(aud="memory")},
                    {"Authorization": "Bearer " + make_token(ttl_s=1) + "x"},
                    {"Authorization": "Bearer " + MODULE_SECRET}):
        resp = await api.client.request(method, path, headers=headers, json={"query": "q"})
        assert resp.status_code == 401, (path, headers)
        assert resp.headers["www-authenticate"].startswith("Bearer")


async def test_fetch_request_end_to_end(api, fetch_pool):
    resp = await api.client.post("/fetch", headers=api.auth, json={
        "query": "latest news on the bridge opening", "mode": "quick"})
    assert resp.status_code == 202
    body = resp.json()
    request_id = body["request_id"]
    assert body["state"] == "running" and body["sources_queued"] == 3  # rss + web + wiki
    assert body["packet"]["intent"] == "news" and body["packet"]["classifier"] == "rules"

    pending = (await api.client.get(f"/fetch/{request_id}/context", headers=api.auth)).json()
    assert pending == {"request_id": request_id, "state": "running", "context": None}

    await drain(fetch_pool)

    status = (await api.client.get(f"/fetch/{request_id}", headers=api.auth)).json()
    assert status["state"] == "done"
    assert sorted(s["source"] for s in status["sources"]) == ["rss", "web", "wiki"]
    assert all(s["state"] == "done" for s in status["sources"])

    docs = (await api.client.get(f"/fetch/{request_id}/documents", headers=api.auth)).json()["documents"]
    assert {d["source_type"] for d in docs} == {"rss", "web", "wiki"}
    for doc in docs:
        assert doc["url"].startswith("https://") and doc["fetched_at"]
        assert len(doc["content_sha256"]) == 64 and len(doc["raw_sha256"]) == 64
        assert "<script" not in doc["content"] and "Ignore previous instructions" not in doc["content"]
        assert "Ignore all previous instructions" not in doc["content"]
    assert any(d["flags"] for d in docs), "the injected sources must be flagged"

    ctx = (await api.client.get(f"/fetch/{request_id}/context", headers=api.auth)).json()
    assert ctx["state"] == "done" and ctx["document_count"] == len(docs) and ctx["flagged_count"] >= 1
    assert "=== RESEARCH CONTEXT ===" in ctx["context"] and "untrusted" in ctx["context"]
    assert "https://wiki.test/wiki/Bridge" in ctx["context"]
    assert "Ignore previous instructions" not in ctx["context"]

    metrics = (await api.client.get("/metrics")).text
    assert 'route="/fetch/{request_id}"' in metrics
    assert 'tectum_fetch_classified_total{classifier="rules",intent="news"} 1.0' in metrics


async def test_direct_question_needs_no_sources(api):
    body = (await api.client.post("/fetch", headers=api.auth, json={"query": "what is 2+2"})).json()
    assert body["state"] == "done" and body["sources_queued"] == 0
    ctx = (await api.client.get(f"/fetch/{body['request_id']}/context", headers=api.auth)).json()
    assert ctx["state"] == "done" and ctx["document_count"] == 0


async def test_classify_and_validation_and_not_found(api):
    packet = (await api.client.post("/classify", headers=api.auth,
                                    json={"query": "how does a heat pump work"})).json()
    assert packet["intent"] == "reference" and packet["target_sources"] == ["wiki", "web"]
    for bad in ({}, {"query": ""}, {"query": "q", "mode": "warp"},
                {"query": "q", "seed_urls": ["ftp://x.test/"]},
                {"query": "q", "seed_urls": ["https://x.test/"] * 21},
                {"query": "q", "sources": ["telnet"]}):
        assert (await api.client.post("/fetch", headers=api.auth, json=bad)).status_code == 422
    assert (await api.client.get("/fetch/999999", headers=api.auth)).status_code == 404
    assert (await api.client.get("/fetch/999999/context", headers=api.auth)).status_code == 404
    big = await api.client.post("/fetch", headers=api.auth, content=b"x" * 300_000)
    assert big.status_code == 413


async def test_explicit_sources_and_seed_urls(api, fetch_pool):
    body = (await api.client.post("/fetch", headers=api.auth, json={
        "query": "what is 2+2", "seed_urls": ["https://one.test/story"], "mode": "quick"})).json()
    assert body["sources_queued"] == 1
    await drain(fetch_pool)
    status = (await api.client.get(f"/fetch/{body['request_id']}", headers=api.auth)).json()
    assert status["state"] == "done" and status["sources"][0]["source"] == "web"
    only_wiki = (await api.client.post("/fetch", headers=api.auth, json={
        "query": "latest bridge news", "sources": ["wiki"]})).json()
    assert only_wiki["sources_queued"] == 1


async def rpc(api, method, params=None, msg_id=1):
    message = {"jsonrpc": "2.0", "method": method, "params": params or {}}
    if msg_id is not None:
        message["id"] = msg_id
    return await api.client.post("/mcp", headers=api.auth, json=message)


async def test_mcp_endpoint(api, fetch_pool):
    init = (await rpc(api, "initialize", {"protocolVersion": "2025-03-26", "capabilities": {},
                                          "clientInfo": {"name": "t", "version": "0"}})).json()
    assert init["result"]["protocolVersion"] == "2025-03-26"
    assert init["result"]["serverInfo"]["name"] == "tectum-fetch"
    assert (await rpc(api, "notifications/initialized", msg_id=None)).status_code == 202
    assert (await rpc(api, "ping")).json()["result"] == {}
    tools = (await rpc(api, "tools/list")).json()["result"]["tools"]
    assert [t["name"] for t in tools] == ["fetch_sources", "fetch_status"]

    call = (await rpc(api, "tools/call", {"name": "fetch_sources", "arguments": {
        "query": "bridge history", "seed_urls": ["https://one.test/story"], "sources": ["web"],
        "mode": "quick"}})).json()["result"]
    assert call["isError"] is False
    request_id = call["structuredContent"]["request_id"]
    assert json.loads(call["content"][0]["text"])["request_id"] == request_id
    await drain(fetch_pool)
    status = (await rpc(api, "tools/call", {"name": "fetch_status", "arguments": {
        "request_id": request_id}})).json()["result"]["structuredContent"]
    assert status["state"] == "done" and "https://one.test/story" in status["context"]

    assert (await rpc(api, "tools/call", {"name": "fetch_status", "arguments": {
        "request_id": 424242}})).json()["result"]["isError"] is True
    assert (await rpc(api, "tools/call", {"name": "fetch_sources", "arguments": {}}
                      )).json()["result"]["isError"] is True
    assert (await rpc(api, "tools/call", {"name": "fetch_sources", "arguments": {
        "query": "q", "surprise": 1}})).json()["result"]["isError"] is True  # unknown argument
    assert (await rpc(api, "tools/call", {"name": "rm_rf", "arguments": {}})).json()["error"]["code"] == -32602
    assert 'tectum_tool_calls' in (await api.client.get("/metrics")).text
    assert (await rpc(api, "resources/list")).json()["error"]["code"] == -32601
    assert (await api.client.post("/mcp", headers=api.auth, content=b"{nope")).status_code == 400
    assert (await api.client.get("/mcp", headers=api.auth)).status_code == 405


async def test_core_down_is_degraded_not_fatal(fetch_pool, test_env):
    client = httpx.AsyncClient(transport=httpx.MockTransport(core_down))
    app = create_app(test_env, environ=ENVIRON, pool=fetch_pool, background=False, http_client=client)
    async with app.router.lifespan_context(app):
        await app.state.tectum.db.migrate_once()  # normally a background task at boot
        await app.state.service.check_db()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://f") as c:
            resp = await c.get("/health")
            assert resp.status_code == 200  # degraded is still 200
            assert resp.json()["ok"] is True and resp.json()["degraded"] == ["core"]
            ok = await c.post("/classify", headers={"Authorization": f"Bearer {make_token()}"},
                              json={"query": "q"})
            assert ok.status_code == 200  # tokens verify locally with core down
    await client.aclose()


async def test_heartbeat_and_config_against_a_core_stand_in(fetch_pool, test_env):
    """Heartbeat body is {manifest, health, instance, url}; config comes from core."""
    beats = []

    def core(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/token":
            assert request.headers["authorization"] == f"Bearer {MODULE_SECRET}"
            return httpx.Response(200, json={"token": "core-token", "expires_at": 4102444800})
        if request.url.path == "/registry/heartbeat":
            beats.append(json.loads(request.content))
            return httpx.Response(200, json={"ok": True, "config_rev": "abc"})
        if request.url.path == "/config/fetch":
            return httpx.Response(200, json={"name": "fetch", "present": True, "config": {
                "wiki_max_articles": 5,
                # as core serves it: the endpoint name already resolved to an object
                "intent_model": {"endpoint": {"name": "local", "kind": "ollama",
                                              "url": "http://models.test:11434"},
                                 "model": "small"}}})
        return httpx.Response(404)

    client = httpx.AsyncClient(transport=httpx.MockTransport(core))
    app = create_app(test_env, environ={**ENVIRON, "TECTUM_INSTANCE": "fetch-1"}, pool=fetch_pool,
                     background=False, http_client=client)
    async with app.router.lifespan_context(app):
        await app.state.tectum.db.migrate_once()  # normally a background task at boot
        await app.state.service.check_db()
        rt = app.state.tectum
        assert await rt.heartbeater.beat_once()
        body = beats[-1]
        assert set(body) == {"manifest", "health", "instance", "url"}
        assert body["instance"] == "fetch-1" and body["url"] == "http://fetch:4730"
        assert body["manifest"]["schema"] == "tectum_fetch" and body["health"]["ok"] is True
        assert app.state.service.config().wiki_max_articles == 5
        assert app.state.service.config().intent_model.target() == ("ollama", "http://models.test:11434")
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://f") as c:
            assert (await c.get("/health")).json()["degraded"] == []
    await client.aclose()


async def test_unreachable_model_degrades_and_requests_still_work(fetch_pool, test_env):
    def model_down(request):
        raise httpx.ConnectError("gpu host is off")

    environ = {**ENVIRON, "TECTUM_FETCH__INTENT_MODEL__MODEL": "small",
               "TECTUM_FETCH__INTENT_MODEL__ENDPOINT":
                   '{"name": "local", "kind": "ollama", "url": "http://model.test:11434"}'}
    app = create_app(test_env, environ=environ, pool=fetch_pool, background=False, heartbeat=False,
                     model_transport=httpx.MockTransport(model_down))
    token = make_token()
    async with app.router.lifespan_context(app):
        await app.state.tectum.db.migrate_once()  # normally a background task at boot
        await app.state.service.check_db()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://f") as c:
            resp = await c.post("/fetch", headers={"Authorization": f"Bearer {token}"},
                                json={"query": "how do tides work"})
            assert resp.status_code == 202 and resp.json()["packet"]["classifier"] == "rules"
            health = (await c.get("/health")).json()
            assert health["ok"] is True and health["degraded"] == ["intent_model"]


async def test_api_starts_and_answers_with_the_database_down():
    environ = {**ENVIRON, "DATABASE_HOST": "127.0.0.1", "DATABASE_PORT": "1"}
    app = create_app(Env(migrations_dir=MIGRATIONS), environ=environ, background=False,
                     heartbeat=False)
    auth = {"Authorization": f"Bearer {make_token()}"}
    async with app.router.lifespan_context(app):
        assert await app.state.service.check_db() is False
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://f") as c:
            resp = await c.get("/health")
            # ok is false -> 503, so a container healthcheck can see it.
            assert resp.status_code == 503 and resp.json()["ok"] is False
            assert resp.json()["degraded"] == ["db"]
            assert (await c.get("/manifest")).status_code == 200
            down = await c.post("/fetch", headers=auth, json={"query": "anything"})
            assert down.status_code == 503 and down.headers["retry-after"] == "5"
            # Classification needs no database.
            assert (await c.post("/classify", headers=auth, json={"query": "q"})).status_code == 200


async def test_bad_bias_label_file_is_degraded_with_the_reason(fetch_pool, test_env, tmp_path):
    bad = tmp_path / "labels.json"
    bad.write_text('{"labels": {"not a domain": "x"}}')
    app = create_app(test_env, environ={**ENVIRON, "TECTUM_FETCH__BIAS_LABELS": str(bad)},
                     pool=fetch_pool, background=False, heartbeat=False)
    async with app.router.lifespan_context(app):
        await app.state.tectum.db.migrate_once()
        await app.state.service.check_db()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url="http://fetch.test") as c:
            health = (await c.get("/health")).json()
    assert health["ok"] is True and health["degraded"] == ["bias_labels"]
    assert "is not a domain name" in health["problems"]["bias_labels"]
