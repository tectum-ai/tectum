"""What the module does, independent of how it is called (REST or MCP)."""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Callable, Literal
from urllib.parse import urlsplit

from prometheus_client import CollectorRegistry, Counter, Gauge
from pydantic import BaseModel, Field, field_validator

from . import jobs
from .config import ConfigView, FetchConfig
from tectum_common.db import DB_ERRORS, ping
from .intent import DEPTH_HOPS, DEPTH_PAGES, IntentOptimizer, QueryPacket

log = logging.getLogger("tectum.fetch.service")

SOURCE_NAMES = ("rss", "web", "wiki")


def _check_urls(urls: list[str] | None) -> list[str] | None:
    if urls is None:
        return None
    for url in urls:
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.netloc or len(url) > 2000:
            raise ValueError("each URL must be an absolute http(s) URL of at most 2000 characters")
    return urls


class FetchRequest(BaseModel):
    query: str = Field(min_length=1, max_length=2000)
    mode: Literal["quick", "standard", "deep", "custom"] = "standard"
    time_limit_seconds: int = Field(default=0, ge=0, le=900, description="0 = the mode's default")
    seed_urls: list[str] | None = Field(default=None, max_length=20)
    feed_urls: list[str] | None = Field(default=None, max_length=20)
    sources: list[Literal["rss", "web", "wiki"]] | None = Field(
        default=None, description="Override the sources chosen from the intent."
    )
    priority: int = Field(default=0, ge=-10, le=10)

    _urls = field_validator("seed_urls", "feed_urls")(_check_urls)


class NotFound(Exception):
    pass


class HealthState:
    """What /health reports. ``ok`` is false only when the module cannot do its job at all."""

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


class FetchMetrics:
    """Fetch-specific series, added to the registry tectum_common serves at /metrics."""

    def __init__(self, registry: CollectorRegistry) -> None:
        self.jobs = Gauge(
            "tectum_fetch_jobs", "Fetch jobs in core.jobs by kind and state",
            ["kind", "state"], registry=registry,
        )
        self.classified = Counter(
            "tectum_fetch_classified", "Queries classified, by classifier and intent",
            ["classifier", "intent"], registry=registry,
        )


def plan_sources(req: FetchRequest, packet: QueryPacket, cfg: FetchConfig) -> list[dict[str, Any]]:
    """One job payload per source to fetch."""
    wanted = list(req.sources) if req.sources is not None else list(packet.target_sources)
    if req.seed_urls and "web" not in wanted and req.sources is None:
        wanted.append("web")
    if req.feed_urls and "rss" not in wanted and req.sources is None:
        wanted.append("rss")
    enabled = cfg.sources.model_dump()
    common = {
        "query": packet.original_query,
        "expanded_queries": packet.expanded_queries,
        "keywords": packet.keywords,
        "time_limit_seconds": packet.time_limit_seconds,
    }
    children: list[dict[str, Any]] = []
    for source in dict.fromkeys(wanted):
        if not enabled.get(source, False):
            continue
        if source == "rss":
            feeds = req.feed_urls or cfg.rss_feeds
            for feed in list(dict.fromkeys(feeds))[: cfg.rss_max_feeds]:
                children.append({**common, "source": "rss", "feed_url": feed})
        elif source == "wiki":
            if cfg.wiki_api_url.strip():
                children.append({**common, "source": "wiki"})
        elif source == "web":
            if req.seed_urls or cfg.search_url.strip() or cfg.bundled_search_url.strip():
                children.append(
                    {
                        **common,
                        "source": "web",
                        "seed_urls": req.seed_urls or [],
                        "max_pages": DEPTH_PAGES[packet.depth],
                        "max_hops": DEPTH_HOPS[packet.depth],
                    }
                )
    return children


class FetchService:
    def __init__(
        self,
        pool,
        config: ConfigView,
        optimizer: IntentOptimizer,
        health: HealthState,
        metrics: FetchMetrics,
        migrated: Callable[[], bool] = lambda: True,
    ) -> None:
        self.pool = pool
        self.config = config
        self.optimizer = optimizer
        self.health = health
        self.metrics = metrics
        self._migrated = migrated  # tectum_common applies the migrations; this asks if it has
        self.health.set("db", False, fatal=True)  # until proven reachable

    # ── health ───────────────────────────────────────────────────────────────

    async def check_db(self) -> bool:
        """The module can work when the database answers and its tables exist."""
        healthy = await ping(self.pool) and self._migrated()
        self.health.set("db", healthy, fatal=True)
        self.health.set("config", self.config.error is None)
        if healthy:
            try:
                counts = await jobs.queue_counts(self.pool)
                self.metrics.jobs.clear()
                for (kind, state), count in counts.items():
                    self.metrics.jobs.labels(kind, state).set(count)
            except DB_ERRORS:
                pass
        return healthy

    def note_model_state(self) -> None:
        self.health.set("intent_model", self.optimizer.model_state not in ("unreachable", "refused"))

    # ── operations ───────────────────────────────────────────────────────────

    async def classify(self, req: FetchRequest) -> QueryPacket:
        packet = await self.optimizer.classify(req.query, req.mode, req.time_limit_seconds)
        self.note_model_state()
        self.metrics.classified.labels(packet.classifier, packet.intent).inc()
        return packet

    async def submit(self, req: FetchRequest) -> dict[str, Any]:
        cfg = self.config()
        packet = await self.classify(req)
        children = plan_sources(req, packet, cfg)
        request_id = await jobs.create_request(
            self.pool,
            packet.model_dump(),
            children,
            max_attempts=cfg.job_max_attempts,
            priority=req.priority,
        )
        log.info(
            "fetch request queued",
            extra={"request_id": request_id, "intent": packet.intent,
                   "classifier": packet.classifier, "sources": len(children)},
        )
        return {
            "request_id": request_id,
            "state": "running" if children else "done",
            "sources_queued": len(children),
            "packet": packet.model_dump(),
        }

    async def status(self, request_id: int) -> dict[str, Any]:
        status = await jobs.request_status(self.pool, request_id)
        if status is None:
            raise NotFound(request_id)
        return status

    async def context(self, request_id: int) -> dict[str, Any]:
        status = await self.status(request_id)
        body: dict[str, Any] = {"request_id": request_id, "state": status["state"], "context": None}
        if status["state"] in ("done", "failed"):
            ctx = await jobs.request_context(self.pool, request_id)
            if ctx:
                body.update(ctx)
        return body

    async def documents(self, request_id: int) -> dict[str, Any]:
        await self.status(request_id)
        return {
            "request_id": request_id,
            "documents": await jobs.request_documents(self.pool, request_id),
        }

    async def wait(self, request_id: int, seconds: float) -> dict[str, Any]:
        """Poll until the request leaves ``running`` or the time is up."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + max(0.0, seconds)
        while True:
            status = await self.status(request_id)
            if status["state"] != "running" or loop.time() >= deadline:
                return status
            await asyncio.sleep(min(1.0, max(0.05, deadline - loop.time())))
