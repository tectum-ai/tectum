"""Rate limit and circuit breaker.

The rate limit is per (caller, target); the breaker is per target, because a
backend that is down is down for everyone. Both hold bounded state.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable

log = logging.getLogger("tectum.gateway.guards")


class RateLimited(Exception):
    def __init__(self, retry_after_s: float):
        super().__init__("rate limit exceeded")
        self.retry_after_s = retry_after_s


class CircuitOpen(Exception):
    def __init__(self, retry_after_s: float):
        super().__init__("circuit open")
        self.retry_after_s = retry_after_s


class TokenBucket:
    """A bucket of `rpm` tokens per (caller, target), refilled continuously."""

    def __init__(self, rpm: int = 120, *, clock: Callable[[], float] = time.monotonic,
                 max_buckets: int = 10_000):
        self.rpm = max(1, int(rpm))
        self._clock = clock
        self._max = max_buckets
        self._buckets: dict[tuple[str, str], tuple[float, float]] = {}  # key -> (level, seen)

    def take(self, caller: str, target: str) -> None:
        now = self._clock()
        key = (caller, target)
        level, seen = self._buckets.get(key, (float(self.rpm), now))
        level = min(float(self.rpm), level + (now - seen) * self.rpm / 60.0)
        if level < 1.0:
            self._buckets[key] = (level, now)
            raise RateLimited(retry_after_s=(1.0 - level) * 60.0 / self.rpm)
        self._buckets[key] = (level - 1.0, now)
        if len(self._buckets) > self._max:
            self._evict(now)

    def _evict(self, now: float) -> None:
        """Forget buckets that have had time to refill completely; they carry no information."""
        full_after = 60.0
        for key in [k for k, (_, seen) in self._buckets.items() if now - seen >= full_after]:
            del self._buckets[key]
        if len(self._buckets) > self._max:  # still too many live callers: drop the oldest half
            oldest = sorted(self._buckets, key=lambda k: self._buckets[k][1])[: self._max // 2]
            for key in oldest:
                del self._buckets[key]


class Breaker:
    """closed -> open after `threshold` consecutive failures -> one trial call after
    `reset_s` (half-open) -> closed on success, open again on failure."""

    def __init__(self, threshold: int = 3, reset_s: float = 30.0, *,
                 clock: Callable[[], float] = time.monotonic):
        self.threshold = max(1, int(threshold))
        self.reset_s = float(reset_s)
        self._clock = clock
        self._failures: dict[str, int] = {}
        self._opened: dict[str, float] = {}
        self._trial: set[str] = set()

    def admit(self, target: str) -> None:
        opened = self._opened.get(target)
        if opened is None:
            return
        remaining = self.reset_s - (self._clock() - opened)
        if remaining > 0 or target in self._trial:
            raise CircuitOpen(retry_after_s=max(remaining, 1.0))
        self._trial.add(target)  # exactly one caller gets to try

    def report(self, target: str, ok: bool) -> None:
        self._trial.discard(target)
        if ok:
            if target in self._opened:
                log.info("circuit closed", extra={"target": target})
            self._failures.pop(target, None)
            self._opened.pop(target, None)
            return
        count = self._failures.get(target, 0) + 1
        self._failures[target] = count
        if count >= self.threshold:
            if target not in self._opened:
                log.warning("circuit open", extra={"target": target, "failures": count})
            self._opened[target] = self._clock()

    def forget(self, target: str) -> None:
        """A target that left the registry takes its breaker state with it."""
        self._failures.pop(target, None)
        self._opened.pop(target, None)
        self._trial.discard(target)

    def state(self) -> dict[str, dict[str, float | int | str]]:
        now = self._clock()
        return {
            t: {"state": "open", "retry_in_s": round(max(0.0, self.reset_s - (now - at)), 1),
                "failures": self._failures.get(t, 0)}
            for t, at in self._opened.items()
        }
