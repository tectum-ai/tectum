"""The keeper loop: the only code that talks to the database.

Each cycle: connect if needed, run pending migrations, provision a role and a
schema for every enabled module, load the registry once, write changed registry
rows through. Migrations and provisioning are redone after every reconnect, so
a database that was wiped and came back is put right without restarting core. When the database is down the cycle fails
fast, core keeps serving from memory, and the next try backs off (capped).
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable, Mapping

from tectum_common.coreclient import backoff_delay

from .db import Database
from .registry import Registry, ServiceRecord

log = logging.getLogger("tectum.core.keeper")


class Keeper:
    def __init__(
        self,
        db: Database,
        registry: Registry,
        *,
        module_secrets: Mapping[str, str] | None = None,
        self_beat: Callable[[], None] | None = None,
        interval_s: float = 5.0,
        cycle_timeout_s: float = 30.0,
        backoff_cap_s: float = 60.0,
        retention: Callable[[], tuple[float, float]] | None = None,
        prune_interval_s: float = 3600.0,
        prune_batch: int = 5000,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.db = db
        self.registry = registry
        self._module_secrets = dict(module_secrets or {})
        self.provisioned = False
        self._self_beat = self_beat
        self.interval_s = interval_s
        self.cycle_timeout_s = cycle_timeout_s
        self.backoff_cap_s = backoff_cap_s
        self.db_ok = False
        self.migrated = False
        self.loaded = False
        self.failures = 0
        self.applied: list[str] = []  # files applied by this process at its first connect
        self._pending_deletes: list[tuple[str, str]] = []
        # (finished-jobs retention days, call-log retention days); 0 means keep forever
        self._retention = retention
        self._prune_interval_s = prune_interval_s
        self._prune_batch = prune_batch
        self._clock = clock
        self._next_prune = 0.0
        self.pruned = {"jobs": 0, "call_log": 0}

    async def cycle(self) -> bool:
        if self._self_beat is not None:
            self._self_beat()
        self._pending_deletes.extend(self.registry.prune())
        batch: list[ServiceRecord] = []
        try:
            async with asyncio.timeout(self.cycle_timeout_s):
                await self.db.ensure_connected()
                if not self.migrated:
                    self.applied = await self.db.migrate()
                    self.migrated = True
                if not self.provisioned:
                    await self.db.provision(self._module_secrets)
                    self.provisioned = True
                    log.info("module roles ready", extra={"modules": sorted(self._module_secrets)})
                if not self.loaded:
                    added = self.registry.load(await self.db.load_services())
                    self.loaded = True
                    log.info("registry loaded from database", extra={"rows": added})
                if self._pending_deletes:
                    await self.db.delete_services(self._pending_deletes)
                    self._pending_deletes = []
                batch = self.registry.take_dirty()
                await self.db.save_services(batch)
                await self._prune()
        except asyncio.CancelledError:
            self.registry.mark_dirty(batch)
            raise
        except Exception as exc:  # noqa: BLE001 - the database being down must not stop core
            self.registry.mark_dirty(batch)
            self.failures += 1
            if self.db_ok or self.failures == 1 or self.failures % 20 == 0:
                # First line of the driver/OS message: it names the host, file or SQL
                # state at fault. libpq never puts the password in an error message.
                reason = (str(exc).strip().splitlines() or [""])[0][:300]
                log.warning(
                    "database unavailable",
                    extra={
                        "error": type(exc).__name__,
                        "reason": reason,
                        "failures": self.failures,
                    },
                )
            self.db_ok = False
            self.migrated = self.provisioned = False  # redo both on the next connection
            await self.db.reset()
            return False
        if not self.db_ok:
            log.info("database available")
        self.db_ok = True
        self.failures = 0
        return True

    async def _prune(self) -> None:
        """Delete finished jobs (and, if configured, call-log rows) past their retention.
        At most one bounded batch per table per cycle; while a batch comes back full the
        next cycle continues, otherwise the pruner sleeps for prune_interval_s."""
        if self._retention is None or self._clock() < self._next_prune:
            return
        jobs_days, calls_days = self._retention()
        more = False
        if jobs_days > 0:
            n = await self.db.prune_jobs(jobs_days, self._prune_batch)
            self.pruned["jobs"] += n
            more = more or n >= self._prune_batch
            if n:
                log.info("pruned finished jobs", extra={"rows": n, "retention_days": jobs_days})
        if calls_days > 0:
            n = await self.db.prune_call_log(calls_days, self._prune_batch)
            self.pruned["call_log"] += n
            more = more or n >= self._prune_batch
            if n:
                log.info("pruned call log", extra={"rows": n, "retention_days": calls_days})
        if not more:
            self._next_prune = self._clock() + self._prune_interval_s

    def next_delay(self) -> float:
        if self.failures == 0:
            return self.interval_s
        return backoff_delay(self.failures, base=self.interval_s, cap=self.backoff_cap_s)

    async def run(self) -> None:
        while True:
            await self.cycle()
            await asyncio.sleep(self.next_delay())
