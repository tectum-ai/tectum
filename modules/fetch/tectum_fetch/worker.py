"""fetch-worker: a stateless process that claims source jobs and runs them.

Any number can run side by side (``docker compose up --scale fetch-worker=N``).
A worker holds no state between jobs: the queue, the per-host rate limit and
the results all live in Postgres. It keeps running when the database or core
is unreachable and picks up again when they return.
"""

from __future__ import annotations

import asyncio
import logging
import os
import random
import time
from pathlib import Path
from typing import Any, Callable

import psycopg
from tectum_common.coreclient import backoff_delay

from . import jobs
from .config import FetchConfig
from .labels import BIAS_LABELS
from tectum_common.db import DB_ERRORS
from .net import FetchError, HostBusy, HttpFetcher
from .robots import RobotsCache
from .sources import HANDLERS, Document, SourceContext

log = logging.getLogger("tectum.fetch.worker")

ALIVE_FILE = Path(os.environ.get("TECTUM_FETCH_WORKER_ALIVE_FILE", "/tmp/fetch-worker.alive"))
_HARD_GRACE_S = 20.0
_MAINTENANCE_S = 15.0
_STOP_GRACE_S = 6.0
_CLEANUP_S = 600.0


class Worker:
    def __init__(
        self,
        pool,
        config: Callable[[], FetchConfig],
        fetcher: HttpFetcher,
        *,
        worker_id: str,
        alive_file: Path | None = None,
        migrated: Callable[[], bool] = lambda: True,
    ) -> None:
        self.pool = pool
        self.config = config
        self.fetcher = fetcher
        self.worker_id = worker_id
        self.alive_file = alive_file
        self._migrated = migrated  # tectum_common applies migrations; do not work before
        self.robots = RobotsCache(fetcher, config)
        self.stop = asyncio.Event()
        self.db_ok = False
        self._next_cleanup = 0.0

    # ── one job ──────────────────────────────────────────────────────────────

    async def run_once(self) -> bool:
        """Claim and run one job. False when the queue had nothing ready."""
        if not self._migrated():
            return False
        job = await jobs.claim(self.pool, self.worker_id)
        if job is None:
            return False
        await self._process(job)
        return True

    async def _lease(self, job: jobs.Job) -> None:
        while True:
            await asyncio.sleep(self.config().lease_s / 3)
            try:
                if not await jobs.renew(self.pool, job.id, self.worker_id):
                    log.warning("lost the lease on a job", extra={"job_id": job.id})
                    return
            except DB_ERRORS:
                pass  # try again next tick; the job itself decides whether it can finish

    async def _process(self, job: jobs.Job) -> None:
        cfg = self.config()
        payload = job.payload
        source = str(payload.get("source", ""))
        request_id = job.parent_id
        started = time.monotonic()
        extra = {"job_id": job.id, "request_id": request_id, "source": source,
                 "attempt": job.attempts}
        lease = asyncio.create_task(self._lease(job))
        outcome = "done"
        try:
            handler = HANDLERS.get(source)
            if handler is None or request_id is None:
                raise FetchError(f"unknown source {source[:40]!r}", retryable=False)
            try:
                budget = float(payload.get("time_limit_seconds", 120))
            except (TypeError, ValueError):
                budget = 120.0
            budget = max(5.0, min(budget, cfg.job_time_cap_s))

            async def store(doc: Document) -> None:
                await jobs.store_document(self.pool, request_id, job.id, doc)

            ctx = SourceContext(
                cfg=cfg, fetcher=self.fetcher, payload=payload, store=store,
                deadline=started + budget, robots=self.robots,
            )
            # The source stops starting work at its deadline; this is the hard stop behind it.
            async with asyncio.timeout(budget + _HARD_GRACE_S):
                result = await handler(ctx)
            result["seconds"] = round(time.monotonic() - started, 2)
            await jobs.complete(self.pool, job, self.worker_id, result)
        except asyncio.CancelledError:
            # Shutdown mid-job: hand the job back without spending an attempt.
            await asyncio.shield(self._safe_defer(job, 0.0, "worker shut down mid-job"))
            raise
        except HostBusy as exc:
            if int(payload.get("deferrals", 0) or 0) >= jobs.MAX_DEFERRALS:
                outcome = await self._fail(job, f"rate limited too long: {exc}", True)
            else:
                outcome = "deferred"
                await self._safe_defer(job, exc.retry_in_s, str(exc))
        except FetchError as exc:
            outcome = await self._fail(job, str(exc), exc.retryable)
        except TimeoutError:
            outcome = await self._fail(job, "source job exceeded its hard time limit", True)
        except DB_ERRORS as exc:
            # Cannot record anything right now; the lease will lapse and the job is reclaimed.
            outcome = "db-error"
            log.warning("database error during job", extra={**extra, "reason": type(exc).__name__})
        except Exception as exc:  # a bug in a source must not take the worker down
            log.exception("source handler crashed", extra=extra)
            outcome = await self._fail(job, f"internal error: {type(exc).__name__}", True)
        finally:
            lease.cancel()
        log.info("job finished", extra={**extra, "outcome": outcome,
                                        "seconds": round(time.monotonic() - started, 2)})
        if request_id is not None and outcome in ("done", "failed", "dead"):
            try:
                await jobs.finalize_ready(self.pool, request_id)
            except DB_ERRORS:
                pass  # the maintenance sweep closes it later

    async def _fail(self, job: jobs.Job, error: str, retryable: bool) -> str:
        cfg = self.config()
        delay = backoff_delay(job.attempts, base=cfg.job_backoff_base_s, cap=cfg.job_backoff_cap_s)
        try:
            return await jobs.fail(
                self.pool, job, self.worker_id, error, retryable=retryable, delay_s=delay
            )
        except DB_ERRORS:
            return "db-error"

    async def _safe_defer(self, job: jobs.Job, delay_s: float, reason: str) -> None:
        try:
            await jobs.defer(self.pool, job, self.worker_id, delay_s, reason)
        except DB_ERRORS:
            pass

    # ── loops ────────────────────────────────────────────────────────────────

    async def _sleep(self, seconds: float) -> None:
        try:
            await asyncio.wait_for(self.stop.wait(), timeout=seconds)
        except TimeoutError:
            pass

    async def _slot(self) -> None:
        idle = 0
        db_failures = 0
        while not self.stop.is_set():
            try:
                worked = await self.run_once()
                if db_failures:
                    log.info("database reachable again")
                db_failures = 0
            except DB_ERRORS as exc:
                db_failures += 1
                if db_failures == 1:
                    log.warning("database unreachable; waiting",
                                extra={"reason": type(exc).__name__})
                await self._sleep(backoff_delay(db_failures, base=1.0, cap=30.0))
                continue
            if worked:
                idle = 0
            else:
                idle += 1
                await self._sleep(min(5.0, 0.5 * idle) * random.uniform(0.7, 1.0))

    async def _maintenance(self) -> None:
        while not self.stop.is_set():
            if self.alive_file is not None:
                try:
                    self.alive_file.touch()
                except OSError:
                    pass
            try:
                if not self._migrated():
                    raise psycopg.OperationalError("schema not migrated yet")
                reaped = await jobs.reap_stale(self.pool, self.config().lease_s)
                if reaped:
                    log.warning("reclaimed stale jobs", extra={"count": reaped})
                await jobs.finalize_ready(self.pool)
                await self._retention()
                self.db_ok = True
            except DB_ERRORS:
                self.db_ok = False
            except Exception as exc:  # e.g. a failed migration: report, keep going
                self.db_ok = False
                log.error("worker maintenance failed", extra={"reason": str(exc)[:300]})
            await self._sleep(_MAINTENANCE_S * random.uniform(0.7, 1.0))

    async def _retention(self) -> None:
        """Delete expired rows, at most every few minutes from this worker."""
        now = time.monotonic()
        if now < self._next_cleanup:
            return
        cfg = self.config()
        removed = await jobs.cleanup(
            self.pool, retention_days=cfg.retention_days, host_gate_idle_s=cfg.host_gate_idle_s
        )
        # A full batch means there is more to delete: come back sooner.
        self._next_cleanup = now + (30.0 if removed["requests"] >= 500 else _CLEANUP_S)
        if any(removed.values()):
            log.info("retention cleanup", extra=removed)

    async def run_forever(self) -> None:
        slots = [asyncio.create_task(self._slot())
                 for _ in range(self.config().worker_concurrency)]
        maintenance = asyncio.create_task(self._maintenance())
        log.info("worker started", extra={"worker_id": self.worker_id, "slots": len(slots)})
        await self.stop.wait()
        # Let jobs in flight finish briefly, then hand the rest back to the queue.
        _, pending = await asyncio.wait(slots, timeout=_STOP_GRACE_S)
        for task in (*pending, maintenance):
            task.cancel()
        await asyncio.gather(*slots, maintenance, return_exceptions=True)
        log.info("worker stopped", extra={"worker_id": self.worker_id})


    def health(self) -> dict[str, Any]:
        """What this worker reports in its registry heartbeat."""
        cfg = self.config()
        labels = BIAS_LABELS.resolve(cfg.bias_labels, cfg.lean_map)
        body: dict[str, Any] = {
            "ok": self.db_ok,
            "degraded": ([] if self.db_ok else ["db"]) + (["bias_labels"] if labels.error else []),
            "role": "worker",
            "worker_id": self.worker_id,
        }
        if labels.error:
            body["problems"] = {"bias_labels": labels.error}
        return body
