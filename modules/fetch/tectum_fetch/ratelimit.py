"""Per-host rate limiting.

Workers are separate stateless processes, so the limit has to live somewhere
they all see. ``DbHostGate`` keeps one row per host in ``fetch.host_gate``
holding the next instant a request to that host may start; taking a slot is a
single atomic upsert. ``MemoryHostGate`` is the same policy in-process, used by
unit tests and by any caller without a database.
"""

from __future__ import annotations

import asyncio
import time
from typing import Awaitable, Callable, Protocol

from .config import FetchConfig


class HostBusy(Exception):
    """The host's queue is longer than we are willing to wait; try again later."""

    def __init__(self, host: str, retry_in_s: float) -> None:
        super().__init__(f"rate limit queue for {host} is {retry_in_s:.1f}s long")
        self.host = host
        self.retry_in_s = retry_in_s


class HostGate(Protocol):
    async def acquire(self, host: str, min_interval_s: float = 0.0) -> float:
        """Wait for this host's next slot. Returns seconds waited. May raise HostBusy.
        `min_interval_s` asks for a longer gap after this request than the configured
        rate gives (a site's Crawl-delay); it never shortens it."""
        ...


_SQL = """
INSERT INTO tectum_fetch.host_gate AS g (host, next_free, denied)
VALUES (%(host)s, now() + make_interval(secs => %(ivl)s), false)
ON CONFLICT (host) DO UPDATE SET
    denied = (g.next_free - now() > make_interval(secs => %(max)s)),
    next_free = CASE
        WHEN g.next_free - now() > make_interval(secs => %(max)s) THEN g.next_free
        ELSE greatest(g.next_free, now()) + make_interval(secs => %(ivl)s)
    END
RETURNING denied, extract(epoch FROM (next_free - now()))::float8
"""


class DbHostGate:
    def __init__(
        self,
        pool,
        config: Callable[[], FetchConfig],
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._pool = pool
        self._config = config
        self._sleep = sleep

    async def acquire(self, host: str, min_interval_s: float = 0.0) -> float:
        cfg = self._config()
        interval = max(1.0 / cfg.per_host_rps, min_interval_s)
        async with self._pool.connection() as conn:
            cur = await conn.execute(
                _SQL, {"host": host.lower(), "ivl": interval, "max": cfg.rate_wait_max_s}
            )
            denied, until_free = await cur.fetchone()
        if denied:
            raise HostBusy(host, max(0.0, until_free))
        wait = max(0.0, until_free - interval)
        if wait > 0:
            await self._sleep(wait)
        return wait


class MemoryHostGate:
    def __init__(
        self,
        config: Callable[[], FetchConfig],
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._config = config
        self._sleep = sleep
        self._clock = clock
        self._next_free: dict[str, float] = {}

    async def acquire(self, host: str, min_interval_s: float = 0.0) -> float:
        cfg = self._config()
        interval = max(1.0 / cfg.per_host_rps, min_interval_s)
        now = self._clock()
        slot = max(self._next_free.get(host.lower(), now), now)
        wait = slot - now
        if wait > cfg.rate_wait_max_s:
            raise HostBusy(host, wait)
        self._next_free[host.lower()] = slot + interval
        if wait > 0:
            await self._sleep(wait)
        return wait
