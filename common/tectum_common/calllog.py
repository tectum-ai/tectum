"""Call records on their way to core's call log.

Used by the gateway for every tool call, and by every module for calls that reach
it directly on the open LAN listener (docs/LAN.md).

Every tool call is recorded here and posted to core in batches. When core is
unreachable the records wait in a bounded buffer; when the buffer is full the
oldest are dropped and counted, so a long outage costs history, never memory and
never a tool call. Each record carries a UUID, so a batch whose reply was lost
can be sent again without being stored twice.
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections import deque
from collections.abc import Awaitable, Callable
from typing import Any

from .coreclient import backoff_delay

log = logging.getLogger("tectum.calllog")

Poster = Callable[[list[dict[str, Any]]], Awaitable[None]]


class CallLogBuffer:
    def __init__(
        self,
        post: Poster,
        *,
        max_entries: int = 10_000,
        batch_size: int = 200,
        flush_interval_s: float = 2.0,
        backoff_cap_s: float = 60.0,
    ):
        self._post = post
        self.max_entries = max_entries
        self.batch_size = batch_size
        self.flush_interval_s = flush_interval_s
        self.backoff_cap_s = backoff_cap_s
        self._buffer: deque[dict[str, Any]] = deque()
        self.dropped = 0
        self.sent = 0
        self.failures = 0   # consecutive failed posts

    def __len__(self) -> int:
        return len(self._buffer)

    def record(self, *, caller: str, target: str, tool: str, ok: bool, latency_ms: float,
               error_kind: str | None = None, bytes_in: int | None = None,
               bytes_out: int | None = None) -> None:
        self._append({
            "id": str(uuid.uuid4()),
            "at": time.time(),
            "caller": caller[:128] or "unknown",
            "target": target[:128] or "unknown",
            "tool": tool[:256] or "unknown",
            "ok": ok,
            "latency_ms": max(0, int(latency_ms)),
            "error_kind": error_kind,
            "bytes_in": bytes_in,
            "bytes_out": bytes_out,
        })

    def _append(self, entry: dict[str, Any]) -> None:
        self._buffer.append(entry)
        while len(self._buffer) > self.max_entries:
            self._buffer.popleft()
            self.dropped += 1

    async def flush_once(self) -> bool:
        """Send one batch. True when the buffer needs no more attention right now."""
        if not self._buffer:
            return True
        batch = [self._buffer.popleft() for _ in range(min(self.batch_size, len(self._buffer)))]
        try:
            await self._post(batch)
        except asyncio.CancelledError:
            self._put_back(batch)
            raise
        except Exception as exc:  # noqa: BLE001 - core being away must not disturb anything
            self._put_back(batch)
            self.failures += 1
            if self.failures == 1 or self.failures % 20 == 0:
                log.warning("call log not delivered",
                            extra={"error": type(exc).__name__, "waiting": len(self._buffer),
                                   "failures": self.failures})
            return False
        if self.failures:
            log.info("call log delivery resumed", extra={"waiting": len(self._buffer)})
        self.failures = 0
        self.sent += len(batch)
        return True

    def _put_back(self, batch: list[dict[str, Any]]) -> None:
        """Return an unsent batch to the front, oldest first, still within the bound."""
        self._buffer.extendleft(reversed(batch))
        while len(self._buffer) > self.max_entries:
            self._buffer.popleft()
            self.dropped += 1

    def next_delay(self) -> float:
        if self.failures:
            return backoff_delay(self.failures, base=self.flush_interval_s, cap=self.backoff_cap_s)
        return 0.0 if len(self._buffer) >= self.batch_size else self.flush_interval_s

    async def run(self) -> None:
        while True:
            await self.flush_once()
            await asyncio.sleep(self.next_delay())

    async def drain(self, timeout_s: float = 3.0) -> None:
        """Best effort at shutdown."""
        try:
            async with asyncio.timeout(timeout_s):
                while self._buffer and await self.flush_once():
                    pass
        except (TimeoutError, asyncio.CancelledError):
            pass

    def stats(self) -> dict[str, int]:
        return {"waiting": len(self._buffer), "sent": self.sent, "dropped": self.dropped,
                "failed_posts": self.failures, "capacity": self.max_entries}
