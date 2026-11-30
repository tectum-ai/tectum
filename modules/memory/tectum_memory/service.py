"""What the memory module does, independent of how it is called (REST or MCP)."""

from __future__ import annotations

import logging
import time
from typing import Any, Callable, Literal

from prometheus_client import CollectorRegistry, Counter, Gauge
from pydantic import BaseModel, Field

from . import store
from .config import ConfigView
from tectum_common.db import DB_ERRORS, ping
from .embed import Embedder, to_literal

log = logging.getLogger("tectum.memory.service")

Intent = Literal["news", "reference", "logs", "network", "direct"]


class StoreRequest(BaseModel):
    query: str = Field(min_length=1, max_length=2000, description="The question this answers.")
    content: str = Field(min_length=1, description="The answer to remember.")
    intent: Intent = "reference"
    ttl_days: float | None = Field(
        default=None, ge=0, le=3650, description="Override the TTL for this intent. 0 = do not store."
    )
    topic: str = Field(default="", max_length=300)
    source_type: str = Field(default="synthesis", max_length=40)
    confidence: float = Field(default=1.0, ge=0, le=1)
    fetch_request_id: int | None = Field(default=None, ge=1)
    fetch_document_ids: list[int] = Field(default_factory=list, max_length=200)
    meta: dict[str, Any] = Field(default_factory=dict)


class RecallRequest(BaseModel):
    query: str = Field(min_length=1, max_length=2000)
    threshold: float | None = Field(default=None, ge=0, le=1)
    limit: int = Field(default=1, ge=1, le=50)
    intent: Intent | None = None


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


class MemoryMetrics:
    def __init__(self, registry: CollectorRegistry) -> None:
        self.entries = Gauge(
            "tectum_memory_entries", "Entries by embedding state", ["state"], registry=registry
        )
        self.embed_jobs = Gauge(
            "tectum_memory_embed_jobs_queued", "Embed jobs waiting for a model", registry=registry
        )
        self.recalls = Counter(
            "tectum_memory_recalls", "Recall calls by mode and outcome",
            ["mode", "outcome"], registry=registry,
        )
        self.stores = Counter(
            "tectum_memory_stores", "Store calls by embedding outcome", ["embedded"],
            registry=registry,
        )


class MemoryService:
    def __init__(
        self,
        pool,
        config: ConfigView,
        embedder: Embedder,
        health: HealthState,
        metrics: MemoryMetrics,
        *,
        worker_id: str = "memory",
        migrated: Callable[[], bool] = lambda: True,
    ) -> None:
        self.pool = pool
        self.config = config
        self.embedder = embedder
        self.health = health
        self.metrics = metrics
        self.worker_id = worker_id
        self._migrated = migrated  # tectum_common applies the migrations; this asks if it has
        self._next_cleanup = 0.0
        self.health.set("db", False, fatal=True)  # until proven reachable

    # ── health and upkeep ────────────────────────────────────────────────────

    def health_body(self) -> dict[str, Any]:
        # No model configured is a choice, not a fault; a configured one that is down is.
        self.health.set("embed", self.embedder.state not in ("unreachable", "refused"))
        self.health.set("config", self.config.error is None)
        body = self.health.body()
        body["embed"] = self.embedder.state
        if self.embedder.routed_to:
            body["embed_endpoint"] = self.embedder.routed_to   # the server of the pool in use
        if self.embedder.state == "refused":
            body["embed_refused"] = self.embedder.refused
        if self.embedder.state == "busy" and self.embedder.busy is not None:
            body["embed_busy"] = self.embedder.busy.message
        return body

    async def check_db(self) -> bool:
        healthy = await ping(self.pool) and self._migrated()
        self.health.set("db", healthy, fatal=True)
        return healthy

    async def upkeep(self) -> dict[str, int]:
        """One maintenance round: embed what is waiting, re-queue entries from another
        model, delete what has expired, refresh gauges. Called on a timer."""
        out = {"embedded": 0, "requeued": 0, "expired": 0}
        if not await self.check_db():
            return out
        cfg = self.config()
        try:
            await store.reap_stale_jobs(self.pool)
            model = self.embedder.label   # model + document prefix: what vectors must match
            if model and self.embedder.available():
                out["requeued"] = await store.requeue_other_models(
                    self.pool, model, cfg.embed_job_max_attempts
                )
            out["embedded"] = await self.process_embed_jobs()
            now = time.monotonic()
            if now >= self._next_cleanup:
                out["expired"] = await store.cleanup_expired(self.pool)
                self._next_cleanup = now + (5.0 if out["expired"] >= 1000 else cfg.cleanup_interval_s)
            counts = await store.counts(self.pool)
            for state in ("ready", "pending"):
                self.metrics.entries.labels(state).set(counts.get(state, 0))
            self.metrics.embed_jobs.set(counts.get("embed_jobs_queued", 0))
        except DB_ERRORS as exc:
            self.health.set("db", False, fatal=True)
            log.warning("database error during upkeep", extra={"reason": type(exc).__name__})
        if any(out.values()):
            log.info("memory upkeep", extra=out)
        return out

    async def process_embed_jobs(self, max_jobs: int = 50) -> int:
        """Work through queued embed jobs while a model answers. Jobs stay queued otherwise."""
        done = 0
        while done < max_jobs and self.embedder.available():
            job = await store.claim_embed_job(self.pool, self.worker_id)
            if job is None:
                break
            try:
                entry_id = int(job.payload["entry_id"])
            except (KeyError, TypeError, ValueError):
                await store.fail_job(self.pool, job.id, self.worker_id, "payload has no entry_id")
                continue
            query = await store.entry_query(self.pool, entry_id)
            if query is None:
                await store.finish_job(self.pool, job.id, self.worker_id,
                                       {"skipped": "entry no longer exists"})
                continue
            embedded = await self.embedder.embed(query, role="stored")
            if embedded is None:
                await store.defer_job(self.pool, job.id, self.worker_id, 30.0,
                                      "embedding model unreachable")
                break
            vector, model = embedded
            try:
                await store.set_embedding(self.pool, entry_id, to_literal(vector), model)
            except DB_ERRORS:
                raise
            except Exception as exc:
                await store.retry_job(self.pool, job.id, self.worker_id, type(exc).__name__)
                continue
            await store.finish_job(self.pool, job.id, self.worker_id,
                                   {"entry_id": entry_id, "model": model, "dims": len(vector)})
            done += 1
        return done

    # ── operations ───────────────────────────────────────────────────────────

    async def store(self, req: StoreRequest) -> dict[str, Any]:
        cfg = self.config()
        ttl = req.ttl_days if req.ttl_days is not None else cfg.ttl_for(req.intent)
        if ttl <= 0:
            return {"stored": False,
                    "reason": f"entries with intent {req.intent!r} are not kept (ttl 0)"}
        embedded = await self.embedder.embed(req.query, role="stored")  # index by the question
        vector, model = (to_literal(embedded[0]), embedded[1]) if embedded else (None, None)
        result = await store.upsert_entry(
            self.pool,
            query=req.query.strip(),
            content=req.content[: cfg.max_content_chars],
            topic=req.topic.strip() or req.query.strip()[:80],
            intent=req.intent,
            source_type=req.source_type,
            confidence=req.confidence,
            ttl_days=ttl,
            vector=vector,
            model=model,
            fetch_request_id=req.fetch_request_id,
            fetch_document_ids=req.fetch_document_ids,
            meta=req.meta,
            job_max_attempts=cfg.embed_job_max_attempts,
        )
        self.metrics.stores.labels("yes" if vector else "no").inc()
        log.info("memory stored", extra={"entry_id": result["id"], "intent": req.intent,
                                         "ttl_days": ttl, "embed_state": result["embed_state"]})
        return {"stored": True, "ttl_days": ttl,
                "truncated": len(req.content) > cfg.max_content_chars, **result}

    async def recall(self, req: RecallRequest) -> dict[str, Any]:
        """Best matching fresh entries. Semantic when a model answers; otherwise full text."""
        cfg = self.config()
        threshold = req.threshold if req.threshold is not None else cfg.hit_threshold
        limit = min(req.limit, cfg.recall_limit_max)
        embedded = await self.embedder.embed(req.query, role="query")
        if embedded is not None:
            vector, model = embedded
            mode = "semantic"
            results = await store.recall_semantic(
                self.pool, vector=to_literal(vector), dims=len(vector), model=model,
                threshold=threshold, limit=limit, intent=req.intent,
            )
            if len(results) < limit:
                # Entries still waiting for their vector can only be found by their words.
                seen = {r["id"] for r in results}
                results += [
                    r for r in await store.recall_fulltext(
                        self.pool, query=req.query, min_coverage=cfg.fulltext_min_coverage,
                        limit=limit - len(results), intent=req.intent, pending_only=True,
                    ) if r["id"] not in seen
                ]
        else:
            mode = "fulltext"
            results = await store.recall_fulltext(
                self.pool, query=req.query, min_coverage=cfg.fulltext_min_coverage,
                limit=limit, intent=req.intent,
            )
        await store.bump_hits(self.pool, [r["id"] for r in results])
        for r in results:
            r["hit_count"] += 1
        self.metrics.recalls.labels(mode, "hit" if results else "miss").inc()
        out = {
            "hit": bool(results),
            "mode": mode,
            # True when the answer came without embeddings: matches are by shared words only.
            "degraded": mode == "fulltext",
            "threshold": threshold,
            "results": results,
        }
        if mode == "fulltext" and self.embedder.state == "busy" and self.embedder.busy is not None:
            # Nothing waited: this answer is by shared words because the model host is in
            # use. Say who has it, so the caller knows why and when to ask again.
            out["busy"] = self.embedder.busy.body()
        return out

    async def get(self, entry_id: int) -> dict[str, Any]:
        entry = await store.get_entry(self.pool, entry_id)
        if entry is None:
            raise NotFound(entry_id)
        return entry

    async def forget(self, ids: list[int]) -> dict[str, Any]:
        return {"deleted": await store.delete_entries(self.pool, ids), "requested": len(ids)}

    async def forget_where(
        self, *, intent: str | None, older_than_days: float | None, expired: bool
    ) -> dict[str, Any]:
        return {"deleted": await store.delete_where(
            self.pool, intent=intent, older_than_days=older_than_days, expired=expired)}

    async def browse(self, **kwargs: Any) -> dict[str, Any]:
        return await store.browse(self.pool, **kwargs)
