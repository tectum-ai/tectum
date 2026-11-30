"""Talking to core: tokens and the registry heartbeat (contract section 3).

Nothing here may take the module down. Every call has a timeout (set on the
httpx client), every failure is swallowed and retried with capped backoff.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import random
import time
from collections.abc import Awaitable, Callable
from typing import Any

import httpx

from .manifest import Manifest

log = logging.getLogger("tectum.core-client")

HEARTBEAT_INTERVAL_S = 30.0
HEALTH_WATCH_S = 1.0   # how often the module's own health is compared with what core was told
BACKOFF_BASE_S = 2.0
BACKOFF_CAP_S = 60.0
DEFAULT_TIMEOUT = httpx.Timeout(5.0, connect=3.0)


def backoff_delay(
    failures: int,
    *,
    base: float = BACKOFF_BASE_S,
    cap: float = BACKOFF_CAP_S,
    jitter: Callable[[], float] = random.random,
) -> float:
    """Delay before retry number `failures` (1-based): exponential, jittered, never above cap."""
    exponent = min(max(failures, 1) - 1, 16)
    raw = min(cap, base * (2**exponent))
    return min(cap, raw * (0.5 + 0.5 * jitter()))


class TokenSource:
    """Fetches tokens from core with the module secret and caches them until near expiry.

    Core issues them for this module's own identity only.
    """

    def __init__(
        self,
        client: httpx.AsyncClient,
        core_url: str,
        secret: str,
        *,
        clock: Callable[[], float] = time.time,
    ):
        self._client = client
        self._url = f"{core_url.rstrip('/')}/token"
        self._secret = secret
        self._clock = clock
        self._cache: dict[str, tuple[str, float]] = {}

    def invalidate(self, audience: str | None = None) -> None:
        if audience is None:
            self._cache.clear()
        else:
            self._cache.pop(audience, None)

    async def get(self, audience: str) -> str:
        """Return a token for `audience`. Raises httpx.HTTPError / ValueError on failure."""
        cached = self._cache.get(audience)
        if cached and cached[1] - 30 > self._clock():
            return cached[0]
        resp = await self._client.post(
            self._url,
            json={"aud": audience},
            headers={"Authorization": f"Bearer {self._secret}"},
        )
        resp.raise_for_status()
        body = resp.json()
        token, exp = body.get("token"), body.get("expires_at")
        if not isinstance(token, str) or not isinstance(exp, (int, float)):
            raise ValueError("core returned a malformed token response")
        self._cache[audience] = (token, float(exp))
        return token


HealthFn = Callable[[], "dict[str, Any] | Awaitable[dict[str, Any]]"]


class Heartbeater:
    def __init__(
        self,
        client: httpx.AsyncClient,
        core_url: str,
        tokens: TokenSource,
        manifest: Manifest,
        health: HealthFn,
        *,
        instance: str,
        url: str | None,
        interval_s: float = HEARTBEAT_INTERVAL_S,
        on_core_up: Callable[[], Awaitable[Any]] | None = None,
        sleep: Callable[[float], Awaitable[Any]] | None = None,
        watch_s: float = HEALTH_WATCH_S,
    ):
        self._client = client
        self._url = f"{core_url.rstrip('/')}/registry/heartbeat"
        self._tokens = tokens
        self._manifest = manifest
        self._health = health
        self._instance = instance
        self._advertise = url
        self._interval = interval_s
        self._on_core_up = on_core_up
        self._sleep = sleep or asyncio.sleep
        self._watch_s = max(0.05, watch_s)
        self.failures = 0  # consecutive
        self.ever_ok = False
        self.last_ok_at: float | None = None
        self._config_rev: str | None = None
        self._sent_state: tuple[Any, ...] | None = None   # health as core last heard it

    @property
    def core_reachable(self) -> bool:
        return self.ever_ok and self.failures == 0

    async def beat_once(self) -> bool:
        """One heartbeat. Returns success; never raises (except cancellation)."""
        try:
            health = self._health()
            if inspect.isawaitable(health):
                health = await health
            state = self._state_of(health)
            token = await self._tokens.get("core")
            resp = await self._client.post(
                self._url,
                json={
                    "manifest": self._manifest.to_dict(),
                    "health": health,
                    "instance": self._instance,
                    "url": self._advertise,
                },
                headers={"Authorization": f"Bearer {token}"},
            )
            if resp.status_code == 401:
                self._tokens.invalidate("core")
            resp.raise_for_status()
            try:
                rev = resp.json().get("config_rev")
            except Exception:  # noqa: BLE001 - the reply body is advisory
                rev = None
        except Exception as exc:  # noqa: BLE001 - a heartbeat must never kill the module
            self.failures += 1
            detail: dict[str, Any] = {"error": type(exc).__name__, "failures": self.failures}
            if isinstance(exc, httpx.HTTPStatusError):
                detail["status"] = exc.response.status_code
            # Log the first failure and then only occasionally, not every retry.
            if self.failures == 1 or self.failures % 10 == 0:
                log.warning("heartbeat failed", extra=detail)
            return False
        recovered = self.failures > 0 or not self.ever_ok
        # Core reports a revision of tectum.yaml; a new one means "re-read your config".
        config_changed = isinstance(rev, str) and rev != self._config_rev
        if isinstance(rev, str):
            self._config_rev = rev
        self.failures = 0
        self.ever_ok = True
        self._sent_state = state
        self.last_ok_at = time.time()
        if recovered:
            log.info("core reachable")
        if recovered or config_changed:
            if self._on_core_up is not None:
                try:
                    await self._on_core_up()
                except Exception as exc:  # noqa: BLE001
                    log.warning("on_core_up hook failed", extra={"error": type(exc).__name__})
        return True

    def next_delay(self) -> float:
        if self.failures == 0:
            return self._interval
        return backoff_delay(self.failures)

    @staticmethod
    def _state_of(health: Any) -> tuple[Any, ...]:
        """What core derives a module's status from: ok, and what is degraded."""
        if not isinstance(health, dict):
            return (None,)
        degraded = health.get("degraded")
        return (health.get("ok"), tuple(sorted(str(d) for d in degraded))
                if isinstance(degraded, (list, tuple, set)) else ())

    async def health_changed(self) -> bool:
        """True when the module's health differs from what core was last told."""
        try:
            health = self._health()
            if inspect.isawaitable(health):
                health = await health
        except Exception:  # noqa: BLE001 - the next regular heartbeat will report it
            return False
        return self._state_of(health) != self._sent_state

    async def run(self) -> None:
        """Heartbeat forever. Cancel the task to stop.

        Between heartbeats the module's own health is watched (an in-process call): the
        moment it changes, core is told, without waiting out the interval. So a module that
        became ready a second after its first heartbeat (its role and migrations arrived)
        is listed as up at once, not 30 s later."""
        while True:
            delivered = await self.beat_once()
            delay, waited = self.next_delay(), 0.0
            while waited < delay:
                # After a failed heartbeat there is nothing to watch for: back off in one sleep.
                step = min(self._watch_s, delay - waited) if delivered else delay
                await self._sleep(step)
                waited += step
                if delivered and await self.health_changed():
                    break
