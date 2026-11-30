"""Job queue, rate limit and worker against the throwaway Postgres."""

import asyncio
import time

import httpx
import psycopg
import pytest

from tectum_fetch import jobs
from tectum_fetch.ratelimit import DbHostGate, HostBusy
from tectum_fetch.worker import Worker

from tectum_fetch.testing import BASE_ENV, admin_exec, make_config, make_fetcher, site

PACKET = {"original_query": "bridge opening", "intent": "reference", "depth": "quick",
          "classifier": "rules", "keywords": ["bridge"], "expanded_queries": ["bridge opening"]}


def web_child(**extra):
    return {"source": "web", "query": "bridge opening", "keywords": ["bridge"],
            "expanded_queries": ["bridge opening"], "time_limit_seconds": 20,
            "seed_urls": ["https://one.test/story"], "max_pages": 5, "max_hops": 0, **extra}


async def job_rows(fetch_pool, request_id):
    async with fetch_pool.connection() as conn:
        cur = await conn.execute(
            "SELECT id, state, attempts, error, run_after > now(), claimed_by FROM core.jobs "
            "WHERE parent_id = %s ORDER BY id", (request_id,))
        return await cur.fetchall()


async def test_migrations_were_applied_by_the_module_role_and_are_idempotent(fetch_pool):
    from tectum_common.db import ModuleDatabase

    from tectum_fetch.config import MIGRATIONS_DIR
    from tectum_fetch.testing import DB_ENV, MODULE_SECRET

    db = ModuleDatabase("fetch", MODULE_SECRET, migrations_dir=MIGRATIONS_DIR, environ=DB_ENV)
    assert await db.migrate_once() and db.applied == []
    async with fetch_pool.connection() as conn:
        cur = await conn.execute("SELECT filename FROM core.migrations WHERE module = 'fetch'")
        assert [r[0] for r in await cur.fetchall()] == ["001_fetch.sql"]
        cur = await conn.execute("SELECT current_user")
        assert (await cur.fetchone())[0] == "tectum_fetch"


async def test_role_is_limited_to_its_schema_and_the_queue(fetch_pool):
    async with fetch_pool.connection() as conn:
        for forbidden in ("SELECT * FROM core.services", "DELETE FROM core.jobs",
                          "CREATE TABLE core.x (i int)", "INSERT INTO core.call_log "
                          "(caller,target,tool,ok,latency_ms) VALUES ('a','b','c',true,1)"):
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                await conn.execute(forbidden)


async def test_request_becomes_parent_plus_one_child_per_source(fetch_pool):
    children = [web_child(), {"source": "wiki", "query": "q"},
                {"source": "rss", "feed_url": "https://news.test/f1"},
                {"source": "rss", "feed_url": "https://news.test/f2"}]
    request_id = await jobs.create_request(fetch_pool, PACKET, children, max_attempts=3)
    async with fetch_pool.connection() as conn:
        cur = await conn.execute(
            "SELECT kind, state, capability, parent_id FROM core.jobs "
            "WHERE kind LIKE 'fetch.%%' ORDER BY id")
        rows = await cur.fetchall()
    assert rows[0] == ("fetch.request", "running", "cpu", None)
    assert rows[1:] == [("fetch.source", "queued", "cpu", request_id)] * 4
    status = await jobs.request_status(fetch_pool, request_id)
    assert status["state"] == "running" and [s["source"] for s in status["sources"]] == \
        ["web", "wiki", "rss", "rss"]
    assert status["packet"]["original_query"] == "bridge opening"


async def test_request_with_nothing_to_fetch_is_done_at_once(fetch_pool):
    request_id = await jobs.create_request(fetch_pool, {**PACKET, "intent": "direct"}, [], max_attempts=3)
    status = await jobs.request_status(fetch_pool, request_id)
    assert status["state"] == "done" and status["result"]["documents"] == 0
    assert "no sources were fetched" in (await jobs.request_context(fetch_pool, request_id))["context"]


async def test_concurrent_claims_never_hand_out_the_same_job(fetch_pool):
    await jobs.create_request(fetch_pool, PACKET, [web_child(n=i) for i in range(40)], max_attempts=3)
    results = await asyncio.gather(*(jobs.claim(fetch_pool, f"w{i}") for i in range(60)))
    claimed = [j.id for j in results if j]
    assert len(claimed) == 40 and len(set(claimed)) == 40
    assert await jobs.claim(fetch_pool, "late") is None


async def test_claim_order_priority_then_id_and_run_after(fetch_pool):
    low = await jobs.create_request(fetch_pool, PACKET, [web_child()], max_attempts=3, priority=0)
    high = await jobs.create_request(fetch_pool, PACKET, [web_child()], max_attempts=3, priority=5)
    assert (await jobs.claim(fetch_pool, "w")).parent_id == high
    job = await jobs.claim(fetch_pool, "w")
    assert job.parent_id == low
    assert await jobs.fail(fetch_pool, job, "w", "boom", retryable=True, delay_s=60) == "queued"
    assert await jobs.claim(fetch_pool, "w") is None  # backoff: not claimable before run_after


async def test_retries_are_capped_then_dead_and_parent_fails(fetch_pool):
    request_id = await jobs.create_request(fetch_pool, PACKET, [web_child()], max_attempts=3)
    states = []
    for _ in range(3):
        job = await jobs.claim(fetch_pool, "w")
        states.append(await jobs.fail(fetch_pool, job, "w", "HTTP 503", retryable=True, delay_s=0))
    assert states == ["queued", "queued", "dead"] and await jobs.claim(fetch_pool, "w") is None
    assert await jobs.finalize_ready(fetch_pool, request_id) == 1
    status = await jobs.request_status(fetch_pool, request_id)
    assert status["state"] == "failed" and status["error"] == "HTTP 503"
    assert status["sources"][0]["attempts"] == 3


async def test_non_retryable_failure_is_final_and_partial_success_is_done(fetch_pool):
    request_id = await jobs.create_request(fetch_pool, PACKET, [web_child(), web_child()], max_attempts=3)
    first, second = await jobs.claim(fetch_pool, "w"), await jobs.claim(fetch_pool, "w")
    assert await jobs.fail(fetch_pool, first, "w", "blocked", retryable=False, delay_s=0) == "failed"
    assert await jobs.finalize_ready(fetch_pool, request_id) == 0  # a sibling is still running
    assert await jobs.complete(fetch_pool, second, "w", {"documents": 0})
    assert await jobs.finalize_ready(fetch_pool, request_id) == 1
    status = await jobs.request_status(fetch_pool, request_id)
    assert status["state"] == "done" and status["result"]["partial"] is True
    assert status["result"]["sources"] == {"done": 1, "failed": 1}


async def test_stale_lease_is_reclaimed_and_zombie_cannot_complete(fetch_pool):
    request_id = await jobs.create_request(fetch_pool, PACKET, [web_child()], max_attempts=2)
    job = await jobs.claim(fetch_pool, "crashed-worker")
    assert await jobs.reap_stale(fetch_pool, lease_s=60) == 0
    admin_exec("UPDATE core.jobs SET claimed_at = now() - interval '5 minutes' WHERE id = %s",
                      (job.id,))
    assert await jobs.reap_stale(fetch_pool, lease_s=60) == 1
    assert not await jobs.complete(fetch_pool, job, "crashed-worker", {})  # lost its claim
    assert not await jobs.renew(fetch_pool, job.id, "crashed-worker")
    again = await jobs.claim(fetch_pool, "w2")
    assert again.id == job.id and again.attempts == 2
    admin_exec("UPDATE core.jobs SET claimed_at = now() - interval '5 minutes' WHERE id = %s",
                      (job.id,))
    assert await jobs.reap_stale(fetch_pool, lease_s=60) == 1
    assert (await job_rows(fetch_pool, request_id))[0][1] == "dead"


async def test_db_rate_limit_is_shared_across_callers(fetch_pool):
    cfg = make_config(TECTUM_FETCH__PER_HOST_RPS="20", TECTUM_FETCH__RATE_WAIT_MAX_S="5")
    gates = [DbHostGate(fetch_pool, cfg) for _ in range(3)]  # stand-ins for three worker processes
    started = time.monotonic()
    await asyncio.gather(*(gates[i % 3].acquire("slow.test") for i in range(9)),
                         gates[0].acquire("other.test"))
    elapsed = time.monotonic() - started
    assert 0.38 <= elapsed < 2.0, elapsed  # 9 requests at 20/s need >= 8 gaps of 50 ms

    tight = make_config(TECTUM_FETCH__PER_HOST_RPS="1", TECTUM_FETCH__RATE_WAIT_MAX_S="1.5")
    gate = DbHostGate(fetch_pool, tight)

    async def skip_sleep(_):
        return None

    gate._sleep = skip_sleep
    for _ in range(2):  # the queue for this host is now ~2 s long
        await gate.acquire("busy.test")
    with pytest.raises(HostBusy) as busy:
        await gate.acquire("busy.test")
    assert 1.5 < busy.value.retry_in_s <= 2.1
    with pytest.raises(HostBusy):  # a refused caller did not lengthen the queue
        await gate.acquire("busy.test")


def make_worker(fetch_pool, handler, cfg=None, name="w1"):
    cfg = cfg or make_config()
    fetcher = make_fetcher(cfg, handler, gate=DbHostGate(fetch_pool, cfg))
    return Worker(fetch_pool, cfg, fetcher, worker_id=name)


async def test_worker_runs_job_stores_documents_and_finishes_parent(fetch_pool):
    request_id = await jobs.create_request(fetch_pool, PACKET, [web_child(max_hops=1)], max_attempts=3)
    worker = make_worker(fetch_pool, site)
    assert await worker.run_once() is True and await worker.run_once() is False
    status = await jobs.request_status(fetch_pool, request_id)
    assert status["state"] == "done" and status["sources"][0]["state"] == "done"
    assert status["sources"][0]["result"]["documents"] == 3
    docs = await jobs.request_documents(fetch_pool, request_id)
    assert {d["url"] for d in docs} == {"https://one.test/story", "https://one.test/detail",
                                        "https://three.test/unrelated"}
    for doc in docs:
        assert len(doc["content_sha256"]) == 64 and len(doc["raw_sha256"]) == 64
        assert doc["fetched_at"] and doc["final_url"] and "<" not in doc["content"]
    ctx = await jobs.request_context(fetch_pool, request_id)
    assert ctx["document_count"] == 3 and "https://one.test/story" in ctx["context"]
    await worker.fetcher.aclose()


async def test_worker_retries_with_backoff_then_succeeds(fetch_pool):
    answers = {"n": 0}

    def flaky(request):
        answers["n"] += 1
        return httpx.Response(503) if answers["n"] <= 3 else site(request)

    cfg = make_config(TECTUM_FETCH__HTTP_RETRIES="2", TECTUM_FETCH__JOB_BACKOFF_BASE_S="30")
    request_id = await jobs.create_request(fetch_pool, PACKET, [web_child()], max_attempts=3)
    worker = make_worker(fetch_pool, flaky, cfg)
    assert await worker.run_once() is True  # 3 HTTP attempts, all 503
    row = (await job_rows(fetch_pool, request_id))[0]
    assert row[1:3] == ("queued", 1) and "503" in row[3] and row[4] is True
    assert await worker.run_once() is False  # still backing off
    admin_exec("UPDATE core.jobs SET run_after = now() WHERE parent_id = %s", (request_id,))
    assert await worker.run_once() is True
    assert (await jobs.request_status(fetch_pool, request_id))["state"] == "done"
    await worker.fetcher.aclose()


async def test_worker_blocked_url_fails_without_retry_and_bad_source_is_final(fetch_pool):
    request_id = await jobs.create_request(
        fetch_pool, PACKET, [{"source": "rss", "feed_url": "http://127.0.0.1/feed"},
                       {"source": "telnet"}], max_attempts=3)
    worker = make_worker(fetch_pool, site)
    while await worker.run_once():
        pass
    rows = await job_rows(fetch_pool, request_id)
    assert [r[1] for r in rows] == ["failed", "failed"] and [r[2] for r in rows] == [1, 1]
    assert (await jobs.request_status(fetch_pool, request_id))["state"] == "failed"
    await worker.fetcher.aclose()


async def test_worker_hard_timeout_fails_the_attempt(fetch_pool, monkeypatch):
    import tectum_fetch.worker as worker_module

    async def stall(request):
        await asyncio.sleep(60)

    monkeypatch.setattr(worker_module, "_HARD_GRACE_S", 0.1)
    cfg = make_config(TECTUM_FETCH__JOB_TIME_CAP_S="5", TECTUM_FETCH__HTTP_TIMEOUT_S="30",
                      TECTUM_FETCH__JOB_BACKOFF_BASE_S="60")
    request_id = await jobs.create_request(
        fetch_pool, PACKET, [web_child(time_limit_seconds=5)], max_attempts=3)
    worker = make_worker(fetch_pool, stall, cfg)
    started = time.monotonic()
    await worker.run_once()
    assert time.monotonic() - started < 8
    row = (await job_rows(fetch_pool, request_id))[0]
    assert row[1] == "queued" and "hard time limit" in row[3]
    await worker.fetcher.aclose()


async def test_rate_limited_job_is_deferred_without_spending_an_attempt(fetch_pool):
    cfg = make_config(TECTUM_FETCH__PER_HOST_RPS="1", TECTUM_FETCH__RATE_WAIT_MAX_S="0")
    async with fetch_pool.connection() as conn:
        await conn.execute("INSERT INTO tectum_fetch.host_gate VALUES ('news.test', now() + interval '40 s')")
    request_id = await jobs.create_request(
        fetch_pool, PACKET, [{"source": "rss", "feed_url": "https://news.test/feed"}], max_attempts=3)
    worker = make_worker(fetch_pool, site, cfg)
    await worker.run_once()
    row = (await job_rows(fetch_pool, request_id))[0]
    assert row[1:3] == ("queued", 0) and row[4] is True and "rate limit" in row[3]
    assert (await jobs.request_status(fetch_pool, request_id))["state"] == "running"
    await worker.fetcher.aclose()


async def test_shutdown_hands_a_running_job_back(fetch_pool):
    entered = asyncio.Event()

    async def stall(request):
        entered.set()
        await asyncio.sleep(60)

    import tectum_fetch.worker as worker_module
    request_id = await jobs.create_request(fetch_pool, PACKET, [web_child()], max_attempts=3)
    worker = make_worker(fetch_pool, stall, make_config(TECTUM_FETCH__HTTP_TIMEOUT_S="30"))
    old = worker_module._STOP_GRACE_S
    worker_module._STOP_GRACE_S = 0.2
    try:
        runner = asyncio.create_task(worker.run_forever())
        await asyncio.wait_for(entered.wait(), 5)
        worker.stop.set()  # what SIGTERM does
        await asyncio.wait_for(runner, 5)
    finally:
        worker_module._STOP_GRACE_S = old
    row = (await job_rows(fetch_pool, request_id))[0]
    assert row[1:3] == ("queued", 0) and row[5] is None
    await worker.fetcher.aclose()


async def test_many_workers_drain_a_queue_exactly_once(fetch_pool):
    seen: list[str] = []

    def counting(request):
        seen.append(str(request.url))
        return httpx.Response(200, text=f"<p>page {request.url.path} about the bridge</p>",
                              headers={"content-type": "text/html"})

    children = [web_child(seed_urls=[f"https://h{i % 7}.test/p{i}"]) for i in range(30)]
    request_id = await jobs.create_request(fetch_pool, PACKET, children, max_attempts=3)
    workers = [make_worker(fetch_pool, counting, name=f"w{i}") for i in range(6)]

    async def drain(worker):
        while await worker.run_once():
            pass

    await asyncio.gather(*(drain(w) for w in workers))
    assert sorted(seen) == sorted(f"https://h{i % 7}.test/p{i}" for i in range(30))
    status = await jobs.request_status(fetch_pool, request_id)
    assert status["state"] == "done" and status["result"]["documents"] == 30
    assert len({s["job_id"] for s in status["sources"]}) == 30
    for worker in workers:
        await worker.fetcher.aclose()


async def test_worker_survives_database_outage():
    from tectum_common.db import make_pool

    fetch_pool = make_pool({"host": "127.0.0.1", "port": 1, "dbname": "none",
                            "user": "tectum_fetch", "connect_timeout": 1}, name="tectum-fetch")
    await fetch_pool.open(wait=False)
    worker = Worker(fetch_pool, make_config(), make_fetcher(make_config(), site), worker_id="w")
    runner = asyncio.create_task(worker.run_forever())
    await asyncio.sleep(1.5)
    assert not runner.done(), "worker must keep running while the database is down"
    worker.stop.set()
    await asyncio.wait_for(runner, 15)
    await worker.fetcher.aclose()
    await fetch_pool.close()


async def test_retention_deletes_old_requests_with_their_documents_and_idle_gates(fetch_pool):
    old = await jobs.create_request(fetch_pool, PACKET, [web_child()], max_attempts=3)
    new = await jobs.create_request(fetch_pool, PACKET, [web_child()], max_attempts=3)
    worker = make_worker(fetch_pool, site)
    while await worker.run_once():
        pass
    async with fetch_pool.connection() as conn:
        await conn.execute("UPDATE tectum_fetch.requests SET created_at = now() - interval '40 days' "
                           "WHERE request_id = %s", (old,))
        await conn.execute("INSERT INTO tectum_fetch.host_gate VALUES "
                           "('idle.test', now() - interval '2 hours'), ('busy.test', now())")
    removed = await jobs.cleanup(fetch_pool, retention_days=30, host_gate_idle_s=3600)
    assert removed["requests"] == 1 and removed["host_gate"] >= 1
    assert await jobs.request_documents(fetch_pool, old) == [] and await jobs.request_context(fetch_pool, old) is None
    assert len(await jobs.request_documents(fetch_pool, new)) == 1
    async with fetch_pool.connection() as conn:
        cur = await conn.execute("SELECT host FROM tectum_fetch.host_gate WHERE host LIKE '%%.test' "
                                 "AND host IN ('idle.test', 'busy.test')")
        assert [r[0] for r in await cur.fetchall()] == ["busy.test"]
    # 0 days = keep everything; a second pass has nothing left to do.
    assert (await jobs.cleanup(fetch_pool, retention_days=0, host_gate_idle_s=3600))["requests"] == 0
    assert (await jobs.cleanup(fetch_pool, retention_days=30, host_gate_idle_s=3600)) == {"requests": 0, "host_gate": 0}
    await worker.fetcher.aclose()


async def test_worker_runtime_heartbeats_with_null_url_and_takes_config_from_core(fetch_pool):
    import json

    from tectum_common import ModuleRuntime

    from tectum_fetch.config import DEFAULTS, ConfigView
    from tectum_fetch.manifest import build_manifest
    from tectum_fetch.testing import MODULE_SECRET

    seen = []

    def core(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/token":
            # A module presents its own secret and names only the audience.
            assert request.headers["authorization"] == f"Bearer {MODULE_SECRET}"
            assert json.loads(request.content) == {"aud": "core"}
            return httpx.Response(200, json={"token": "core-token", "expires_at": 4102444800})
        if request.url.path == "/registry/heartbeat":
            assert request.headers["authorization"] == "Bearer core-token"
            seen.append(json.loads(request.content))
            return httpx.Response(200, json={"ok": True, "config_rev": "r1"})
        if request.url.path == "/config/fetch":
            return httpx.Response(200, json={"config": {"per_host_rps": 7, "lease_s": 45}})
        return httpx.Response(404)

    worker = make_worker(fetch_pool, site)
    client = httpx.AsyncClient(transport=httpx.MockTransport(core))
    # What run_worker builds for a portless process.
    rt = ModuleRuntime(build_manifest(), health=worker.health, config_defaults=DEFAULTS,
                       advertise_url=None, http_client=client, configure_logging=False,
                       environ={**BASE_ENV, "TECTUM_INSTANCE": "worker-7"})
    cfg = ConfigView(rt.config)
    await rt.start()
    try:
        assert await rt.heartbeater.beat_once() is True
        body = seen[-1]
        assert set(body) == {"manifest", "health", "instance", "url"}
        assert body["url"] is None and body["instance"] == "worker-7"
        assert body["manifest"]["name"] == "fetch" and body["manifest"]["schema"] == "tectum_fetch"
        assert body["health"]["role"] == "worker" and body["health"]["ok"] is False  # db not checked yet
        assert (cfg().lease_s, cfg().per_host_rps) == (45, 7)
        worker.db_ok = True
        await rt.heartbeater.beat_once()
        assert seen[-1]["health"]["ok"] is True and seen[-1]["health"]["degraded"] == []
    finally:
        await rt.stop()
        await client.aclose()
        await worker.fetcher.aclose()


async def test_worker_keeps_working_when_core_is_down(fetch_pool):
    from tectum_common import ModuleRuntime

    from tectum_fetch.manifest import build_manifest

    def core_down(request):
        raise httpx.ConnectError("core is not running")

    worker = make_worker(fetch_pool, site)
    client = httpx.AsyncClient(transport=httpx.MockTransport(core_down))
    rt = ModuleRuntime(build_manifest(), health=worker.health, advertise_url=None,
                       http_client=client, configure_logging=False, environ=BASE_ENV)
    await rt.start()
    try:
        assert await rt.heartbeater.beat_once() is False and rt.heartbeater.next_delay() <= 60
        request_id = await jobs.create_request(fetch_pool, PACKET, [web_child()], max_attempts=3)
        assert await worker.run_once() is True
        assert (await jobs.request_status(fetch_pool, request_id))["state"] == "done"
    finally:
        await rt.stop()
        await client.aclose()
        await worker.fetcher.aclose()


async def test_worker_waits_for_migrations(fetch_pool):
    await jobs.create_request(fetch_pool, PACKET, [web_child()], max_attempts=3)
    cfg = make_config()
    worker = Worker(fetch_pool, cfg, make_fetcher(cfg, site, gate=DbHostGate(fetch_pool, cfg)),
                    worker_id="early", migrated=lambda: False)
    assert await worker.run_once() is False  # tables are not there yet: do not touch the queue
    await worker.fetcher.aclose()


async def test_crawl_delay_is_shared_across_workers_through_the_db_gate(fetch_pool):
    """Three worker processes that each read the same Crawl-delay space their requests to
    that host by it between them, not each on its own."""
    cfg = make_config(TECTUM_FETCH__PER_HOST_RPS="50", TECTUM_FETCH__RATE_WAIT_MAX_S="600")
    waits: list[float] = []

    async def record(seconds):
        waits.append(round(seconds, 1))

    gates = [DbHostGate(fetch_pool, cfg, sleep=record) for _ in range(3)]
    for i in range(4):
        await gates[i % 3].acquire("polite.test", 3.0)
    assert waits == [3.0, 6.0, 9.0]                  # the first goes at once, then 3 s apart
    waits.clear()
    for i in range(3):
        await gates[i].acquire("other.test")         # no delay asked: the configured rate
    assert all(w <= 0.1 for w in waits)

    tight = make_config(TECTUM_FETCH__PER_HOST_RPS="50", TECTUM_FETCH__RATE_WAIT_MAX_S="5")
    gate = DbHostGate(fetch_pool, tight, sleep=record)
    await gate.acquire("slowpoke.test", 4.0)
    await gate.acquire("slowpoke.test", 4.0)
    with pytest.raises(HostBusy):                    # the queue is now 8 s long: come back later
        await gate.acquire("slowpoke.test", 4.0)
