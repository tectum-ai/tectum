"""What the sense module does behind its HTTP and MCP surface."""

from __future__ import annotations

import logging
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Literal

from prometheus_client import CollectorRegistry
from prometheus_client.core import CounterMetricFamily, GaugeMetricFamily
from pydantic import BaseModel, Field
from tectum_common.db import DB_ERRORS, ping

from . import store
from .config import ConfigView
from .intake import Intake
from .parser import Event, addresses, clean, subsystem_of

log = logging.getLogger("tectum.sense.service")

Severity = Literal["critical", "high", "medium", "low", "info"]


class EventIn(BaseModel):
    """A structured event posted over HTTP by another module or a collector."""

    message: str = Field(min_length=1, max_length=65535)
    time: datetime | None = Field(default=None, description="When it happened. Default: now.")
    host: str = Field(default="", max_length=255)
    app: str = Field(default="", max_length=64)
    subsystem: str = Field(default="", max_length=40, pattern=r"^[a-z0-9_.-]*$")
    severity: Severity = "info"
    key: str = Field(default="", max_length=64)
    src_addr: str | None = Field(default=None, max_length=64)
    dst_addr: str | None = Field(default=None, max_length=64)
    raw: str = Field(default="", max_length=65535)


class EventBatch(BaseModel):
    events: list[EventIn] = Field(min_length=1, max_length=500)


class NotFound(Exception):
    pass


class HealthState:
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


class IntakeCollector:
    """Exposes the intake's counters on /metrics without copying them anywhere."""

    def __init__(self, intake: Intake) -> None:
        self._intake = intake

    def collect(self):
        stats = self._intake.stats
        yield CounterMetricFamily("tectum_sense_received", "Datagrams received", value=stats.received)
        yield CounterMetricFamily("tectum_sense_stored", "Events stored", value=stats.stored)
        yield CounterMetricFamily("tectum_sense_parse_errors", "Datagrams that could not be parsed",
                                  value=stats.parse_errors)
        dropped = CounterMetricFamily("tectum_sense_dropped", "Datagrams shed, by reason",
                                      labels=["reason"])
        for reason in ("queue_full", "source_not_allowed", "empty"):
            dropped.add_metric([reason], stats.dropped.get(reason, 0))
        yield dropped
        kinds = CounterMetricFamily("tectum_sense_events", "Events stored, by subsystem and severity",
                                    labels=["subsystem", "severity"])
        for (subsystem, severity), count in list(stats.by_kind.items())[:200]:
            kinds.add_metric([subsystem, severity], count)
        yield kinds
        yield GaugeMetricFamily("tectum_sense_queue_depth", "Datagrams waiting to be stored",
                                value=self._intake.queue.qsize())
        yield GaugeMetricFamily("tectum_sense_queue_max", "Queue capacity",
                                value=self._intake.queue.maxsize)
        kernel = self._intake.kernel_dropped()
        if kernel is not None:
            yield CounterMetricFamily(
                "tectum_sense_kernel_dropped",
                "Datagrams the kernel dropped before the process could read them", value=kernel)


def _since(minutes: float | None, since: datetime | None) -> datetime | None:
    if since is not None:
        return since if since.tzinfo else since.replace(tzinfo=timezone.utc)
    if minutes is not None:
        return datetime.now(timezone.utc) - timedelta(minutes=minutes)
    return None


class SenseService:
    def __init__(self, pool, config: ConfigView, intake: Intake, health: HealthState,
                 registry: CollectorRegistry | None = None,
                 migrated: Callable[[], bool] = lambda: True) -> None:
        self.pool = pool
        self.config = config
        self.intake = intake
        self.health = health
        self._migrated = migrated
        self._next_expiry = 0.0
        self.health.set("db", False, fatal=True)  # until proven reachable
        if registry is not None:
            registry.register(IntakeCollector(intake))

    # ── health and upkeep ────────────────────────────────────────────────────

    def health_body(self) -> dict[str, Any]:
        self.health.set("config", self.config.error is None)
        # Shedding is the designed response to overload, but someone should know.
        self.health.set("shedding", not self.intake.shedding())
        body = self.health.body()
        body["intake"] = {**self.intake.stats.as_dict(), "queue_depth": self.intake.queue.qsize(),
                          "queue_max": self.intake.queue.maxsize,
                          "listening": bool(self.intake.listening),
                          "kernel_dropped": self.intake.kernel_dropped()}
        return body

    async def check_db(self) -> bool:
        healthy = await ping(self.pool) and self._migrated()
        self.health.set("db", healthy, fatal=True)
        return healthy

    async def upkeep(self) -> int:
        """Called on a timer: check the database, expire old events in bounded batches."""
        if not await self.check_db():
            return 0
        now = time.monotonic()
        if now < self._next_expiry:
            return 0
        try:
            removed = await store.expire(self.pool, self.config().retention_days)
        except DB_ERRORS:
            return 0
        self._next_expiry = now + (2.0 if removed >= 5000 else 300.0)  # more to do: come back soon
        if removed:
            log.info("expired old events", extra={"removed": removed})
        return removed

    async def sink(self, events) -> None:
        """Where the intake's workers put their batches."""
        if not self._migrated():
            raise RuntimeError("schema not migrated yet")
        await store.insert_events(self.pool, events)

    # ── operations ───────────────────────────────────────────────────────────

    async def ingest(self, batch: list[EventIn], sender: str) -> dict[str, Any]:
        cfg = self.config()
        now = datetime.now(timezone.utc)
        events = []
        for item in batch:
            message = clean(item.message)[: cfg.max_message_chars] or "(empty)"
            stamp = item.time or now
            stamp = stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)
            src, dst = addresses(message)
            events.append(Event(
                message=message, event_time=stamp, received_at=now, origin="http",
                source_addr=sender[:64], host=clean(item.host)[:255], app=clean(item.app)[:64],
                subsystem=item.subsystem or subsystem_of(item.app, message),
                severity=item.severity, event_key=clean(item.key)[:64],
                src_addr=item.src_addr or src, dst_addr=item.dst_addr or dst,
                raw=clean(item.raw)[: cfg.max_message_chars * 2]))
        stored = await store.insert_events(self.pool, events)
        for event in events:
            self.intake.stats.by_kind[(event.subsystem, event.severity)] += 1
        return {"stored": stored}

    async def search(self, *, minutes: float | None = None, since: datetime | None = None,
                     until: datetime | None = None, severity: str | None = None,
                     min_severity: str | None = None, host: str | None = None,
                     subsystem: str | None = None, q: str | None = None, limit: int = 100,
                     before_id: int | None = None, with_raw: bool = False) -> dict[str, Any]:
        severities = [severity] if severity else (store.at_least(min_severity) if min_severity else None)
        limit = max(1, min(limit, self.config().query_limit_max))
        return await store.search(
            self.pool, since=_since(minutes, since), until=until, severities=severities, host=host,
            subsystem=subsystem, q=q, limit=limit, before_id=before_id, with_raw=with_raw)

    async def recent_alerts(self, *, minutes: float | None = 1440, min_severity: str = "high",
                            limit: int = 50) -> dict[str, Any]:
        """The newest high and critical events."""
        return await self.search(minutes=minutes, min_severity=min_severity, limit=limit)

    async def get(self, event_id: int) -> dict[str, Any]:
        event = await store.get_event(self.pool, event_id)
        if event is None:
            raise NotFound(event_id)
        return event

    async def stats(self, *, minutes: float | None = None, since: datetime | None = None,
                    until: datetime | None = None, host: str | None = None) -> dict[str, Any]:
        out = await store.stats(self.pool, since=_since(minutes, since), until=until, host=host)
        out["intake"] = {**self.intake.stats.as_dict(), "queue_depth": self.intake.queue.qsize(),
                         "queue_max": self.intake.queue.maxsize,
                         "kernel_dropped": self.intake.kernel_dropped()}
        return out
