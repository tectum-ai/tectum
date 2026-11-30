"""reason-worker: claims inference jobs (kind ``reason.run``, capability ``gpu``) and
runs the ask pipeline for each:

    ground with fetch (optional) -> same prompt to every contributor -> divergence
    analysis -> synthesis from the claim table -> store in memory with provenance

A worker only claims work while it can reach a model endpoint. While the model
host is off, runs simply wait on the queue; nothing is lost and nothing is spent.

The model host is shared. A run uses the models the request names, else the defaults
(the configured contributors, or the smallest that fit on one GPU card), none above
the size cap, and never loads one that would not fit beside what the
host already has in memory: such a run is deferred and tried again later.
"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
import os
import random
from pathlib import Path
from typing import Any, Callable

from tectum_common import jobs
from tectum_common.arbiter import ArbiterClient, Busy, Lease, Refused, busy_body
from tectum_common.modelpool import managed_by_arbiter
from tectum_common.coreclient import backoff_delay

from tectum_common.db import DB_ERRORS

from . import planner, policy, store
from .config import ReasonConfig
from .directory import ModelDirectory
from .llm import ModelClient, ModelInfo
from .quorum import Quorum, RunResult
from .room import BUSY_NOTE, HostGate, NoRoom

log = logging.getLogger("tectum.reason.worker")

ALIVE_FILE = Path(os.environ.get("TECTUM_REASON_WORKER_ALIVE_FILE", "/tmp/reason-worker.alive"))
_MAINTENANCE_S = 30.0
# grounding: auto fetches nothing for these intents (config.py says why).
UNGROUNDED_INTENTS = frozenset({"direct", "logs", "network"})
_RETENTION_S = 3600.0
_RETENTION_BATCH = 500
_WAIT_FOR_MODELS_S = 30.0


class Worker:
    def __init__(self, pool, config: Callable[[], ReasonConfig], directory: ModelDirectory,
                 client: ModelClient, peers, *, worker_id: str,
                 migrated: Callable[[], bool] = lambda: True,
                 alive_file: Path | None = None, arbiter: ArbiterClient | None = None) -> None:
        self.pool = pool
        self.config = config
        self.directory = directory
        self.client = client
        self.peers = peers
        self.worker_id = worker_id
        self._migrated = migrated
        self.alive_file = alive_file
        self.stop = asyncio.Event()
        self.db_ok = False
        self._next_retention = 0.0
        self._gate_sleep = asyncio.sleep   # how the VRAM gate waits; tests replace it
        # Asks the arbiter module for the model host, when one is registered. Without one
        # (or without this client) the worker reads /api/ps itself (room.HostGate).
        self.arbiter = arbiter

    def health(self) -> dict[str, Any]:
        degraded = [] if self.db_ok else ["db"]
        if not self.directory.access:
            degraded.append("models")
        if self.directory.lineup_problems:
            degraded.append("lineup")
        return {"ok": self.db_ok, "degraded": degraded, "role": "worker",
                "worker_id": self.worker_id, "model_access": self.directory.access,
                "lineup_problems": list(self.directory.lineup_problems)}

    # ── one run ──────────────────────────────────────────────────────────────

    async def run_once(self) -> str:
        """Try to take and finish one run. Returns what happened:
        idle | no-models | done | waiting | retry | failed."""
        if not self._migrated():
            return "idle"
        models, _ = await self.directory.available()
        if not self.directory.access:
            return "no-models"   # leave the queue alone until a model endpoint answers
        claimed = await store.claim_run(self.pool, self.worker_id)
        if claimed is None:
            return "idle"
        job, run = claimed
        lease = asyncio.create_task(self._lease(job))
        try:
            return await self._process(job, run, models)
        except asyncio.CancelledError:
            await asyncio.shield(self._hand_back(job, run, "worker shut down mid-run"))
            raise
        except DB_ERRORS as exc:
            # Nothing can be recorded now; the lease lapses and the run is reclaimed.
            log.warning("database error during run", extra={"run_id": run["id"],
                                                             "reason": type(exc).__name__})
            return "retry"
        except Exception as exc:  # a bug must not take the worker down
            log.exception("run crashed", extra={"run_id": run["id"]})
            return await store.retry_or_fail(self.pool, job.id, run["id"], self.worker_id,
                                             f"internal error: {type(exc).__name__}", [])
        finally:
            lease.cancel()

    async def _lease(self, job: jobs.Job) -> None:
        while True:
            await asyncio.sleep(self.config().lease_s / 4)
            try:
                if not await store.renew(self.pool, job.id, self.worker_id):
                    return
            except DB_ERRORS:
                pass

    async def _hand_back(self, job: jobs.Job, run: dict[str, Any], reason: str) -> None:
        try:
            await store.requeue_waiting(self.pool, job.id, run["id"], self.worker_id, 0.0, reason)
        except DB_ERRORS:
            pass

    async def _process(self, job: jobs.Job, run: dict[str, Any], models) -> str:
        cfg = self.config()
        opts = run["options"] or {}
        lineup = await self.directory.lineup()
        notes: list[str] = []

        # The request's own models, else the defaults: the configured contributors, or
        # (none configured) the smallest that fit on one GPU card. A model is never used
        # just because the endpoint has it. One run uses at most models.max_contributors.
        direct = not opts.get("needs_quorum", True) and not opts.get("models")
        wanted = list(opts.get("models") or [])
        if len(wanted) > lineup.max_contributors:
            return await store.fail_run(
                self.pool, job.id, run["id"], self.worker_id,
                f"the request names {len(wanted)} models; one run may use at most "
                f"{lineup.max_contributors} (models.max_contributors)", notes)
        defaults = await self.directory.defaults()
        if not wanted:
            if defaults.contributors_source == "auto":
                notes.append("models.contributors is empty: the smallest models that fit on "
                             "one GPU card were used: " + ", ".join(defaults.contributors))
            elif len(lineup.contributors) > defaults.count:
                notes.append(f"models.contributors lists {len(lineup.contributors)} models; "
                             f"{defaults.count} are used (reason.contributor_count)")
            for name in defaults.missing:
                notes.append(f"configured model {name} is not on any endpoint")
        request_large = opts.get("allow_large") is True   # the gateway checked who may ask this

        def large_ok(name: str) -> bool:
            return request_large or lineup.may_be_large(name)

        choice = planner.choose(
            models,
            contributors=wanted or defaults.contributors,
            synthesis=opts.get("synthesis_model") or defaults.synthesis,
            max_model_gb=lineup.max_model_gb, allow_large=large_ok,
            card_gb=lineup.gpu_card_gb, card_for=lineup.gpu_card_for,
            overhead=cfg.vram_overhead, unknown_gb=cfg.unknown_model_gb)
        if choice.synthesis_warning:
            log.warning("synthesis model refused; the template will write the synthesis",
                        extra={"run_id": run["id"], "warning": choice.synthesis_warning})
        if choice.error:
            return await store.fail_run(self.pool, job.id, run["id"], self.worker_id,
                                        choice.error, notes)
        notes += choice.notes
        contributors = choice.contributors[:1] if direct else choice.contributors
        if direct:
            notes.append("question has one fixed answer: asked a single model, no quorum")
        if not contributors:
            if choice.refused:   # the size cap is configuration: a retry cannot change it
                return await store.fail_run(
                    self.pool, job.id, run["id"], self.worker_id,
                    "no contributor model may be used: "
                    + "; ".join(why for _, why in choice.refused), notes)
            return await store.retry_or_fail(
                self.pool, job.id, run["id"], self.worker_id,
                "no usable contributor model on the configured endpoints", notes)

        # Grounding: fetched context, the same for every contributor.
        context, request_id, document_ids = "", None, []
        want = opts.get("grounding", cfg.grounding)
        # auto: not for a question with a single fixed answer, and not for questions about
        # this site's own logs or network, which public sources cannot answer.
        if want == "always" or (want == "auto" and run["intent"] not in UNGROUNDED_INTENTS):
            grounded = await self.peers.ground(run["question"],
                                               opts.get("fetch_mode", cfg.fetch_mode),
                                               cfg.fetch_wait_s)
            if grounded is None:
                notes.append("grounding skipped: the fetch module could not be reached")
            else:
                request_id, document_ids = grounded["request_id"], grounded["document_ids"]
                context = grounded["context"]
                if grounded.get("timed_out"):
                    notes.append("grounding skipped: fetch did not finish in time")
                elif not context:
                    notes.append("fetch returned no context")

        claims_model = self._named(cfg.claims_model, "claims model", models, lineup, notes)
        # Embeddings are asked of models.embed.endpoint (gpu2, say), not the pool's choice:
        # the copy on that endpoint is the one the host gate and the arbiter look at.
        embed_on = (lineup.embed_endpoint or {}).get("name") or ""
        embed_model = self._named(lineup.embed_model, "embedding model",
                                  [m for m in models if m.endpoint == embed_on] or models,
                                  lineup, notes, embedding=True)
        if lineup.embed_model and embed_model is None and lineup.embed_endpoint \
                and lineup.embed_endpoint["kind"] == "ollama":
            # Refused or not installed: similarity falls back to shared wording.
            lineup = dataclasses.replace(lineup, embed_model="")
        quorum = Quorum(self.client, cfg, lineup)
        the_plan = quorum.plan(contributors, large_ok)
        if the_plan.exclusive and not lineup.exclusive_allowed:
            return await store.fail_run(
                self.pool, job.id, run["id"], self.worker_id,
                "a model of this run is larger than Tectum's share of the model host and needs "
                "the whole host, which this client may not take "
                "(models.clients.reason.exclusive_allowed)", notes)
        synthesis = choice.synthesis
        # The arbiter manages the endpoint on its own host only (models.endpoints[].arbiter,
        # which core sets from arbiter.endpoint). Models routed to another endpoint of the
        # pool are checked against that server's /api/ps instead, never leased.
        managed = lineup.arbiter_endpoints

        def leased(m) -> bool:
            return m.local and m.kind == "ollama" and managed_by_arbiter(m.endpoint, managed)

        try:
            # Ask for the host with only the models this run puts on it. When the arbiter
            # refuses some of them (over this client's size cap), the run goes on without
            # them, as it would had reason refused them itself: a refused contributor is
            # left out while others remain, a refused synthesis or claims model leaves the
            # synthesis to the template, a refused embedding model leaves similarity to
            # shared wording. The rest is asked for again; nothing refused fails the run
            # unless nothing would be left to answer.
            while True:
                own_models = [m for m in (*contributors, synthesis, claims_model, embed_model)
                              if m is not None]
                arbiter_own = list(dict.fromkeys(m.name for m in own_models if leased(m)))
                analysis = [m for m in {x.name: x for x in (embed_model, claims_model or synthesis,
                                                            synthesis) if x is not None}.values()
                            if leased(m)]
                analysis_gb = sum(planner.vram_need(m, overhead=cfg.vram_overhead,
                                                    unknown_gb=cfg.unknown_model_gb) for m in analysis)
                try:
                    lease = await self._take_host(run, the_plan, arbiter_own, cfg, leased,
                                                  analysis_gb=analysis_gb) \
                        if arbiter_own or not own_models else None
                    break
                except Refused as exc:
                    refused = set(exc.models) or {n for n in arbiter_own if f"{n} is " in str(exc)}
                    kept = [m for m in contributors if m.name not in refused]
                    dropped = refused & {m.name for m in own_models}
                    if not dropped or not kept or not refused <= {m.name for m in own_models}:
                        raise
                    log.warning("the arbiter refused models of this run; it goes on without them",
                                extra={"run_id": run["id"], "refused": sorted(dropped),
                                       "reason": str(exc)})
                    why = f"the arbiter refused it ({exc})"
                    for m in contributors:
                        if m.name in dropped:
                            notes.append(f"{m.name} not run: {why}")
                    if synthesis is not None and synthesis.name in dropped:
                        notes.append(planner.synthesis_fallback(f"{synthesis.name}: {why}"))
                        synthesis = None
                    if claims_model is not None and claims_model.name in dropped:
                        notes.append(f"claims model refused: {why}")
                        claims_model = None
                    if embed_model is not None and embed_model.name in dropped:
                        notes.append(f"embedding model refused: {why}")
                        embed_model = None
                        lineup = dataclasses.replace(lineup, embed_model="")
                        quorum = Quorum(self.client, cfg, lineup)
                    if len(kept) != len(contributors):
                        contributors = kept
                        the_plan = quorum.plan(contributors, large_ok)

            own = list(dict.fromkeys(m.name for m in (*contributors, synthesis, claims_model,
                                                      embed_model) if m is not None))
            gate = HostGate(self.client, lineup, probe_timeout_s=cfg.probe_timeout_s,
                            sleep=self._gate_sleep, own=own)

            async def admit(batch, needs, later: bool):
                if lease is None:
                    return await gate.admit(batch, needs, wait=later, exclusive=the_plan.exclusive)
                elsewhere = [m for m in batch if not leased(m)]
                resident = dict(lease.resident)    # the arbiter said go ahead, and what was resident
                if elsewhere:                      # the rest of the pool is not the arbiter's
                    resident.update(await gate.admit(elsewhere, needs, wait=later,
                                                     exclusive=the_plan.exclusive))
                return resident

            keeper = asyncio.create_task(self._keep(lease)) if lease is not None else None
            try:
                result: RunResult = await quorum.run(
                    run["question"], context, contributors, synthesis, claims_model, notes,
                    admit=admit, embed_model=embed_model, large_ok=large_ok)
            finally:
                if keeper is not None:
                    keeper.cancel()
                if lease is not None:      # give the host back, whatever happened
                    await asyncio.shield(self.arbiter.release(lease.id))
        except Refused as exc:
            log.warning("run refused by the arbiter", extra={"run_id": run["id"], "reason": str(exc)})
            return await store.fail_run(self.pool, job.id, run["id"], self.worker_id,
                                        f"the arbiter refused the model host: {exc}", notes)
        except NoRoom as busy:
            if busy.unreachable:
                self.directory.invalidate()
                await store.requeue_waiting(
                    self.pool, job.id, run["id"], self.worker_id, _WAIT_FOR_MODELS_S,
                    "model endpoint stopped answering; run is waiting for it")
                return "waiting"
            max_wait_s = cfg.busy_max_wait_h * 3600.0
            if max_wait_s > 0 and await store.waited_s(self.pool, run["id"]) > max_wait_s:
                log.warning("run gave up waiting for room", extra={"run_id": run["id"]})
                return await store.fail_run(
                    self.pool, job.id, run["id"], self.worker_id,
                    f"gave up after waiting {cfg.busy_max_wait_h:g} h for room on the model host "
                    "(reason.busy_max_wait_h); other work held it the whole time. Ask again.",
                    [f"last seen: {busy.detail}"])
            log.info("run deferred: no room on the model host",
                     extra={"run_id": run["id"], "reason": busy.detail})
            reply = busy.busy or busy_body(
                holder="model host", purpose="other work has the model host's memory",
                eta_s=None, position=None, run_id=run["id"])
            delay = cfg.busy_retry_s if busy.eta_s is None else min(max(busy.eta_s, 10.0), cfg.busy_retry_s)
            await store.requeue_waiting(self.pool, job.id, run["id"], self.worker_id,
                                        delay, BUSY_NOTE, busy=reply)
            return "waiting"

        if result.endpoint_unreachable:
            self.directory.invalidate()
            await store.requeue_waiting(
                self.pool, job.id, run["id"], self.worker_id, _WAIT_FOR_MODELS_S,
                "model endpoint stopped answering; run is waiting for it")
            return "waiting"
        if len(result.answered) < cfg.min_answers:
            errors = "; ".join(f"{a.model}: {a.error}" for a in result.answers if not a.ok)[:400]
            return await store.retry_or_fail(
                self.pool, job.id, run["id"], self.worker_id,
                f"too few answers ({len(result.answered)} of {len(result.answers)}): {errors}",
                result.notes)

        used = min(len(context), cfg.context_chars)
        decision = policy.decide(
            grounded=used > 0, contributors=len(result.answered), agreement=result.agreement,
            synthesis=result.synthesis, synthesis_method=result.synthesis_method,
            claims=len(result.claims), min_contributors=cfg.store_min_contributors,
            min_agreement=cfg.store_min_agreement)
        wants_store = bool(opts.get("store", cfg.store_to_memory))
        if wants_store and not decision.store:
            result.notes.append(f"not kept in memory: {decision.reason}")
        if not await store.save_result(
                self.pool, job.id, run["id"], self.worker_id, run, result,
                fetch_request_id=request_id, fetch_document_ids=document_ids, context_chars=used):
            log.warning("run result discarded: the job is no longer ours", extra={"run_id": run["id"]})
            return "retry"
        log.info("run finished", extra={
            "run_id": run["id"], "answers": len(result.answered), "claims": len(result.claims),
            "agreement": result.agreement, "synthesis": result.synthesis_method})

        if wants_store and decision.store:
            labels = [c["label"] for c in result.claims]
            entry_id = await self.peers.remember({
                "query": run["question"], "content": result.synthesis, "intent": run["intent"],
                "topic": run["topic"], "source_type": "synthesis",
                "confidence": max(0.0, min(1.0, result.agreement if result.agreement is not None else 0.5)),
                "fetch_request_id": request_id, "fetch_document_ids": document_ids,
                "meta": {"reason_run_id": run["id"], "models": [a.model for a in result.answered],
                         "contested_claims": labels.count("contested"),
                         "synthesis_method": result.synthesis_method,
                         # why this answer was judged worth keeping
                         "grounded": decision.grounded, "agreement": decision.agreement,
                         "contributors": decision.contributors},
            })
            if entry_id is not None:
                await store.set_memory_entry(self.pool, run["id"], entry_id)
        return "done"

    async def _take_host(self, run: dict[str, Any], the_plan, own: list[str], cfg,
                         leased=lambda m: True, analysis_gb: float = 0.0) -> Lease | None:
        """Ask the arbiter for the model host. A Lease: go ahead. None: no arbiter is
        registered, so the worker checks /api/ps itself. Raises NoRoom when the host is
        busy and stays busy for `lease_wait_s`, with the arbiter's own words on who has it."""
        if self.arbiter is None:
            return None
        # The most this run holds on the arbiter's host at once: its largest batch there, or
        # the analysis stage (embedding, claims, synthesis), whichever needs more.
        peak = max((sum(the_plan.needs[m.name] for m in batch if leased(m))
                    for batch in the_plan.batches), default=0.0)
        peak = max(peak, analysis_gb)
        names = [m.name for b in the_plan.batches for m in b if leased(m)] or own
        got = await self.arbiter.acquire(
            # What a person waiting behind this run reads. Not the question: that is private.
            purpose=f"answering a question with {', '.join(names)}",
            models=own, vram_gb=peak, priority=cfg.lease_priority, exclusive=the_plan.exclusive,
            max_s=min(3600.0, cfg.model_timeout_s * (len(the_plan.batches) + 3)),
            holder="reason", run_id=run["id"])
        waited = 0.0
        while isinstance(got, Busy):
            reply = got.body(run["id"])
            await store.set_busy(self.pool, run["id"], reply)
            if got.lease_id is None or waited >= cfg.lease_wait_s:
                if got.lease_id is not None:
                    await self.arbiter.release(got.lease_id)   # do not hold a place we will not use
                raise NoRoom(got.message, busy=reply, eta_s=got.eta_s)
            step = max(1.0, min(got.renew_every_s, 5.0))
            await self._gate_sleep(step)
            waited += step
            got = await self.arbiter.renew(got.lease_id)       # keeps the place; says if it is our turn
        if isinstance(got, Lease):
            await store.set_busy(self.pool, run["id"], None)
        return got

    async def _keep(self, lease: Lease) -> None:
        """Renew the lease while the run uses the host."""
        while True:
            await asyncio.sleep(max(1.0, lease.renew_every_s))
            try:
                await self.arbiter.renew(lease.id)
            except Exception:  # noqa: BLE001 - a missed renewal must not end the run
                pass

    @staticmethod
    def _named(name: str, role: str, models: list[ModelInfo], lineup, notes: list[str], *,
               embedding: bool = False) -> ModelInfo | None:
        """A model named in the configuration for a supporting role, if it is installed and
        within the size cap. None otherwise, with a note saying why."""
        if not name:
            return None
        model = planner._find(name, [m for m in models if m.is_embedding == embedding] or models)
        if model is None:
            return None
        why = planner.too_large(model, lineup.max_model_gb,
                                lineup.may_be_large(name) or lineup.may_be_large(model.name))
        if why is not None:
            notes.append(f"{role} refused: {why}")
            return None
        return model

    async def retention(self, now: float) -> int:
        """Delete runs past `runs_retention_days`: a bounded batch, hourly once caught up."""
        if now < self._next_retention:
            return 0
        removed = await store.cleanup_runs(
            self.pool, retention_days=self.config().runs_retention_days, batch=_RETENTION_BATCH)
        # A full batch means there is more to delete: come back at the next maintenance pass.
        self._next_retention = now + (0.0 if removed >= _RETENTION_BATCH else _RETENTION_S)
        if removed:
            log.info("old runs deleted", extra={"runs": removed})
        drift = await store.cleanup_drift(
            self.pool, retention_days=self.config().model_drift_retention_days)
        if drift:
            log.info("old drift rows deleted", extra={"rows": drift})
        return removed

    # ── loop ─────────────────────────────────────────────────────────────────

    async def _sleep(self, seconds: float) -> None:
        try:
            await asyncio.wait_for(self.stop.wait(), timeout=seconds)
        except TimeoutError:
            pass

    async def run_forever(self) -> None:
        log.info("reason worker started", extra={"worker_id": self.worker_id})
        try:   # read the endpoints once now: log the default contributors at startup
            await self.directory.defaults(force=True)
        except Exception:  # noqa: BLE001 - endpoints away is normal; runs wait for them
            log.debug("defaults not known at startup")
        loop = asyncio.get_running_loop()
        next_maintenance = 0.0
        failures = 0
        current: asyncio.Task[str] | None = None
        while not self.stop.is_set():
            if self.alive_file is not None:
                try:
                    self.alive_file.touch()
                except OSError:
                    pass
            try:
                if self._migrated() and loop.time() >= next_maintenance:
                    next_maintenance = loop.time() + _MAINTENANCE_S
                    reaped = await store.reap(self.pool, self.config().lease_s)
                    if reaped:
                        log.warning("reclaimed stale runs", extra={"count": reaped})
                    await self.retention(loop.time())
                current = asyncio.create_task(self.run_once())
                stopper = asyncio.create_task(self.stop.wait())
                await asyncio.wait({current, stopper}, return_when=asyncio.FIRST_COMPLETED)
                stopper.cancel()
                if not current.done():   # SIGTERM mid-run: hand the run back and leave
                    current.cancel()
                    await asyncio.gather(current, return_exceptions=True)
                    break
                outcome = current.result()
                self.db_ok = self._migrated()
                failures = 0
            except DB_ERRORS as exc:
                failures += 1
                self.db_ok = False
                if failures == 1:
                    log.warning("database unreachable; waiting", extra={"reason": type(exc).__name__})
                await self._sleep(backoff_delay(failures, base=1.0, cap=30.0))
                continue
            if outcome in ("idle", "no-models", "waiting"):
                await self._sleep(self.config().poll_s * random.uniform(0.7, 1.0))
        log.info("reason worker stopped", extra={"worker_id": self.worker_id})
