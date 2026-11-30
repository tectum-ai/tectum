"""Store, recall, TTL, the embed queue and deletion against the throwaway Postgres."""

import json
from datetime import datetime, timedelta, timezone

import httpx
import psycopg
import pytest
from prometheus_client import CollectorRegistry

from tectum_memory import store
from tectum_memory.embed import Embedder
from tectum_memory.service import (
    HealthState,
    MemoryMetrics,
    MemoryService,
    RecallRequest,
    StoreRequest,
)
from tectum_memory.testing import EMBED_ON, FakeEmbedServer, admin_exec, make_config

NOW = lambda: datetime.now(timezone.utc)  # noqa: E731


def make_service(memory_pool, server=None, **overrides):
    cfg = make_config(**{**(EMBED_ON if server else {}), "TECTUM_MEMORY__EMBED__COOLDOWN_S": "0",
                         **overrides})
    embedder = Embedder(cfg, transport=server.transport if server else None)
    return MemoryService(memory_pool, cfg, embedder, HealthState(), MemoryMetrics(CollectorRegistry()),
                         worker_id="test-memory")


def admin(sql, *params):
    return admin_exec(sql, params or None)


def jobs():
    return admin("SELECT state, capability, attempts, payload->>'entry_id', result "
                 "FROM core.jobs WHERE kind = 'memory.embed' ORDER BY id")


LIGHT = StoreRequest(query="What is the speed of light in a vacuum?",
                     content="299,792,458 metres per second.", intent="direct")


async def test_store_then_semantic_recall_counts_hits(memory_pool):
    service = make_service(memory_pool, FakeEmbedServer())
    stored = await service.store(LIGHT)
    assert stored["stored"] and stored["embed_state"] == "ready" and not stored["embed_job_queued"]
    assert jobs() == []

    out = await service.recall(RecallRequest(query="speed of light in vacuum"))
    assert out["hit"] and out["mode"] == "semantic" and out["degraded"] is False
    hit = out["results"][0]
    assert hit["id"] == stored["id"] and hit["content"] == "299,792,458 metres per second."
    assert hit["similarity"] == 1.0 and hit["match"] == "semantic" and hit["hit_count"] == 1
    # a paraphrase: close, not identical. Whether it counts is the threshold's business.
    again = await service.recall(RecallRequest(query="the speed of light, vacuum value", threshold=0.8))
    assert again["hit"] and 0.8 <= again["results"][0]["similarity"] < 1.0
    entry = await service.get(stored["id"])
    assert entry["hit_count"] == 2 and entry["last_used_at"] is not None


async def test_threshold_decides_hit_or_miss(memory_pool):
    service = make_service(memory_pool, FakeEmbedServer())
    await service.store(LIGHT)
    miss = await service.recall(RecallRequest(query="how do heat pumps work"))
    assert miss == {"hit": False, "mode": "semantic", "degraded": False, "threshold": 0.90,
                    "results": []}
    partial = RecallRequest(query="speed of sound")  # shares one of three words
    assert not (await service.recall(partial))["hit"]
    loose = await service.recall(RecallRequest(query="speed of sound", threshold=0.3))
    assert loose["hit"] and loose["threshold"] == 0.3
    strict = make_service(memory_pool, FakeEmbedServer(), TECTUM_MEMORY__HIT_THRESHOLD="0.99")
    assert not (await strict.recall(RecallRequest(query="the speed of light, vacuum value")))["hit"]
    assert (await service.get(1))["hit_count"] == 1  # misses do not count


async def test_ttl_follows_intent_and_zero_means_not_stored(memory_pool):
    service = make_service(memory_pool, FakeEmbedServer())
    expected = {"direct": 365, "reference": 30, "news": 1}
    for intent, days in expected.items():
        out = await service.store(StoreRequest(query=f"question about {intent} topic",
                                               content="answer", intent=intent))
        expires = datetime.fromisoformat(out["expires_at"])
        assert out["ttl_days"] == days and abs(expires - NOW() - timedelta(days=days)) < timedelta(minutes=1)
    for intent in ("logs", "network"):
        out = await service.store(StoreRequest(query=f"{intent} thing", content="x", intent=intent))
        assert out["stored"] is False and "ttl 0" in out["reason"]
    short = await service.store(StoreRequest(query="one off", content="x", ttl_days=0.5))
    assert short["ttl_days"] == 0.5
    assert (await service.store(StoreRequest(query="never", content="x", ttl_days=0)))["stored"] is False
    assert (await service.browse(q=None, intent=None, fetch_request_id=None,
                                 include_expired=True, limit=50, offset=0))["total"] == 4


async def test_expired_entries_are_not_recalled_and_are_cleaned_up(memory_pool):
    service = make_service(memory_pool, FakeEmbedServer())
    stale = await service.store(StoreRequest(query="who won the cup final", content="Team A",
                                             intent="news"))
    fresh = await service.store(LIGHT)
    admin("UPDATE tectum_memory.entries SET expires_at = now() - interval '1 minute' WHERE id = %s",
          stale["id"])
    assert not (await service.recall(RecallRequest(query="who won the cup final")))["hit"]
    listed = await service.browse(q=None, intent=None, fetch_request_id=None,
                                  include_expired=False, limit=10, offset=0)
    assert [e["id"] for e in listed["entries"]] == [fresh["id"]]
    with_expired = await service.browse(q=None, intent=None, fetch_request_id=None,
                                        include_expired=True, limit=10, offset=0)
    assert with_expired["total"] == 2 and with_expired["entries"][1]["expired"] is True
    assert (await service.upkeep())["expired"] == 1
    assert await store.get_entry(memory_pool, stale["id"]) is None


async def test_same_question_replaces_the_entry(memory_pool):
    service = make_service(memory_pool, FakeEmbedServer())
    first = await service.store(StoreRequest(query="Capital of  Australia?", content="Sydney"))
    second = await service.store(StoreRequest(query="capital of australia?", content="Canberra",
                                              intent="direct"))
    assert second["id"] == first["id"] and second["replaced"] and not first["replaced"]
    entry = await service.get(first["id"])
    assert (entry["content"], entry["intent"], entry["ttl_days"]) == ("Canberra", "direct", 365)


async def test_model_down_store_queues_a_gpu_job_and_recall_uses_full_text(memory_pool):
    server = FakeEmbedServer()
    server.up = False
    service = make_service(memory_pool, server)
    stored = await service.store(LIGHT)
    assert stored["stored"] and stored["embed_state"] == "pending" and stored["embed_job_queued"]
    assert jobs() == [("queued", "gpu", 0, str(stored["id"]), None)]
    assert service.health_body()["degraded"] == ["db", "embed"]  # db not checked yet in this test
    await service.store(StoreRequest(query="How do heat pumps move heat?", content="Refrigerant."))

    out = await service.recall(RecallRequest(query="speed of light in vacuum"))
    assert out["hit"] and out["mode"] == "fulltext" and out["degraded"] is True
    hit = out["results"][0]
    assert hit["id"] == stored["id"] and hit["similarity"] is None and hit["coverage"] == 1.0
    assert hit["match"] == "fulltext" and hit["hit_count"] == 1
    # Stemming: "pumps moving" matches "pump move"; an unrelated question still misses.
    assert (await service.recall(RecallRequest(query="heat pumps moving heat")))["results"][0]["content"] == "Refrigerant."
    assert not (await service.recall(RecallRequest(query="capital of australia")))["hit"]
    assert not (await service.recall(RecallRequest(query="speed of sound in water")))["hit"]  # 1 of 3 terms
    assert not (await service.recall(RecallRequest(query="the of and")))["hit"]  # only stop words

    # While the model stays down the job waits; nothing is attempted, nothing is spent.
    await service.check_db()
    assert (await service.upkeep())["embedded"] == 0
    assert [j[0:3] for j in jobs()] == [("queued", "gpu", 0)] * 2


async def test_queued_jobs_are_embedded_when_the_model_comes_back(memory_pool):
    server = FakeEmbedServer()
    server.up = False
    service = make_service(memory_pool, server)
    stored = await service.store(LIGHT)
    await service.store(StoreRequest(query="How do heat pumps move heat?", content="Refrigerant."))
    server.up = True
    assert (await service.upkeep())["embedded"] == 2
    rows = jobs()
    assert [r[0] for r in rows] == ["done", "done"] and rows[0][4]["dims"] == 64
    entry = await service.get(stored["id"])
    assert entry["embed_state"] == "ready" and entry["embed_model"] == "fake-embed"
    out = await service.recall(RecallRequest(query="speed of light in vacuum"))
    assert out["mode"] == "semantic" and out["results"][0]["similarity"] == 1.0
    assert service.health_body()["degraded"] == [] and service.health_body()["embed"] == "ok"
    assert (await service.upkeep())["embedded"] == 0  # nothing left


async def test_model_going_away_mid_queue_defers_without_spending_attempts(memory_pool):
    server = FakeEmbedServer()
    server.up = False
    service = make_service(memory_pool, server)
    await service.store(LIGHT)
    await service.check_db()

    class Flaky(FakeEmbedServer):
        def __call__(self, request):
            raise httpx.ReadTimeout("model unloaded")

    service.embedder._transport = Flaky().transport
    assert await service.process_embed_jobs() == 0
    state, _, attempts, _, _ = jobs()[0]
    assert (state, attempts) == ("queued", 0)
    assert admin("SELECT run_after > now(), error FROM core.jobs WHERE kind = 'memory.embed'")[0] == \
        (True, "embedding model unreachable")


async def test_pending_entries_are_still_found_while_the_model_is_up(memory_pool):
    server = FakeEmbedServer()
    server.up = False
    service = make_service(memory_pool, server)
    pending = await service.store(LIGHT)
    server.up = True
    ready = await service.store(StoreRequest(query="speed of light in glass", content="Slower."))
    out = await service.recall(RecallRequest(query="speed of light in a vacuum", limit=5))
    assert out["mode"] == "semantic"
    by_id = {r["id"]: r["match"] for r in out["results"]}
    # "glass" is not close enough semantically; the entry without a vector is found by its words.
    assert by_id == {pending["id"]: "fulltext"} and ready["id"] not in by_id


async def test_entry_deleted_before_its_job_runs_and_bad_payloads(memory_pool):
    server = FakeEmbedServer()
    server.up = False
    service = make_service(memory_pool, server)
    stored = await service.store(LIGHT)
    assert (await service.forget([stored["id"]]))["deleted"] == 1
    async with memory_pool.connection() as conn:
        await conn.execute("INSERT INTO core.jobs (kind, capability, payload) "
                           "VALUES ('memory.embed', 'gpu', '{}')")
    server.up = True
    await service.check_db()
    assert await service.process_embed_jobs() == 0
    rows = jobs()
    assert rows[0][0] == "done" and rows[0][4] == {"skipped": "entry no longer exists"}
    assert rows[1][0] == "failed"  # a payload nothing can fix


async def test_changing_the_model_requeues_entries_and_other_dimensions_never_collide(memory_pool):
    old = make_service(memory_pool, FakeEmbedServer(dims=64))
    stored = await old.store(LIGHT)
    new_server = FakeEmbedServer(dims=16)
    new = make_service(memory_pool, new_server, TECTUM_MEMORY__EMBED__MODEL="other-embed")
    # Old vectors (64 dims, another model) are ignored rather than compared: no error, no hit...
    out = await new.recall(RecallRequest(query="speed of light in vacuum"))
    assert out["mode"] == "semantic" and out["results"] == []
    # ...until upkeep re-embeds them with the current model.
    report = await new.upkeep()
    assert report["requeued"] == 1 and report["embedded"] == 1
    entry = await new.get(stored["id"])
    assert entry["embed_model"] == "other-embed" and entry["embed_state"] == "ready"
    assert (await new.recall(RecallRequest(query="speed of light in vacuum")))["hit"]
    # Same model name but vectors of another size (e.g. a re-pulled model): still no error.
    odd = make_service(memory_pool, FakeEmbedServer(dims=8), TECTUM_MEMORY__EMBED__MODEL="other-embed")
    assert (await odd.recall(RecallRequest(query="speed of light in vacuum")))["results"] == []


async def test_stale_running_job_is_reclaimed(memory_pool):
    server = FakeEmbedServer()
    server.up = False
    service = make_service(memory_pool, server)
    await service.store(LIGHT)
    job = await store.claim_embed_job(memory_pool, "crashed")
    assert job.attempts == 1 and await store.claim_embed_job(memory_pool, "other") is None
    assert await store.reap_stale_jobs(memory_pool) == 0
    admin("UPDATE core.jobs SET claimed_at = now() - interval '10 minutes' WHERE id = %s", job.id)
    assert await store.reap_stale_jobs(memory_pool) == 1
    server.up = True
    await service.check_db()
    assert await service.process_embed_jobs() == 1


async def test_provenance_links_to_fetch_and_browse_and_search(memory_pool):
    service = make_service(memory_pool, FakeEmbedServer())
    a = await service.store(StoreRequest(
        query="How do heat pumps work?", content="They move heat with a refrigerant cycle.",
        topic="heat pumps", fetch_request_id=41, fetch_document_ids=[7, 8, 9],
        meta={"models": ["m1", "m2"]}, confidence=0.8, source_type="synthesis"))
    b = await service.store(StoreRequest(query="Why is the sky blue?", intent="reference",
                                         content="Rayleigh scattering of sunlight."))
    entry = await service.get(a["id"])
    assert entry["provenance"] == {"fetch_request_id": 41, "fetch_document_ids": [7, 8, 9]}
    assert entry["meta"] == {"models": ["m1", "m2"]} and entry["confidence"] == pytest.approx(0.8)
    recalled = (await service.recall(RecallRequest(query="how do heat pumps work")))["results"][0]
    assert recalled["provenance"]["fetch_document_ids"] == [7, 8, 9]

    browse = lambda **kw: service.browse(**{"q": None, "intent": None, "fetch_request_id": None,  # noqa: E731
                                            "include_expired": False, "limit": 10, "offset": 0, **kw})
    everything = await browse()
    assert everything["total"] == 2 and [e["id"] for e in everything["entries"]] == [b["id"], a["id"]]
    assert [e["id"] for e in (await browse(fetch_request_id=41))["entries"]] == [a["id"]]
    assert [e["id"] for e in (await browse(q="refrigerant"))["entries"]] == [a["id"]]  # in content
    assert [e["id"] for e in (await browse(q="sky"))["entries"]] == [b["id"]]
    assert (await browse(q="volcano"))["total"] == 0
    assert (await browse(limit=1, offset=1))["entries"][0]["id"] == a["id"]
    assert (await browse(intent="news"))["total"] == 0
    assert (await service.get(a["id"]))["hit_count"] == 1  # browsing is not a hit


async def test_forget_by_id_and_by_filter(memory_pool):
    service = make_service(memory_pool, FakeEmbedServer())
    ids = [(await service.store(StoreRequest(query=f"news item number {i}", content="x",
                                             intent="news")))["id"] for i in range(3)]
    keep = await service.store(LIGHT)
    assert await service.forget([ids[0], 9999]) == {"deleted": 1, "requested": 2}
    admin("UPDATE tectum_memory.entries SET created_at = now() - interval '10 days' WHERE id = %s",
          ids[1])
    assert (await service.forget_where(intent="news", older_than_days=5, expired=False))["deleted"] == 1
    assert (await service.forget_where(intent=None, older_than_days=None, expired=True))["deleted"] == 0
    assert (await service.forget_where(intent="news", older_than_days=None, expired=False))["deleted"] == 1
    assert (await service.get(keep["id"]))["query"].startswith("What is the speed")


async def test_role_is_limited_to_its_schema_and_the_queue(memory_pool):
    async with memory_pool.connection() as conn:
        for forbidden in ("SELECT * FROM core.services", "DELETE FROM core.jobs",
                          "SELECT * FROM core.call_log", "CREATE TABLE core.x (i int)"):
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                await conn.execute(forbidden)
        cur = await conn.execute("SELECT filename FROM core.migrations WHERE module = 'memory'")
        assert [r[0] for r in await cur.fetchall()] == ["001_memory.sql"]


async def test_content_is_capped(memory_pool):
    service = make_service(memory_pool, FakeEmbedServer(), TECTUM_MEMORY__MAX_CONTENT_CHARS="100")
    out = await service.store(StoreRequest(query="long answer", content="x" * 5000))
    assert out["truncated"] and len((await service.get(out["id"]))["content"]) == 100
    assert json.dumps(out)  # the result is plain JSON
