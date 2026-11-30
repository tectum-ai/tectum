"""Ask -> queue -> worker -> stored divergence -> API and MCP, against the throwaway Postgres."""

import json
from pathlib import Path

import httpx
import pytest
from prometheus_client import CollectorRegistry

from tectum_reason import store
from tectum_reason.api import create_app
from tectum_reason.config import Env
from tectum_reason.directory import ModelDirectory
from tectum_reason.llm import ModelClient
from tectum_common.arbiter import Busy, Lease, Refused

from tectum_reason.service import NotAllowed, AskRequest, HealthState, ReasonMetrics, ReasonService
from tectum_reason.testing import (
    BASE_ENV, MODULE_SECRET, FakeModelServer, FakePeers, admin_exec, lineup_env, make_config,
    test_token as make_token,
)
from tectum_reason.worker import Worker

MIGRATIONS = str(Path(__file__).resolve().parent.parent / "migrations")
FACTS = "The bridge opened in 1932. It carries eight lanes of traffic."
AGREE = {"m1": FACTS, "m2": FACTS, "m3": FACTS}
Q = "When did the harbour bridge open?"


def setup(pool, server, peers=None, **overrides):
    # Every model the fake endpoint has is named as a contributor: nothing is picked by itself.
    cfg = make_config(**{**lineup_env(list(server.answers), synthesis="m1"), **overrides})
    peers = peers or FakePeers()
    client = ModelClient(transport=server.transport)
    service = ReasonService(pool, cfg, peers, HealthState(), ReasonMetrics(CollectorRegistry()))
    worker = Worker(pool, cfg, ModelDirectory(None, cfg, client), client, peers, worker_id="w1")
    return service, worker, peers


def job_rows():
    return admin_exec("SELECT state, capability, attempts, kind FROM core.jobs "
                      "WHERE kind = 'reason.run' ORDER BY id")


async def test_ask_returns_a_run_id_and_queues_a_gpu_job(reason_pool):
    service, worker, _ = setup(reason_pool, FakeModelServer(AGREE))
    out = await service.ask(AskRequest(question=Q))
    assert out == {"run_id": out["run_id"], "state": "queued", "source": "quorum"}
    assert job_rows() == [("queued", "gpu", 0, "reason.run")]
    run = await service.status(out["run_id"])
    assert run["state"] == "queued" and run["answers"] == [] and run["synthesis"] is None
    assert run["topic"] == "bridge harbour open" and run["intent"] == "reference"


async def test_full_run_stores_answers_similarities_claims_drift_and_synthesis(reason_pool):
    server = FakeModelServer({**AGREE, "odd": "Bananas are a yellow tropical fruit."})
    service, worker, peers = setup(reason_pool, server)
    run_id = (await service.ask(AskRequest(question=Q)))["run_id"]
    assert await worker.run_once() == "done" and await worker.run_once() == "idle"
    assert job_rows()[0][:3] == ("done", "gpu", 1)

    run = await service.status(run_id)
    assert run["state"] == "done" and run["source"] == "quorum" and run["error"] is None
    assert run["claim_counts"] == {"majority": 2, "solo": 1} and 0 < run["agreement"] < 1
    assert run["synthesis_method"] == "model" and run["synthesis"].startswith("SYNTHESIS FROM TABLE")
    assert [a["model"] for a in run["answers"]] == ["m1", "m2", "m3", "odd"]
    # contributors run one at a time by default (reason.contributors_one_at_a_time)
    assert run["plan"]["mode"] == "sequential"
    assert [b["parallel"] for b in run["plan"]["batches"]] == [["m1"], ["m2"], ["m3"], ["odd"]]

    report = await service.divergence(run_id)
    assert [a["content"] for a in report["answers"]][3] == "Bananas are a yellow tropical fruit."
    assert len(report["similarities"]) == 6  # every pair of four models
    pairs = {(s["model_a"], s["model_b"]): s["similarity"] for s in report["similarities"]}
    assert pairs[("m1", "m2")] == 1.0 and pairs[("m1", "odd")] < 0.2
    solo = next(c for c in report["claims"] if c["label"] == "solo")
    assert solo["models"] == ["odd"] and solo["wordings"] == [
        {"model": "odd", "claim": "Bananas are a yellow tropical fruit."}]
    majority = next(c for c in report["claims"] if c["label"] == "majority")
    assert majority["models"] == ["m1", "m2", "m3"] and len(majority["wordings"]) == 3
    assert report["model_drift"][0]["model"] == "odd"  # furthest from the group, listed first
    assert report["similarity_method"] == "embedding"

    # Not grounded and the models did not agree enough: the synthesis is not kept.
    assert peers.remembered == [] and run["memory_entry_id"] is None
    assert any(n.startswith("not kept in memory: not grounded, and agreement") for n in run["notes"])


async def test_agreed_run_is_stored_in_memory_with_what_made_it_trustworthy(reason_pool):
    service, worker, peers = setup(reason_pool, FakeModelServer(AGREE))
    run_id = (await service.ask(AskRequest(question=Q)))["run_id"]
    assert await worker.run_once() == "done"
    run = await service.status(run_id)
    remembered = peers.remembered[0]
    assert remembered["query"] == Q and remembered["content"] == run["synthesis"]
    assert remembered["source_type"] == "synthesis" and remembered["confidence"] == 1.0
    meta = remembered["meta"]
    assert meta["reason_run_id"] == run_id and meta["models"] == ["m1", "m2", "m3"]
    assert (meta["grounded"], meta["agreement"], meta["contributors"]) == (False, 1.0, 3)
    assert meta["synthesis_method"] == "model"
    assert run["memory_entry_id"] == 901 and not any("not kept" in n for n in run["notes"])


@pytest.mark.parametrize("answers,overrides,context,stored,why", [
    # two models in full agreement are still only two (the shared-mistake case)
    ({"m1": FACTS, "m2": FACTS}, {}, None, False, "only 2 model(s) answered"),
    # ...unless the run was grounded by fetched sources
    ({"m1": FACTS, "m2": FACTS}, {}, "Fetched: the bridge opened in 1932.", True, ""),
    # grounded, but a model that declines to answer is not worth remembering
    ({"m1": "I do not have information about that bridge.", "m2": FACTS}, {}, "Fetched text.",
     False, None),
    # the owner may loosen the rule in tectum.yaml
    ({"m1": FACTS, "m2": FACTS}, {"TECTUM_REASON__STORE_MIN_CONTRIBUTORS": "2"}, None, True, ""),
    ({"m1": FACTS, "m2": FACTS, "m3": FACTS}, {"TECTUM_REASON__STORE_TO_MEMORY": "false"}, None,
     False, None),
])
async def test_store_policy(reason_pool, answers, overrides, context, stored, why):
    peers = FakePeers(context=context)
    service, worker, _ = setup(reason_pool, FakeModelServer(answers), peers, **overrides)
    run_id = (await service.ask(AskRequest(question=Q)))["run_id"]
    assert await worker.run_once() == "done"
    run = await service.status(run_id)
    if why is None:      # decided by something other than the grounded/agreement rule
        stored_now = bool(peers.remembered)
        assert stored_now is stored
        return
    assert bool(peers.remembered) is stored
    if stored:
        assert peers.remembered[0]["meta"]["grounded"] is (context is not None)
        assert run["memory_entry_id"] is not None
    else:
        assert any(why in n for n in run["notes"]) and run["memory_entry_id"] is None


async def test_template_fallback_and_non_answers_are_never_stored(reason_pool):
    # Grounded and unanimous, but the synthesis model is down: the template writes the text.
    server = FakeModelServer(AGREE, broken={"synthesis"})
    peers = FakePeers(context="Fetched: the bridge opened in 1932.")
    service, worker, _ = setup(reason_pool, server, peers)
    run_id = (await service.ask(AskRequest(question=Q)))["run_id"]
    assert await worker.run_once() == "done"
    run = await service.status(run_id)
    assert run["synthesis_method"] == "template" and run["synthesis"]
    assert peers.remembered == []
    assert any("template fallback" in n for n in run["notes"])

    # Grounded and unanimous, and the synthesis model answers with a refusal.
    server = FakeModelServer(AGREE)
    server.synthesis_text = "I do not have enough information to answer this question."
    peers = FakePeers(context="Fetched: unrelated text.")
    service, worker, _ = setup(reason_pool, server, peers)
    run_id = (await service.ask(AskRequest(question="Something else entirely?")))["run_id"]
    assert await worker.run_once() == "done"
    run = await service.status(run_id)
    assert run["synthesis_method"] == "model" and peers.remembered == []
    assert any("non-answer" in n for n in run["notes"])


async def test_split_run_keeps_both_sides_as_contested_rows(reason_pool):
    old, new = "The bridge opened in 1932.", "The bridge opened in 1937."
    service, worker, peers = setup(reason_pool, FakeModelServer({"m1": old, "m2": old, "m3": new, "m4": new}))
    run_id = (await service.ask(AskRequest(question=Q)))["run_id"]
    assert await worker.run_once() == "done"
    report = await service.divergence(run_id)
    assert [(c["label"], c["models"], c["claim"]) for c in report["claims"]] == [
        ("contested", ["m1", "m2"], old), ("contested", ["m3", "m4"], new)]
    assert report["claims"][0]["contradicts"] == [1] and report["claims"][1]["contradicts"] == [0]
    assert "1932" in report["synthesis"] and "1937" in report["synthesis"]
    assert peers.remembered == []        # a 2-against-2 split, ungrounded: not worth repeating
    listed = (await service.runs(state="done", limit=10, offset=0))["runs"][0]
    assert listed["id"] == run_id and listed["contested"] == 2 and listed["answers"] == 4


async def test_question_asked_while_the_model_host_is_off_waits_then_is_answered(reason_pool):
    server = FakeModelServer(AGREE)
    server.up = False
    service, worker, _ = setup(reason_pool, server)
    run_id = (await service.ask(AskRequest(question=Q)))["run_id"]   # accepted while off
    assert await worker.run_once() == "no-models"
    assert worker.health()["model_access"] is False and "models" in worker.health()["degraded"]
    assert job_rows() == [("queued", "gpu", 0, "reason.run")]         # untouched: nothing spent
    assert (await service.status(run_id))["state"] == "queued"

    server.up = True
    worker.directory.invalidate()
    assert await worker.run_once() == "done"
    assert worker.health()["model_access"] is True
    assert (await service.status(run_id))["state"] == "done"


async def test_model_host_going_away_mid_run_puts_the_run_back_without_spending_an_attempt(reason_pool):
    class DiesAfterListing(FakeModelServer):
        def __call__(self, request):
            if request.url.path not in ("/api/version", "/api/tags"):   # up while listed
                raise httpx.ConnectError("host went to sleep")
            return super().__call__(request)

    service, worker, _ = setup(reason_pool, DiesAfterListing(AGREE))
    run_id = (await service.ask(AskRequest(question=Q)))["run_id"]
    assert await worker.run_once() == "waiting"
    assert job_rows()[0][:3] == ("queued", "gpu", 0)
    run = await service.status(run_id)
    assert run["state"] == "queued" and any("waiting for it" in n for n in run["notes"])


async def test_one_model_down_still_finishes_and_too_few_answers_retries_then_fails(reason_pool):
    down = {"m1": FACTS, "m2": httpx.ReadTimeout("slow"), "m3": FACTS}
    service, worker, _ = setup(reason_pool, FakeModelServer(down))
    run_id = (await service.ask(AskRequest(question=Q)))["run_id"]
    assert await worker.run_once() == "done"
    run = await service.status(run_id)
    assert [(a["model"], a["ok"]) for a in run["answers"]] == [("m1", True), ("m2", False), ("m3", True)]
    assert run["claim_counts"] == {"consensus": 2} and any("m2 did not answer" in n for n in run["notes"])

    service, worker, _ = setup(reason_pool, FakeModelServer({"m1": FACTS, "m2": None, "m3": None}),
                               TECTUM_REASON__MIN_ANSWERS="2", TECTUM_REASON__JOB_MAX_ATTEMPTS="2")
    run_id = (await service.ask(AskRequest(question="Another question about tides?")))["run_id"]
    assert await worker.run_once() == "queued"                      # first attempt: retry later
    assert (await service.status(run_id))["state"] == "queued"
    admin_exec("UPDATE core.jobs SET run_after = now() WHERE kind = 'reason.run'")
    assert await worker.run_once() == "failed"                      # attempts used up
    run = await service.status(run_id)
    assert run["state"] == "failed" and "too few answers (1 of 3)" in run["error"]


async def test_memory_hit_answers_at_once_without_any_model(reason_pool):
    def explode(request):
        raise AssertionError("no model may be called")

    hit = {"id": 42, "content": "It opened in 1932.", "similarity": 0.95, "match": "semantic",
           "provenance": {"fetch_request_id": 7, "fetch_document_ids": [1, 2]}}
    peers = FakePeers(memory_hit=hit)
    cfg = make_config(**lineup_env(["m1"], "m1"))
    service = ReasonService(reason_pool, cfg, peers, HealthState(), ReasonMetrics(CollectorRegistry()))
    out = await service.ask(AskRequest(question=Q))
    assert out["state"] == "done" and out["source"] == "memory" and job_rows() == []
    run = await service.status(out["run_id"])
    assert run["synthesis"] == "It opened in 1932." and run["synthesis_method"] == "memory"
    assert run["memory_entry_id"] == 42 and run["fetch_request_id"] == 7
    assert "answered from memory entry 42" in run["notes"][0]
    fresh = await service.ask(AskRequest(question=Q, use_memory=False))   # caller insists on a new run
    assert fresh["state"] == "queued"


async def test_grounding_fetches_for_news_and_records_provenance(reason_pool):
    server = FakeModelServer(AGREE)
    peers = FakePeers(intent="news", context="Fetched: the bridge opened on 19 March 1932.")
    service, worker, _ = setup(reason_pool, server, peers)
    run_id = (await service.ask(AskRequest(question=Q)))["run_id"]
    assert await worker.run_once() == "done"
    run = await service.status(run_id)
    assert peers.grounded == [(Q, "quick")] and run["intent"] == "news"
    assert run["fetch_request_id"] == 77 and run["fetch_document_ids"] == [5, 6]
    assert run["context_chars"] == len(peers.context)
    assert all("19 March 1932" in m[1]["content"] for m in server.contributor_messages.values())
    assert peers.remembered[0]["fetch_request_id"] == 77 and peers.remembered[0]["fetch_document_ids"] == [5, 6]

    assert peers.remembered[0]["meta"]["grounded"] is True

    # Every question is grounded by default; fetch being down is a note, not a failure.
    peers2 = FakePeers(context=None)
    service, worker, _ = setup(reason_pool, FakeModelServer(AGREE), peers2)
    plain = (await service.ask(AskRequest(question="How do tides work exactly?")))["run_id"]
    skipped = (await service.ask(AskRequest(question="How do locks work exactly?", grounding="never")))["run_id"]
    assert await worker.run_once() == "done" and await worker.run_once() == "done"
    assert peers2.grounded == [("How do tides work exactly?", "quick")]
    assert any("fetch module could not be reached" in n for n in (await service.status(plain))["notes"])
    assert (await service.status(plain))["fetch_request_id"] is None
    assert not any("fetch" in n for n in (await service.status(skipped))["notes"])
    # three models agreeing still gets the ungrounded answer stored, and says it was not grounded
    assert [r["meta"]["grounded"] for r in peers2.remembered] == [False, False]


async def test_a_direct_question_is_not_grounded_unless_asked(reason_pool):
    peers = FakePeers(intent="direct", needs_quorum=False, context="Fetched text.")
    service, worker, _ = setup(reason_pool, FakeModelServer(AGREE), peers)
    await service.ask(AskRequest(question="What is 2+2?"))
    forced = (await service.ask(AskRequest(question="What is 3+3?", grounding="always")))["run_id"]
    assert await worker.run_once() == "done" and await worker.run_once() == "done"
    assert peers.grounded == [("What is 3+3?", "quick")]
    assert (await service.status(forced))["fetch_request_id"] == 77
    # one model, ungrounded: not kept. One model, grounded: kept.
    assert [r["query"] for r in peers.remembered] == ["What is 3+3?"]


@pytest.mark.parametrize("intent", ["logs", "network"])
async def test_questions_about_the_sites_own_logs_or_network_are_not_grounded_unless_asked(reason_pool, intent):
    peers = FakePeers(intent=intent, context="Fetched text.")
    service, worker, _ = setup(reason_pool, FakeModelServer(AGREE), peers)
    auto = (await service.ask(AskRequest(question="Why did the uplink flap last night?")))["run_id"]
    forced = (await service.ask(AskRequest(question="Why did the uplink flap today?", grounding="always")))["run_id"]
    assert await worker.run_once() == "done" and await worker.run_once() == "done"
    assert peers.grounded == [("Why did the uplink flap today?", "quick")]
    assert (await service.status(auto))["fetch_request_id"] is None
    assert not any("fetch" in n for n in (await service.status(auto))["notes"])
    assert (await service.status(forced))["fetch_request_id"] == 77


async def test_direct_question_asks_one_model_and_peers_being_down_changes_nothing_else(reason_pool):
    server = FakeModelServer(AGREE)
    service, worker, peers = setup(reason_pool, server, FakePeers(intent="direct", needs_quorum=False))
    run_id = (await service.ask(AskRequest(question="What is 2+2?")))["run_id"]
    assert await worker.run_once() == "done"
    run = await service.status(run_id)
    assert len(run["answers"]) == 1 and run["claim_counts"] == {"solo": 2}
    assert any("single model" in n for n in run["notes"])

    offline = FakePeers(intent=None)        # fetch unreachable: no classification
    offline.memory_up = False               # memory unreachable: nothing stored
    service, worker, _ = setup(reason_pool, FakeModelServer(AGREE), offline)
    run_id = (await service.ask(AskRequest(question=Q)))["run_id"]
    assert await worker.run_once() == "done"
    run = await service.status(run_id)
    assert run["state"] == "done" and run["intent"] == "reference" and run["memory_entry_id"] is None


async def test_request_can_name_its_own_models(reason_pool):
    server = FakeModelServer({**AGREE, "m4": FACTS})
    service, worker, _ = setup(reason_pool, server)
    run_id = (await service.ask(AskRequest(question=Q, models=["m2", "m4", "ghost"],
                                           synthesis_model="m4", store=False)))["run_id"]
    assert await worker.run_once() == "done"
    run = await service.status(run_id)
    assert [a["model"] for a in run["answers"]] == ["m2", "m4"] and run["synthesis_model"] == "m4"
    assert any("ghost is not on any endpoint" in n for n in run["notes"])


async def test_drift_history_per_model_and_topic(reason_pool):
    outlier = {**AGREE, "odd": "Bananas are a yellow tropical fruit."}
    service, worker, _ = setup(reason_pool, FakeModelServer(outlier))
    for question, topic in ((Q, "bridges"), ("When was the bridge finished?", "bridges"),
                            ("How do tides work?", "oceans")):
        await service.ask(AskRequest(question=question, topic=topic))
    while await worker.run_once() == "done":
        pass
    everything = await service.model_drift(model=None, topic=None, intent=None, limit=100)
    assert len(everything["history"]) == 12 and everything["summary"][0]["model"] == "odd"
    assert everything["summary"][0]["runs"] == 3 and everything["summary"][0]["solo_claims"] == 3
    assert everything["summary"][0]["mean_drift"] > everything["summary"][-1]["mean_drift"]
    odd = await service.model_drift(model="odd", topic="bridges", intent=None, limit=100)
    assert [(h["model"], h["topic"]) for h in odd["history"]] == [("odd", "bridges")] * 2
    assert odd["history"][0]["run_id"] > odd["history"][1]["run_id"]   # newest first
    assert all(h["method"] == "embedding" and h["answered"] == 4 for h in odd["history"])
    assert (await service.model_drift(model="m1", topic="oceans", intent="reference", limit=5)
            )["summary"][0]["runs"] == 1
    assert (await service.model_drift(model="nobody", topic=None, intent=None, limit=5)) == {
        "filter": {"model": "nobody", "topic": None, "intent": None}, "summary": [], "history": []}


async def test_stale_run_is_reclaimed(reason_pool):
    service, worker, _ = setup(reason_pool, FakeModelServer(AGREE))
    run_id = (await service.ask(AskRequest(question=Q)))["run_id"]
    job, run = await store.claim_run(reason_pool, "crashed-worker")
    assert (await service.status(run_id))["state"] == "running"
    assert await store.reap(reason_pool, 600) == 0
    admin_exec("UPDATE core.jobs SET claimed_at = now() - interval '20 minutes' WHERE id = %s", (job.id,))
    assert await store.reap(reason_pool, 600) == 1
    assert (await service.status(run_id))["state"] == "queued"
    assert await worker.run_once() == "done"


# ── HTTP and MCP ─────────────────────────────────────────────────────────────


class Harness:
    def __init__(self, app, client, worker, server, peers):
        self.app, self.client, self.worker, self.server, self.peers = app, client, worker, server, peers
        self.auth = {"Authorization": f"Bearer {make_token()}"}


@pytest.fixture
async def api(reason_pool):
    server, peers = FakeModelServer({**AGREE, "odd": "Bananas are a yellow tropical fruit."}), FakePeers()
    environ = {**BASE_ENV, **lineup_env(list(server.answers), synthesis="m1")}
    app = create_app(Env(migrations_dir=MIGRATIONS), environ=environ, pool=reason_pool, peers=peers,
                     background=False, heartbeat=False, model_transport=server.transport)
    cfg = app.state.service.config
    client = ModelClient(transport=server.transport)
    worker = Worker(reason_pool, cfg, ModelDirectory(None, cfg, client), client, peers, worker_id="w-api")
    async with app.router.lifespan_context(app):
        await app.state.tectum.db.migrate_once()
        await app.state.service.check_db()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://reason.test") as c:
            yield Harness(app, c, worker, server, peers)


async def test_contract_endpoints_and_auth(api):
    health = await api.client.get("/health")
    assert health.status_code == 200 and health.json()["ok"] is True
    manifest = (await api.client.get("/manifest")).json()
    assert manifest["name"] == "reason" and manifest["port"] == 4720 and manifest["schema"] == "tectum_reason"
    assert manifest["capabilities"] == ["cpu", "gpu"] and len(manifest["tools"]) == 5
    for method, path in (("POST", "/ask"), ("GET", "/runs"), ("GET", "/runs/1"),
                         ("GET", "/runs/1/divergence"), ("GET", "/drift"), ("GET", "/models"),
                         ("POST", "/mcp")):
        for headers in ({}, {"Authorization": "Bearer " + make_token(aud="memory")},
                        {"Authorization": "Bearer " + make_token(secret="someone-elses-secret" + "x" * 30)},
                        {"Authorization": "Bearer " + MODULE_SECRET}):
            resp = await api.client.request(method, path, headers=headers, json={"question": "q"})
            assert resp.status_code == 401, (path, headers)


async def test_ask_poll_and_reports_over_http(api):
    resp = await api.client.post("/ask", headers=api.auth, json={"question": Q, "topic": "bridges"})
    assert resp.status_code == 202 and resp.json()["state"] == "queued"
    run_id = resp.json()["run_id"]
    assert (await api.client.get(f"/runs/{run_id}", headers=api.auth)).json()["state"] == "queued"
    assert await api.worker.run_once() == "done"
    run = (await api.client.get(f"/runs/{run_id}", headers=api.auth)).json()
    assert run["state"] == "done" and run["claim_counts"] == {"majority": 2, "solo": 1}
    # each answer says where it ran and how long it took
    assert {(x["endpoint"], type(x["seconds"])) for x in run["answers"]} == {("local", float)}
    assert all(x["seconds"] == round(x["duration_ms"] / 1000, 2) for x in run["answers"])
    report = (await api.client.get(f"/runs/{run_id}/divergence", headers=api.auth)).json()
    assert all(x["endpoint"] == "local" and x["seconds"] is not None for x in report["answers"])
    assert len(report["answers"]) == 4 and len(report["claims"]) == 3 and report["model_drift"][0]["model"] == "odd"
    drift = (await api.client.get("/drift", headers=api.auth, params={"topic": "bridges"})).json()
    assert drift["summary"][0]["model"] == "odd" and len(drift["history"]) == 4
    listing = (await api.client.get("/runs", headers=api.auth, params={"state": "done"})).json()
    assert [r["id"] for r in listing["runs"]] == [run_id]
    lineup = (await api.client.get("/models", headers=api.auth)).json()
    assert lineup["reachable"] is True and lineup["synthesis"] == "m1" and lineup["embed"] == "fake-embed"
    assert {m["model"] for m in lineup["available"] if m["embedding"]} == {"fake-embed"}
    assert sorted(lineup["contributors"]) == ["m1", "m2", "m3", "odd"]
    assert lineup["plan"]["mode"] == "sequential"            # one at a time, 5 GB at 1.2x each
    assert [b["vram_gb"] for b in lineup["plan"]["batches"]] == [6.0] * 4
    api.peers.memory_hit = {"id": 5, "content": "1932.", "similarity": 0.9, "match": "semantic",
                            "provenance": {}}
    from_memory = await api.client.post("/ask", headers=api.auth, json={"question": Q})
    assert from_memory.status_code == 200 and from_memory.json()["run"]["synthesis"] == "1932."
    api.peers.memory_hit = None
    for bad in ({}, {"question": ""}, {"question": "q", "grounding": "sometimes"},
                {"question": "q", "models": ["m"] * 9}):
        assert (await api.client.post("/ask", headers=api.auth, json=bad)).status_code == 422
    assert (await api.client.get("/runs/99999", headers=api.auth)).status_code == 404
    assert (await api.client.get("/runs/99999/divergence", headers=api.auth)).status_code == 404
    metrics = (await api.client.get("/metrics")).text
    assert 'tectum_reason_asks_total{outcome="queued"} 1.0' in metrics


async def test_mcp_tools(api):
    async def call(name, args):
        resp = await api.client.post("/mcp", headers=api.auth, json={
            "jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}})
        return resp.json()["result"]

    listed = (await api.client.post("/mcp", headers=api.auth, json={
        "jsonrpc": "2.0", "id": 1, "method": "tools/list"})).json()["result"]["tools"]
    assert sorted(t["name"] for t in listed) == sorted((await api.client.get("/manifest")).json()["tools"])

    asked = await call("reason_ask", {"question": Q, "topic": "bridges"})
    assert asked["isError"] is False and asked["structuredContent"]["state"] == "queued"
    run_id = asked["structuredContent"]["run_id"]
    # a run that is not finished says what to do next: poll, do not ask again
    hint = asked["structuredContent"]["next"]
    assert "reason_status" in hint and f"run_id {run_id}" in hint and "Do not ask the question again" in hint
    ask_tool = next(t for t in listed if t["name"] == "reason_ask")
    wait_schema = ask_tool["inputSchema"]["properties"]["wait_seconds"]
    assert wait_schema["maximum"] == 25 and wait_schema["default"] == 0 and "poll reason_status" in ask_tool["description"]
    assert (await call("reason_status", {"run_id": run_id}))["structuredContent"]["state"] == "queued"
    assert await api.worker.run_once() == "done"
    status = (await call("reason_status", {"run_id": run_id}))["structuredContent"]
    assert status["state"] == "done" and status["synthesis"].startswith("SYNTHESIS FROM TABLE")
    runs = (await call("reason_runs", {"limit": 5}))["structuredContent"]["runs"]
    assert runs[0]["id"] == run_id
    report = (await call("reason_divergence", {"run_id": run_id}))["structuredContent"]
    assert {c["label"] for c in report["claims"]} == {"majority", "solo"}
    assert json.dumps(report)  # the whole report is plain JSON
    drift = (await call("reason_model_drift", {"model": "odd"}))["structuredContent"]
    assert drift["summary"][0]["runs"] == 1 and drift["history"][0]["topic"] == "bridges"

    # Answered from memory: reason_ask returns the answer directly.
    api.peers.memory_hit = {"id": 5, "content": "1932.", "similarity": 0.9, "match": "semantic",
                            "provenance": {}}
    remembered = (await call("reason_ask", {"question": Q}))["structuredContent"]
    assert remembered["state"] == "done" and remembered["source"] == "memory" and remembered["synthesis"] == "1932."
    assert "next" not in remembered
    for name, args in (("reason_status", {"run_id": 99999}), ("reason_divergence", {"run_id": 99999}),
                       ("reason_ask", {}), ("reason_ask", {"question": "q", "surprise": 1})):
        assert (await call(name, args))["isError"] is True
    api.peers.memory_hit = None
    # a wait that ends before the run does is not an error: the run is queued, poll it
    import time
    started = time.monotonic()
    waited = await call("reason_ask", {"question": Q + " again?", "wait_seconds": 0.2})
    assert waited["isError"] is False and waited["structuredContent"]["state"] in ("queued", "running")
    assert "next" in waited["structuredContent"] and time.monotonic() - started < 5
    assert (await call("reason_ask", {"question": "q", "wait_seconds": -1}))["isError"] is True
    assert (await call("reason_ask", {"question": "q", "wait_seconds": "long"}))["isError"] is True
    from tectum_reason.service import MAX_WAIT_S
    assert MAX_WAIT_S == 25


async def test_api_starts_with_database_down_and_says_so():
    environ = {**BASE_ENV, **lineup_env(["m1"], "m1"), "DATABASE_HOST": "127.0.0.1", "DATABASE_PORT": "1"}
    app = create_app(Env(migrations_dir=MIGRATIONS), environ=environ, peers=FakePeers(),
                     background=False, heartbeat=False)
    async with app.router.lifespan_context(app):
        assert await app.state.service.check_db() is False
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://r") as c:
            health = await c.get("/health")
            assert health.status_code == 503 and health.json()["degraded"] == ["db"]
            down = await c.post("/ask", headers={"Authorization": f"Bearer {make_token()}"},
                                json={"question": "anything"})
            assert down.status_code == 503 and down.headers["retry-after"] == "5"


async def test_runs_retention_deletes_old_finished_runs_and_their_data_only(reason_pool):
    service, worker, _ = setup(reason_pool, FakeModelServer(AGREE))
    ids = {}
    for name in ("old_done", "recent_done", "old_failed", "old_queued"):
        ids[name] = (await service.ask(AskRequest(question=f"{Q} ({name})")))["run_id"]
    assert await worker.run_once() == "done" and await worker.run_once() == "done"
    admin_exec("UPDATE tectum_reason.runs SET state = 'failed', finished_at = now() WHERE id = %s",
               (ids["old_failed"],))
    for name in ("old_done", "old_failed"):
        admin_exec("UPDATE tectum_reason.runs SET finished_at = now() - interval '100 days' WHERE id = %s",
                   (ids[name],))
    admin_exec("UPDATE tectum_reason.runs SET created_at = now() - interval '100 days' WHERE id = %s",
               (ids["old_queued"],))

    def rows(table):
        return {r[0] for r in admin_exec(f"SELECT DISTINCT run_id FROM tectum_reason.{table}")}

    assert ids["old_done"] in rows("answers") and ids["old_done"] in rows("model_drift")

    assert await worker.retention(now=0.0) == 2
    left = {r[0] for r in admin_exec("SELECT id FROM tectum_reason.runs")}
    assert left == {ids["recent_done"], ids["old_queued"]}        # an unfinished run is never deleted
    for table in ("answers", "similarities", "claims", "claim_mentions"):
        assert ids["old_done"] not in rows(table), table
    # the drift history outlives its run: rows kept, run_id a plain number, still served
    assert ids["old_done"] in rows("model_drift")
    assert admin_exec("SELECT count(*) FROM pg_constraint WHERE contype = 'f' "
                      "AND conrelid = 'tectum_reason.model_drift'::regclass")[0][0] == 0
    history = (await service.model_drift(model=None, topic=None, intent=None, limit=100))["history"]
    assert ids["old_done"] in {row["run_id"] for row in history}
    # ... until its own, longer retention (730 days) is over
    admin_exec("UPDATE tectum_reason.model_drift SET created_at = now() - interval '800 days' "
               "WHERE run_id = %s", (ids["old_done"],))
    worker._next_retention = 0.0
    await worker.retention(now=0.0)
    assert ids["old_done"] not in rows("model_drift") and ids["recent_done"] in rows("model_drift")
    forever = setup(reason_pool, FakeModelServer(AGREE), TECTUM_REASON__MODEL_DRIFT_RETENTION_DAYS="0")[1]
    admin_exec("UPDATE tectum_reason.model_drift SET created_at = now() - interval '9000 days'")
    await forever.retention(now=0.0)
    assert ids["recent_done"] in rows("model_drift")
    assert ids["recent_done"] in rows("answers")
    assert await service.status(ids["recent_done"])

    # hourly once caught up; 0 keeps everything
    assert await worker.retention(now=10.0) == 0 and worker._next_retention == 3600.0
    admin_exec("UPDATE tectum_reason.runs SET finished_at = now() - interval '100 days' WHERE id = %s",
               (ids["recent_done"],))
    service, keep_all, _ = setup(reason_pool, FakeModelServer(AGREE),
                                 TECTUM_REASON__RUNS_RETENTION_DAYS="0")
    assert await keep_all.retention(now=0.0) == 0
    assert ids["recent_done"] in {r[0] for r in admin_exec("SELECT id FROM tectum_reason.runs")}
    short = setup(reason_pool, FakeModelServer(AGREE), TECTUM_REASON__RUNS_RETENTION_DAYS="30")[1]
    assert await short.retention(now=0.0) == 1


async def test_runs_retention_works_in_bounded_batches(reason_pool):
    from tectum_reason import store as reason_store

    admin_exec("INSERT INTO tectum_reason.runs (question, state, finished_at) "
               "SELECT 'q' || n, 'done', now() - interval '200 days' FROM generate_series(1, 25) n")
    assert await reason_store.cleanup_runs(reason_pool, retention_days=90, batch=10) == 10
    assert await reason_store.cleanup_runs(reason_pool, retention_days=90, batch=10) == 10
    assert await reason_store.cleanup_runs(reason_pool, retention_days=90, batch=10) == 5
    assert await reason_store.cleanup_runs(reason_pool, retention_days=90, batch=10) == 0


# ── a shared model host: explicit lineup, size cap, room, keep_alive ─────────────────────


def setup_lineup(pool, server, contributors, synthesis, count=None, parallel=False, **limits):
    env = lineup_env(contributors, synthesis, **limits)
    if count is not None:
        env["TECTUM_REASON__CONTRIBUTOR_COUNT"] = str(count)
    if parallel:   # these tests are about admitting a whole batch at once
        env["TECTUM_REASON__CONTRIBUTORS_ONE_AT_A_TIME"] = "false"
    cfg = make_config(**env)
    peers = FakePeers()
    client = ModelClient(transport=server.transport)
    service = ReasonService(pool, cfg, peers, HealthState(), ReasonMetrics(CollectorRegistry()))
    worker = Worker(pool, cfg, ModelDirectory(None, cfg, client), client, peers, worker_id="w1")

    async def no_sleep(_seconds):
        return None

    worker._gate_sleep = no_sleep
    return service, worker, server


async def test_with_no_contributors_listed_the_smallest_that_fit_one_card_answer(reason_pool):
    server = FakeModelServer({"m1": FACTS, "m2": FACTS, "m3": FACTS, "m4": FACTS, "big": FACTS},
                             sizes={"m1": 4, "m2": 2, "m3": 3, "m4": 6, "big": 30})
    # count 3 (the default; the test lineup otherwise uses 5); big (36 GB planned) is over one card
    service, worker, _ = setup_lineup(reason_pool, server, [], "", gpu_card_gb=24, max_model_gb=40,
                                      count=3)
    run_id = (await service.ask(AskRequest(question=Q)))["run_id"]
    assert await worker.run_once() == "done"
    run = await service.status(run_id)
    assert [a["model"] for a in run["answers"]] == ["m2", "m3", "m1"]     # smallest first
    assert run["synthesis_model"] == "m1"                                  # the largest of them
    assert any("models.contributors is empty" in n for n in run["notes"])
    assert ("contributor", "big") not in server.calls and ("contributor", "m4") not in server.calls


async def test_with_nothing_that_fits_one_card_the_run_fails_and_health_says_why(reason_pool):
    server = FakeModelServer({"big": FACTS}, sizes={"big": 30})
    service, worker, _ = setup_lineup(reason_pool, server, [], "", gpu_card_gb=12, max_model_gb=40)
    run_id = (await service.ask(AskRequest(question=Q)))["run_id"]
    assert await worker.run_once() == "failed"
    assert "one GPU card" in (await service.status(run_id))["error"]
    assert server.calls == [] and server.ps_calls == 0
    health = worker.health()
    assert "lineup" in health["degraded"] and "one GPU card" in health["lineup_problems"][0]


async def test_a_listed_lineup_without_synthesis_uses_the_largest_contributor(reason_pool):
    server = FakeModelServer(AGREE, sizes={"m1": 3, "m2": 7, "m3": 5})
    service, worker, _ = setup_lineup(reason_pool, server, ["m1", "m2", "m3"], "")
    run_id = (await service.ask(AskRequest(question=Q)))["run_id"]
    assert await worker.run_once() == "done"
    assert (await service.status(run_id))["synthesis_model"] == "m2"


async def test_a_listed_model_over_the_size_cap_is_refused_at_plan_time(reason_pool):
    server = FakeModelServer({**AGREE, "big": FACTS}, sizes={"big": 40})
    service, worker, _ = setup_lineup(reason_pool, server, ["m1", "m2", "big"], "m1")
    run_id = (await service.ask(AskRequest(question=Q)))["run_id"]
    assert await worker.run_once() == "done"
    run = await service.status(run_id)
    assert [a["model"] for a in run["answers"]] == ["m1", "m2"]
    assert any("big is 40 GB, over models.max_model_gb (16)" in n for n in run["notes"])
    assert ("contributor", "big") not in server.calls

    # the same model with allow_large on its entry takes part
    server = FakeModelServer({**AGREE, "big": FACTS}, sizes={"big": 40})
    service, worker, _ = setup_lineup(
        reason_pool, server, ["m1", {"model": "big", "allow_large": True}], "m1", budget=64)
    await service.ask(AskRequest(question=Q + " again"))
    assert await worker.run_once() == "done"
    assert ("contributor", "big") in server.calls

    # every listed contributor over the cap: failed at once, saying which and why
    server = FakeModelServer({"big": FACTS, "bigger": FACTS}, sizes={"big": 40, "bigger": 70})
    service, worker, _ = setup_lineup(reason_pool, server, ["big", "bigger"], "big")
    run_id = (await service.ask(AskRequest(question=Q + " once more")))["run_id"]
    assert await worker.run_once() == "failed"
    error = (await service.status(run_id))["error"]
    assert "no contributor model may be used" in error and "bigger is 70 GB" in error
    assert server.calls == []
    # a caller cannot get past the cap by naming the model in the request
    service, worker, _ = setup_lineup(reason_pool, server, ["m1"], "m1")
    run_id = (await service.ask(AskRequest(question=Q + " by request", models=["big"])))["run_id"]
    assert await worker.run_once() == "failed" and server.calls == []


async def test_a_configured_synthesis_over_the_cap_writes_the_synthesis_when_it_fits_one_card(reason_pool):
    # 19.87 GB is over max_model_gb 16; it needs about 23.8 GB, which fits one 32 GB card.
    server = FakeModelServer({**AGREE, "writer": FACTS}, sizes={"writer": 19.87})
    service, worker, _ = setup_lineup(reason_pool, server, ["m1", "m2", "m3"], "writer",
                                      gpu_card_gb=32, max_model_gb=16)
    run_id = (await service.ask(AskRequest(question=Q)))["run_id"]
    assert await worker.run_once() == "done"
    run = await service.status(run_id)
    assert run["synthesis_method"] == "model" and run["synthesis_model"] == "writer"
    assert run["warnings"] == []
    assert ("contributor", "writer") not in server.calls     # it only writes the synthesis


async def test_a_synthesis_that_does_not_fit_one_card_falls_back_with_a_warning(reason_pool, caplog):
    server = FakeModelServer({**AGREE, "huge": FACTS}, sizes={"huge": 42})
    service, worker, _ = setup_lineup(reason_pool, server, ["m1", "m2", "m3"], "huge",
                                      gpu_card_gb=32, max_model_gb=16)
    run_id = (await service.ask(AskRequest(question=Q)))["run_id"]
    with caplog.at_level("WARNING"):
        assert await worker.run_once() == "done"
    run = await service.status(run_id)
    assert run["synthesis_method"] == "template"
    assert len(run["warnings"]) == 1 and run["warnings"][0] in run["notes"]
    assert run["warnings"][0].startswith("WARNING: synthesis model refused: huge is 42 GB")
    assert "more than one 32 GB card" in run["warnings"][0]
    assert any("synthesis model refused" in r.getMessage() for r in caplog.records)
    assert not any(kind == "synthesis" and name == "huge" for kind, name in server.calls)


async def test_a_busy_host_defers_the_run_without_spending_an_attempt_and_never_forces_a_load(reason_pool):
    server = FakeModelServer(AGREE)                     # three models of 5 GB: 18 GB planned
    server.resident = {"image-pipeline:70b": 20.0}     # another workload holds 20 of the 32 GB
    service, worker, _ = setup_lineup(reason_pool, server, ["m1", "m2", "m3"], "m1", gpu_total_gb=32,
                                      parallel=True)
    run_id = (await service.ask(AskRequest(question=Q)))["run_id"]

    assert await worker.run_once() == "waiting"
    assert server.calls == [] and server.ps_calls == 1  # /api/ps was read; no model was asked
    assert job_rows()[0][:3] == ("queued", "gpu", 0)    # jobs.defer: no attempt spent
    admin_exec("UPDATE core.jobs SET run_after = now() WHERE kind = 'reason.run'")
    assert await worker.run_once() == "waiting"         # still busy: deferred again
    run = await service.status(run_id)
    assert run["state"] == "queued" and job_rows()[0][:3] == ("queued", "gpu", 0)
    assert [n for n in run["notes"] if "no room" in n] == [
        "model host has no room beside what else is resident; the run is waiting for room"]
    deferred = admin_exec("SELECT payload, run_after > now() + interval '30 seconds' FROM core.jobs "
                          "WHERE kind = 'reason.run'")[0]
    assert deferred[1] is True and 2 in deferred[0].values()   # deferrals counted in the payload

    # the other workload leaves: the same run goes through on its first attempt
    server.resident = {}
    admin_exec("UPDATE core.jobs SET run_after = now() WHERE kind = 'reason.run'")
    assert await worker.run_once() == "done"
    assert (await service.status(run_id))["state"] == "done" and job_rows()[0][2] == 1


async def test_a_run_that_waited_too_long_for_room_fails_with_a_clear_note(reason_pool):
    server = FakeModelServer(AGREE)
    server.resident = {"image-pipeline:70b": 30.0}
    service, worker, _ = setup_lineup(reason_pool, server, ["m1", "m2"], "m1", gpu_total_gb=32)
    run_id = (await service.ask(AskRequest(question=Q)))["run_id"]
    assert await worker.run_once() == "waiting"                  # within the 24 h: deferred
    admin_exec("UPDATE core.jobs SET run_after = now() WHERE kind = 'reason.run'")
    admin_exec("UPDATE tectum_reason.runs SET started_at = now() - interval '25 hours' WHERE id = %s",
               (run_id,))
    assert await worker.run_once() == "failed"
    run = await service.status(run_id)
    assert run["state"] == "failed" and "gave up after waiting 24 h for room" in run["error"]
    assert any("30.0 GB resident" in n for n in run["notes"])     # what was in the way
    assert server.calls == [] and job_rows()[0][0] == "failed"
    # 0 = wait for ever
    cfg_env = {"TECTUM_REASON__BUSY_MAX_WAIT_H": "0"}
    forever = make_config(**{**lineup_env(["m1", "m2"], "m1", gpu_total_gb=32), **cfg_env})
    client = ModelClient(transport=server.transport)
    patient = Worker(reason_pool, forever, ModelDirectory(None, forever, client), client, FakePeers(),
                     worker_id="w2")
    again = (await service.ask(AskRequest(question=Q + " again")))["run_id"]
    admin_exec("UPDATE tectum_reason.runs SET created_at = now() - interval '900 hours', "
               "started_at = now() - interval '900 hours' WHERE id = %s", (again,))
    assert await patient.run_once() == "waiting"


async def test_models_already_resident_are_free_to_use_on_a_full_host(reason_pool):
    server = FakeModelServer(AGREE)
    # The host is full, but what fills it is our own lineup plus another workload.
    server.resident = {"m1": 6.0, "m2": 6.0, "m3": 6.0, "fake-embed": 0.3, "other:30b": 13.0}
    service, worker, _ = setup_lineup(reason_pool, server, ["m1", "m2", "m3"], "m1", gpu_total_gb=32,
                                      parallel=True)
    await service.ask(AskRequest(question=Q))
    assert await worker.run_once() == "done"
    # one of them not resident and no room for it: deferred, nothing asked
    server.calls.clear()
    server.resident = {"m1": 6.0, "m2": 6.0, "other:30b": 19.0}
    await service.ask(AskRequest(question=Q + " again"))
    assert await worker.run_once() == "waiting" and server.calls == []


async def test_a_host_whose_resident_models_cannot_be_read_is_not_loaded(reason_pool):
    server = FakeModelServer(AGREE)
    server.ps_up = False
    service, worker, _ = setup_lineup(reason_pool, server, ["m1", "m2"], "m1")
    await service.ask(AskRequest(question=Q))
    assert await worker.run_once() == "waiting"
    assert server.calls == [] and job_rows()[0][:3] == ("queued", "gpu", 0)


async def test_keep_alive_from_config_goes_on_every_model_request(reason_pool):
    server = FakeModelServer(AGREE)
    service, worker, _ = setup_lineup(reason_pool, server, ["m1", "m2"], "m1", keep_alive="90s",
                                      parallel=True)   # sequential would also send unloads (0)
    await service.ask(AskRequest(question=Q))
    assert await worker.run_once() == "done"
    assert server.keep_alives and set(server.keep_alives) == {"90s"}
    assert len(server.keep_alives) == len(server.calls)
    # the default, when the configuration says nothing
    server = FakeModelServer(AGREE)
    service, worker, _ = setup_lineup(reason_pool, server, ["m1", "m2"], "m1")
    await service.ask(AskRequest(question=Q + " again"))
    # sequential (the default): each contributor's own call carries keep_alive 0, so it is
    # dropped as soon as it has answered; every later request carries the configured default
    assert await worker.run_once() == "done" and set(server.keep_alives) == {"2m", 0}
    assert [k for (role, _), k in zip(server.calls, server.keep_alives) if role == "contributor"] == [0, 0]


async def test_one_run_uses_at_most_max_contributors_models(reason_pool):
    server = FakeModelServer({**AGREE, "m4": FACTS})
    service, worker, _ = setup_lineup(reason_pool, server, ["m1", "m2", "m3", "m4"], "m1",
                                      max_contributors=3)
    listed = (await service.ask(AskRequest(question=Q)))["run_id"]
    assert await worker.run_once() == "done"
    run = await service.status(listed)
    assert [a["model"] for a in run["answers"]] == ["m1", "m2", "m3"]      # the first three listed
    assert any("lists 4 models; 3 are used (reason.contributor_count)" in n for n in run["notes"])
    # a request may not name more than the cap either: refused before anything is asked
    server.calls.clear()
    asked = (await service.ask(AskRequest(question=Q + " again",
                                          models=["m1", "m2", "m3", "m4"])))["run_id"]
    assert await worker.run_once() == "failed"
    assert "names 4 models; one run may use at most 3" in (await service.status(asked))["error"]
    assert server.calls == []


async def test_the_quorum_can_be_any_models_chosen_per_request(reason_pool):
    server = FakeModelServer({**AGREE, "x1": FACTS, "x2": FACTS})
    service, worker, _ = setup_lineup(reason_pool, server, ["m1", "m2"], "m1")
    run_id = (await service.ask(AskRequest(question=Q, models=["x2", "x1"], synthesis_model="x1")))["run_id"]
    assert await worker.run_once() == "done"
    run = await service.status(run_id)
    assert sorted(a["model"] for a in run["answers"]) == ["x1", "x2"] and run["synthesis_model"] == "x1"
    assert {m for role, m in server.calls if role == "contributor"} == {"x1", "x2"}   # not the lineup's


async def test_allow_large_in_a_request_is_accepted_only_through_the_gateway(reason_pool):
    server = FakeModelServer({"m1": FACTS, "big": FACTS}, sizes={"big": 20})
    service, worker, _ = setup_lineup(reason_pool, server, ["m1"], "m1", budget=30)
    for caller in (None, "pulse", "fetch"):
        with pytest.raises(NotAllowed, match="only through the gateway"):
            await service.ask(AskRequest(question=Q, models=["big"], allow_large=True), caller=caller)
    assert job_rows() == []
    # without the flag the same model is refused at plan time, whoever asks
    plain = (await service.ask(AskRequest(question=Q, models=["big"]), caller="gateway"))["run_id"]
    assert await worker.run_once() == "failed"
    assert "over models.max_model_gb" in (await service.status(plain))["error"] and server.calls == []
    # through the gateway (which checked the caller's key) it runs
    large = (await service.ask(AskRequest(question=Q + " large", models=["big"], allow_large=True),
                               caller="gateway"))["run_id"]
    assert await worker.run_once() == "done"
    assert [a["model"] for a in (await service.status(large))["answers"]] == ["big"]


async def test_a_large_model_runs_alone_with_the_whole_host_and_waits_for_other_programs(reason_pool):
    server = FakeModelServer({"m1": FACTS, "big": FACTS}, sizes={"big": 40})   # 48 GB planned: over the 24 GB share
    service, worker, _ = setup_lineup(
        reason_pool, server, ["m1", {"model": "big", "allow_large": True}], "m1", gpu_total_gb=44)
    server.resident = {"another-apps:27b": 17.0}
    run_id = (await service.ask(AskRequest(question=Q)))["run_id"]
    assert await worker.run_once() == "waiting"          # not unloaded, not pushed out: waited for
    assert server.calls == [] and job_rows()[0][:3] == ("queued", "gpu", 0)
    server.resident = {}
    admin_exec("UPDATE core.jobs SET run_after = now() WHERE kind = 'reason.run'")
    assert await worker.run_once() == "done"
    run = await service.status(run_id)
    plan = run["plan"]
    assert plan["mode"] == "sequential" and plan["exclusive"] is True
    assert plan["sequence"] == ["load m1 when asked, answer, unload", "load big when asked, answer, unload"]
    asked = [(m, k) for (role, m), k in zip(server.calls, server.keep_alives) if role == "contributor"]
    assert asked == [("m1", 0), ("big", 0)]              # one at a time, each gone before the next

    # a client whose profile does not allow the whole host is told so, at once
    server = FakeModelServer({"m1": FACTS, "big": FACTS}, sizes={"big": 40})
    service, worker, _ = setup_lineup(
        reason_pool, server, ["m1", {"model": "big", "allow_large": True}], "m1", gpu_total_gb=44,
        clients={"reason": {"exclusive_allowed": False}})
    refused = (await service.ask(AskRequest(question=Q + " again")))["run_id"]
    assert await worker.run_once() == "failed" and server.calls == []
    assert "exclusive_allowed" in (await service.status(refused))["error"]


async def test_models_report_and_suggestion_over_http_load_nothing(api):
    api.server.sizes.update({"odd": 30})
    api.server.resident = {"other:30b": 19.0}
    report = (await api.client.get("/models", headers=api.auth)).json()
    assert report["configured"] is True and report["contributors"] == ["m1", "m2", "m3"]
    assert report["synthesis"] == "m1"
    assert [r["model"] for r in report["refused"]] == ["odd"] and "over models.max_model_gb" in report["refused"][0]["reason"]
    assert report["limits"]["max_model_gb"] == 16 and report["limits"]["keep_alive"] == "2m"
    assert report["resident"]["local"]["models"] == {"other:30b": 19.0}
    assert report["resident"]["local"]["resident_gb"] == 19.0
    suggestion = (await api.client.get("/models/suggest", headers=api.auth)).json()
    assert sorted(suggestion["contributors"]) == ["m1", "m2", "m3"]      # odd (30 GB) is over the cap
    assert suggestion["embed"] == "fake-embed" and "suggestion only" in suggestion["note"].lower()
    assert (await api.client.get("/models/suggest")).status_code == 401
    assert api.server.calls == []                                         # read-only: no chat, no embed


async def test_model_picker_lists_every_model_once_and_selects_only_the_defaults(api):
    api.server.sizes.update({"odd": 30})
    picker = (await api.client.get("/models/picker", headers=api.auth)).json()
    names = [m["model"] for m in picker["models"]]
    assert names == ["m1", "m2", "m3", "odd"]             # fake-embed cannot answer: left out
    assert picker["selected"] == ["m1", "m2", "m3"] and picker["synthesis"] == "m1"
    odd = picker["models"][3]
    assert odd["selected"] is False and odd["over_cap"] and odd["configured"] is True
    assert picker["counts"] == [1, 3, 5] and picker["count"] == 5
    assert (await api.client.get("/models/picker")).status_code == 401
    assert api.server.calls == []                         # read-only


async def test_api_health_names_an_unlisted_lineup(reason_pool):
    environ = {**BASE_ENV, **lineup_env([], "")}
    app = create_app(Env(migrations_dir=MIGRATIONS), environ=environ, pool=reason_pool, peers=FakePeers(),
                     background=False, heartbeat=False, model_transport=FakeModelServer(AGREE).transport)
    async with app.router.lifespan_context(app):
        await app.state.tectum.db.migrate_once()
        await app.state.service.check_db()
        await app.state.directory.lineup()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://r") as c:
            health = (await c.get("/health")).json()
            assert health["ok"] is True and "lineup" not in health["degraded"]   # defaults exist
            token = {"Authorization": f"Bearer {make_token()}"}
            report = (await c.get("/models", headers=token)).json()
            assert report["configured"] is True and report["contributors"] == ["m1", "m2", "m3"]
            assert report["defaults"]["contributors_source"] == "auto" and report["defaults"]["why"]
            assert sorted((await c.get("/models/suggest", headers=token)).json()["contributors"]) == ["m1", "m2", "m3"]


# ── leases from the arbiter, and the busy reply ──────────────────────────────────────────


class FakeArbiter:
    """Stands in for tectum_common.arbiter.ArbiterClient. `answers` are what acquire and
    each renew return, in order; the last one repeats."""

    def __init__(self, *answers):
        self.answers = list(answers)
        self.asked, self.renewed, self.released = [], [], []

    def _next(self):
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(answer, Exception):
            raise answer
        return answer

    async def acquire(self, **kw):
        self.asked.append(kw)
        return self._next()

    async def renew(self, lease_id):
        self.renewed.append(lease_id)
        return self._next()

    async def release(self, lease_id):
        self.released.append(lease_id)


COMFY_BUSY = Busy(holder="comfyui", purpose="image generation (ComfyUI): 1 running", eta_s=240,
                  position=1, lease_id="Q1", renew_every_s=5)


def with_arbiter(pool, server, arbiter, **limits):
    service, worker, _ = setup_lineup(pool, server, ["m1", "m2"], "m1", parallel=True, **limits)
    worker.arbiter = arbiter
    return service, worker


async def test_a_granted_lease_runs_the_quorum_and_is_given_back(reason_pool):
    server = FakeModelServer(AGREE)
    arbiter = FakeArbiter(Lease(id="L1", renew_every_s=15, resident={"m1": 6.0}))
    service, worker = with_arbiter(reason_pool, server, arbiter)
    run_id = (await service.ask(AskRequest(question="When did the secret merger close?")))["run_id"]
    assert await worker.run_once() == "done"
    asked = arbiter.asked[0]
    assert asked["holder"] == "reason" and asked["run_id"] == run_id and asked["priority"] == "normal"
    assert asked["models"] == ["m1", "m2", "fake-embed"] and asked["exclusive"] is False
    assert asked["vram_gb"] == 12.0                       # the batch: two 5 GB models, with overhead
    # what is shown to whoever waits behind this run names the models, never the question
    assert asked["purpose"] == "answering a question with m1, m2" and "merger" not in str(asked)
    assert arbiter.released == ["L1"]                     # given back when the run is over
    assert server.ps_calls == 0                           # the arbiter decided; no second opinion
    run = await service.status(run_id)
    assert run["state"] == "done" and run["busy"] is None


async def test_a_busy_host_gives_the_busy_reply_and_the_run_keeps_waiting(reason_pool):
    server = FakeModelServer(AGREE)
    arbiter = FakeArbiter(COMFY_BUSY)
    service, worker = with_arbiter(reason_pool, server, arbiter)
    run_id = (await service.ask(AskRequest(question=Q)))["run_id"]
    assert await worker.run_once() == "waiting"
    # it kept its place for lease_wait_s (60 s, renewing every 5), then let it go and deferred
    assert len(arbiter.renewed) == 12 and arbiter.released == ["Q1"]
    assert server.calls == [] and job_rows()[0][:3] == ("queued", "gpu", 0)    # no attempt spent
    run = await service.status(run_id)
    assert run["state"] == "queued" and run["busy"] == {
        "busy": True, "holder": "comfyui", "purpose": "image generation (ComfyUI): 1 running",
        "eta_s": 240, "position": 1, "run_id": run_id,
        "message": "Model host busy: image generation (ComfyUI): 1 running; back in about 4 min. "
                   "Your request is #1 in line."}
    # deferred for no longer than the arbiter's estimate, and no longer than busy_retry_s
    soon = admin_exec("SELECT run_after <= now() + interval '61 seconds', run_after > now() + interval '30 seconds' "
                      "FROM core.jobs WHERE kind = 'reason.run'")[0]
    assert soon == (True, True)

    # the host comes free: the same run, first attempt, and the busy note is gone
    arbiter.answers = [Lease(id="L2", renew_every_s=15)]
    admin_exec("UPDATE core.jobs SET run_after = now() WHERE kind = 'reason.run'")
    assert await worker.run_once() == "done"
    run = await service.status(run_id)
    assert run["state"] == "done" and run["busy"] is None and job_rows()[0][2] == 1


async def test_a_place_in_line_that_comes_up_while_waiting_is_used_at_once(reason_pool):
    server = FakeModelServer(AGREE)
    arbiter = FakeArbiter(COMFY_BUSY, COMFY_BUSY, Lease(id="Q1", renew_every_s=15))
    service, worker = with_arbiter(reason_pool, server, arbiter)
    run_id = (await service.ask(AskRequest(question=Q)))["run_id"]
    assert await worker.run_once() == "done"              # waited two looks, then it was its turn
    assert arbiter.renewed[:2] == ["Q1", "Q1"] and arbiter.released == ["Q1"]
    assert (await service.status(run_id))["busy"] is None


async def test_whole_host_runs_ask_for_an_exclusive_lease_and_a_refusal_fails_the_run(reason_pool):
    server = FakeModelServer({"m1": FACTS, "big": FACTS}, sizes={"big": 40})
    arbiter = FakeArbiter(Lease(id="L1"))
    service, worker, _ = setup_lineup(
        reason_pool, server, ["m1", {"model": "big", "allow_large": True}], "m1", gpu_total_gb=44)
    worker.arbiter = arbiter
    await service.ask(AskRequest(question=Q))
    assert await worker.run_once() == "done"
    assert arbiter.asked[0]["exclusive"] is True and arbiter.asked[0]["vram_gb"] == 48.0

    refusing = FakeArbiter(Refused("client reason may not take the whole host"))
    worker.arbiter = refusing
    run_id = (await service.ask(AskRequest(question=Q + " again")))["run_id"]
    server.calls.clear()
    assert await worker.run_once() == "failed" and server.calls == []
    assert "the arbiter refused the model host" in (await service.status(run_id))["error"]


async def test_without_an_arbiter_the_worker_falls_back_to_reading_api_ps(reason_pool):
    server = FakeModelServer(AGREE)
    arbiter = FakeArbiter(None)                            # none registered with core
    service, worker = with_arbiter(reason_pool, server, arbiter, gpu_total_gb=32)
    server.resident = {"image-pipeline:70b": 30.0}
    run_id = (await service.ask(AskRequest(question=Q)))["run_id"]
    assert await worker.run_once() == "waiting" and server.ps_calls == 1 and arbiter.released == []
    busy = (await service.status(run_id))["busy"]
    assert busy["busy"] is True and busy["holder"] == "model host" and busy["run_id"] == run_id
    assert busy["message"] == "Model host busy: other work has the model host's memory."


async def test_ask_and_the_mcp_tool_return_the_busy_reply_not_an_error(api):
    api.worker.arbiter = FakeArbiter(COMFY_BUSY)

    async def no_sleep(_seconds):
        return None

    api.worker._gate_sleep = no_sleep
    queued = await api.client.post("/ask", headers=api.auth, json={"question": Q, "use_memory": False})
    run_id = queued.json()["run_id"]
    assert await api.worker.run_once() == "waiting"
    # HTTP: 202, and the body says who has the host and where this request stands
    waited = await api.client.post("/ask?wait_seconds=0.1", headers=api.auth, json={"question": Q + " again"})
    await api.worker.run_once()
    again = (await api.client.get(f"/runs/{run_id}", headers=api.auth)).json()
    assert again["state"] == "queued" and again["busy"]["holder"] == "comfyui"
    assert waited.status_code == 202
    # MCP: a normal result (isError false) carrying the busy fields and the one-line message
    reply = (await api.client.post("/mcp", headers=api.auth, json={
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": "reason_status", "arguments": {"run_id": run_id}}})).json()["result"]
    assert reply["isError"] is False and reply["structuredContent"]["busy"]["position"] == 1
    admin_exec("UPDATE core.jobs SET run_after = now() + interval '1 hour' WHERE kind = 'reason.run'")
    asked = (await api.client.post("/mcp", headers=api.auth, json={
        "jsonrpc": "2.0", "id": 2, "method": "tools/call",
        "params": {"name": "reason_ask", "arguments": {"question": Q, "use_memory": False,
                                                       "wait_seconds": 0.2}}})).json()["result"]
    assert asked["isError"] is False
    third = asked["structuredContent"]["run_id"]
    admin_exec("UPDATE core.jobs SET run_after = now() WHERE payload->>'run_id' = %s", (str(third),))
    assert await api.worker.run_once() == "waiting"
    polled = (await api.client.post("/mcp", headers=api.auth, json={
        "jsonrpc": "2.0", "id": 3, "method": "tools/call",
        "params": {"name": "reason_ask", "arguments": {"question": Q, "wait_seconds": 0.1}}})).json()["result"]
    assert polled["isError"] is False
    direct = api.app.state.service.with_busy({}, await api.app.state.service.status(third))
    assert direct == {"busy": True, "holder": "comfyui", "purpose": "image generation (ComfyUI): 1 running",
                      "eta_s": 240, "position": 1, "run_id": third,
                      "message": "Model host busy: image generation (ComfyUI): 1 running; back in about "
                                 "4 min. Your request is #1 in line."}


async def test_only_models_on_the_arbiters_own_endpoint_are_leased(reason_pool):
    """A pool of two servers: the arbiter manages main only. m1 is routed to spare (higher
    priority) and is checked against spare's own /api/ps; m2 is on main and is leased."""
    spare, main = FakeModelServer({"m1": FACTS}), FakeModelServer({"m2": FACTS})

    def route(request):
        return (spare if request.url.host == "spare.test" else main)(request)

    endpoints = [{"name": "main", "kind": "ollama", "url": "http://main.test:11434", "arbiter": True},
                 {"name": "spare", "kind": "ollama", "url": "http://spare.test:11434", "priority": 10}]
    env = lineup_env(["m1", "m2"], "m2", endpoints=endpoints)
    env["TECTUM_REASON__CONTRIBUTORS_ONE_AT_A_TIME"] = "false"
    cfg = make_config(**env)
    client = ModelClient(transport=httpx.MockTransport(route))
    service = ReasonService(reason_pool, cfg, FakePeers(), HealthState(), ReasonMetrics(CollectorRegistry()))
    worker = Worker(reason_pool, cfg, ModelDirectory(None, cfg, client), client, FakePeers(), worker_id="w1")
    worker.arbiter = arbiter = FakeArbiter(Lease(id="L1", renew_every_s=15, resident={}))
    await service.ask(AskRequest(question=Q))
    assert await worker.run_once() == "done"
    asked = arbiter.asked[0]
    assert asked["models"] == ["m2"] and asked["vram_gb"] == 6.0      # m1 and the embedder run on spare
    assert asked["purpose"] == "answering a question with m2"
    assert spare.ps_calls >= 1 and main.ps_calls == 0                 # spare checked itself; main leased
    assert ("contributor", "m1") in spare.calls and ("contributor", "m2") in main.calls
    assert arbiter.released == ["L1"]


async def test_a_run_wholly_on_another_endpoint_never_asks_the_arbiter(reason_pool):
    spare = FakeModelServer(AGREE)
    endpoints = [{"name": "main", "kind": "ollama", "url": "http://main.test:11434", "arbiter": True},
                 {"name": "spare", "kind": "ollama", "url": "http://spare.test:11434"}]

    def route(request):
        if request.url.host == "main.test":
            raise httpx.ConnectError("main is off")     # the arbiter's host is down: no matter
        return spare(request)

    env = lineup_env(["m1", "m2"], "m1", endpoints=endpoints)
    cfg = make_config(**env)
    client = ModelClient(transport=httpx.MockTransport(route))
    service = ReasonService(reason_pool, cfg, FakePeers(), HealthState(), ReasonMetrics(CollectorRegistry()))
    worker = Worker(reason_pool, cfg, ModelDirectory(None, cfg, client), client, FakePeers(), worker_id="w1")
    worker.arbiter = arbiter = FakeArbiter(Lease(id="L1"))
    await service.ask(AskRequest(question=Q))
    assert await worker.run_once() == "done"
    assert arbiter.asked == [] and spare.ps_calls >= 1


# ── lease scope: a run whose contributors all live on an endpoint without an arbiter ──

SMALL = {"llama:8b": FACTS, "granite:8b": FACTS, "qwen:9b": FACTS}
SMALL_GB = {"llama:8b": 4.9, "granite:8b": 5.3, "qwen:9b": 6.5}


def split_pool(reason_pool, arbiter):
    """The arbiter's host (main) has everything, a 20 GB synthesis model too; the spare
    server (priority 10, one 8 GB card, no arbiter) has the three small models. Size cap
    16 GB; no contributors configured, so the smallest that fit one card are used."""
    main = FakeModelServer({**SMALL, "big:31b": FACTS}, sizes={**SMALL_GB, "big:31b": 19.87})
    spare = FakeModelServer(SMALL, sizes=SMALL_GB)

    def route(request):
        return (spare if request.url.host == "spare.test" else main)(request)

    endpoints = [{"name": "main", "kind": "ollama", "url": "http://main.test:11434", "arbiter": True},
                 {"name": "spare", "kind": "ollama", "url": "http://spare.test:11434", "priority": 10,
                  "gpu_total_gb": 8, "gpu_card_gb": 8}]
    env = lineup_env([], "big:31b", endpoints=endpoints, max_model_gb=16, gpu_card_gb=32)
    env["TECTUM_REASON__CONTRIBUTOR_COUNT"] = "3"
    cfg = make_config(**env)
    client = ModelClient(transport=httpx.MockTransport(route))
    service = ReasonService(reason_pool, cfg, FakePeers(), HealthState(), ReasonMetrics(CollectorRegistry()))
    worker = Worker(reason_pool, cfg, ModelDirectory(None, cfg, client), client, FakePeers(), worker_id="w1")
    worker.arbiter = arbiter

    async def no_sleep(_seconds):
        return None

    worker._gate_sleep = no_sleep
    return service, worker, main, spare


async def test_the_arbiter_is_asked_only_for_what_goes_on_its_host_with_its_real_size(reason_pool):
    arbiter = FakeArbiter(Lease(id="L1", renew_every_s=15, resident={}))
    service, worker, main, spare = split_pool(reason_pool, arbiter)
    run_id = (await service.ask(AskRequest(question=Q)))["run_id"]
    assert await worker.run_once() == "done"
    (asked,) = arbiter.asked
    # the contributors and the embedder run on spare, which has no arbiter: never leased.
    # The synthesis model goes on main: it is leased, with the room it needs (19.87 x 1.2).
    assert asked["models"] == ["big:31b"] and asked["vram_gb"] == pytest.approx(19.87 * 1.2)
    assert {m for role, m in spare.calls if role == "contributor"} == set(SMALL)
    assert not [c for c in main.calls if c[0] == "contributor"] and ("synthesis", "big:31b") in main.calls
    assert (await service.status(run_id))["warnings"] == []


@pytest.mark.parametrize("names_them", [True, False])     # False: an arbiter that does not say
async def test_a_refused_synthesis_model_leaves_the_synthesis_to_the_template_not_a_failure(
        reason_pool, names_them):
    """Run 12: contributors on the spare server, the configured 20 GB synthesis model on
    the arbiter's host, refused by the arbiter's size cap. The run failed in 8 s with
    "the arbiter refused the model host"; it now goes on without that model."""
    message = ("client reason: big:31b is 19.87 GB, over models.max_model_gb (16); "
               "set allow_large: true on its client profile to use it")
    arbiter = FakeArbiter(Refused(message, ["big:31b"] if names_them else []), Lease(id="L2"))
    service, worker, main, spare = split_pool(reason_pool, arbiter)
    run_id = (await service.ask(AskRequest(question=Q)))["run_id"]
    assert await worker.run_once() == "done"
    run = await service.status(run_id)
    assert run["state"] == "done" and run["error"] is None and run["synthesis_method"] == "template"
    assert len(arbiter.asked) == 1 and arbiter.released == []    # nothing left for the arbiter's host
    assert {a["model"] for a in run["answers"] if a["ok"]} == set(SMALL)
    assert not [c for c in main.calls if c[1] == "big:31b"]
    (warning,) = run["warnings"]
    assert "synthesis model refused" in warning and "the arbiter refused it" in warning


async def test_a_refusal_naming_every_contributor_still_fails_the_run(reason_pool):
    server = FakeModelServer(AGREE)
    arbiter = FakeArbiter(Refused("client reason: m1 and m2 are over the cap", ["m1", "m2"]))
    service, worker = with_arbiter(reason_pool, server, arbiter)
    run_id = (await service.ask(AskRequest(question=Q)))["run_id"]
    assert await worker.run_once() == "failed"
    assert "the arbiter refused the model host" in (await service.status(run_id))["error"]


GPU2 = {"name": "gpu2", "kind": "ollama", "url": "http://gpu2.test:11434", "priority": 10,
        "gpu_total_gb": 8, "gpu_card_gb": 8}


@pytest.mark.parametrize("embed_on", ["local", "gpu2"])
async def test_embeddings_run_on_models_embed_endpoint_and_its_host_is_the_one_checked(
        reason_pool, embed_on):
    # Both servers have every model; gpu2 is preferred, so the contributors run there.
    server = FakeModelServer(AGREE)
    hosts: list[tuple[str, str]] = []

    def recording(request):
        hosts.append((request.url.host, request.url.path))
        return server(request)

    env = lineup_env(["m1", "m2"], synthesis="m1")
    models = json.loads(env["TECTUM_REASON__MODELS"])
    models["endpoints"].append(GPU2)
    models["embed"] = {"endpoint": embed_on, "model": "fake-embed"}
    env["TECTUM_REASON__MODELS"] = json.dumps(models)
    cfg = make_config(**env)
    peers = FakePeers()
    client = ModelClient(transport=httpx.MockTransport(recording))
    service = ReasonService(reason_pool, cfg, peers, HealthState(), ReasonMetrics(CollectorRegistry()))
    worker = Worker(reason_pool, cfg, ModelDirectory(None, cfg, client), client, peers, worker_id="w1")
    run_id = (await service.ask(AskRequest(question=Q)))["run_id"]
    assert await worker.run_once() == "done"
    host = {"local": "models.test", "gpu2": "gpu2.test"}[embed_on]
    assert {h for h, path in hosts if path == "/api/embed"} == {host}
    assert {h for h, path in hosts if path == "/api/chat"} == {"gpu2.test"}
    # the host gate read the embedding host's own /api/ps before embedding there
    assert (host, "/api/ps") in hosts
    run = await service.status(run_id)
    assert {a["endpoint"] for a in run["answers"]} == {"gpu2"}
    await client.aclose()


async def test_a_contributor_that_fails_still_records_its_time_and_endpoint(reason_pool):
    server = FakeModelServer({**AGREE, "m3": httpx.ReadTimeout("slow")})
    service, worker, _ = setup(reason_pool, server)
    run_id = (await service.ask(AskRequest(question=Q)))["run_id"]
    assert await worker.run_once() == "done"
    failed = next(a for a in (await service.status(run_id))["answers"] if a["model"] == "m3")
    assert not failed["ok"] and failed["endpoint"] == "local"
    assert failed["duration_ms"] is not None and failed["seconds"] is not None
