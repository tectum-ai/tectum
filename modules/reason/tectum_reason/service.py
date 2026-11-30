"""The API side of reason: accept a question, answer from memory or queue a run,
and read back runs, divergence reports and drift history. No model is called here."""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Callable, Literal

from prometheus_client import CollectorRegistry, Counter, Gauge
from pydantic import BaseModel, Field

from . import analysis, store
from .config import ConfigView
from tectum_common.db import DB_ERRORS, ping

log = logging.getLogger("tectum.reason.service")


class AskRequest(BaseModel):
    question: str = Field(min_length=1, max_length=2000)
    use_memory: bool | None = Field(default=None, description="Answer from memory when a fresh entry matches.")
    grounding: Literal["auto", "always", "never"] | None = Field(
        default=None, description="Fetch sources first. auto = for news questions.")
    fetch_mode: Literal["quick", "standard", "deep"] | None = None
    models: list[str] | None = Field(default=None, max_length=8,
                                     description="Contributor models for this run only.")
    allow_large: bool = Field(
        default=False,
        description="Let this run use models above the size cap. Accepted only through the "
                    "gateway, which checks that the caller's key may ask for it.")
    synthesis_model: str | None = Field(default=None, max_length=200)
    topic: str = Field(default="", max_length=120, description="Label to group drift history by.")
    store: bool | None = Field(default=None, description="Store the synthesis in memory.")


class NotFound(Exception):
    pass


class HealthState:
    """``ok`` is false only when the module cannot do its job at all."""

    def __init__(self) -> None:
        self.fatal: set[str] = set()
        self.degraded: set[str] = set()

    def set(self, name: str, healthy: bool, *, fatal: bool = False) -> None:
        self.degraded.discard(name)
        self.fatal.discard(name)
        if not healthy:
            self.degraded.add(name)
            if fatal:
                self.fatal.add(name)

    def body(self) -> dict[str, Any]:
        return {"ok": not self.fatal, "degraded": sorted(self.degraded)}


class ReasonMetrics:
    def __init__(self, registry: CollectorRegistry) -> None:
        self.runs = Gauge("tectum_reason_runs", "Runs by state", ["state"], registry=registry)
        self.asks = Counter("tectum_reason_asks", "Questions asked, by how they were handled",
                            ["outcome"], registry=registry)


# The longest one call may wait for a run. Kept well under any sensible proxy or gateway
# call timeout, so a run that is still working is never reported to the caller as a
# timeout. A run usually takes minutes: callers get the run id at once and poll.
MAX_WAIT_S = 25.0

LARGE_VIA = "gateway"   # the one caller that has checked who may ask for large models


class NotAllowed(Exception):
    """The caller may not ask for this."""


class ReasonService:
    def __init__(self, pool, config: ConfigView, peers, health: HealthState,
                 metrics: ReasonMetrics, migrated: Callable[[], bool] = lambda: True) -> None:
        self.pool = pool
        self.config = config
        self.peers = peers
        self.health = health
        self.metrics = metrics
        self._migrated = migrated
        self.health.set("db", False, fatal=True)  # until proven reachable

    async def check_db(self) -> bool:
        healthy = await ping(self.pool) and self._migrated()
        self.health.set("db", healthy, fatal=True)
        self.health.set("config", self.config.error is None)
        if healthy:
            try:
                counts = await store.counts(self.pool)
                for state in ("queued", "running", "done", "failed"):
                    self.metrics.runs.labels(state).set(counts.get(state, 0))
            except DB_ERRORS:
                pass
        return healthy

    async def ask(self, req: AskRequest, caller: str | None = None) -> dict[str, Any]:
        """Memory first; otherwise a queued run. Returns a run id to poll either way.
        `caller` is the module that sent the request (the token's subject)."""
        if req.allow_large and caller != LARGE_VIA:
            raise NotAllowed("allow_large is accepted only through the gateway, from the master "
                             "key or a scoped key that has allow_large")
        cfg = self.config()
        question = req.question.strip()
        packet = await self.peers.classify(question) or {}
        intent = packet.get("intent") if packet.get("intent") in (
            "news", "reference", "logs", "network", "direct") else "reference"
        topic = req.topic.strip().lower() or analysis.topic_of(question)
        options = {
            "use_memory": cfg.use_memory if req.use_memory is None else req.use_memory,
            "grounding": req.grounding or cfg.grounding,
            "fetch_mode": req.fetch_mode or cfg.fetch_mode,
            "models": req.models or [],
            "synthesis_model": req.synthesis_model or "",
            "allow_large": bool(req.allow_large),
            "store": cfg.store_to_memory if req.store is None else req.store,
            # A question with one fixed answer does not need several models to argue it out.
            "needs_quorum": bool(packet.get("needs_quorum", True)),
            "classified": bool(packet),
        }
        if options["use_memory"]:
            hit = await self.peers.recall(question)
            if hit is not None:
                run_id = await store.create_memory_run(
                    self.pool, question=question, topic=topic, intent=intent, options=options,
                    hit=hit)
                self.metrics.asks.labels("memory").inc()
                log.info("answered from memory", extra={"run_id": run_id, "entry_id": hit.get("id")})
                return {"run_id": run_id, "state": "done", "source": "memory"}
        created = await store.create_queued_run(
            self.pool, question=question, topic=topic, intent=intent, options=options,
            max_attempts=cfg.job_max_attempts)
        self.metrics.asks.labels("queued").inc()
        log.info("run queued", extra={"run_id": created["run_id"], "intent": intent})
        return {"run_id": created["run_id"], "state": "queued", "source": "quorum"}

    async def status(self, run_id: int) -> dict[str, Any]:
        run = await store.get_run(self.pool, run_id)
        if run is None:
            raise NotFound(run_id)
        return run

    @staticmethod
    def next_step(run_id: int, state: str) -> str:
        """What a caller does with a run that is not finished: it is fine, it takes time."""
        return (f"Run {run_id} is {state}; that is normal and it will finish on its own. "
                f"Call reason_status (HTTP: GET /runs/{run_id}) with run_id {run_id} every 10 to 15 seconds until state "
                f"is done or failed. Do not ask the question again.")

    @staticmethod
    def with_busy(out: dict[str, Any], run: dict[str, Any]) -> dict[str, Any]:
        """Add the busy reply to an answer about a run that is waiting for the model host:
        who has it, why, about how long, and the one-line message (contract section 10)."""
        busy = run.get("busy")
        if isinstance(busy, dict) and run.get("state") in ("queued", "running"):
            out.update({k: busy.get(k) for k in ("busy", "holder", "purpose", "eta_s", "position", "message")})
            out["run_id"] = run["id"]
        return out

    async def wait(self, run_id: int, seconds: float) -> dict[str, Any]:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + max(0.0, seconds)
        while True:
            run = await self.status(run_id)
            if run["state"] in ("done", "failed") or loop.time() >= deadline:
                return run
            await asyncio.sleep(min(1.0, max(0.05, deadline - loop.time())))

    async def runs(self, *, state: str | None, limit: int, offset: int) -> dict[str, Any]:
        return await store.list_runs(self.pool, state=state, limit=limit, offset=offset)

    async def divergence(self, run_id: int) -> dict[str, Any]:
        report = await store.divergence(self.pool, run_id)
        if report is None:
            raise NotFound(run_id)
        return report

    async def model_drift(self, *, model: str | None, topic: str | None, intent: str | None,
                          limit: int) -> dict[str, Any]:
        return await store.model_drift(self.pool, model=model, topic=topic, intent=intent,
                                       limit=limit)
