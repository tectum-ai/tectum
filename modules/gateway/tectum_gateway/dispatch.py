"""One tool call, start to finish.

    may this caller use this target?     -> not_permitted
    does the tool exist (for them)?      -> unknown_tool
    rate limit, per caller per target    -> rate_limited
    circuit breaker, per target          -> circuit_open
    the call itself, under a deadline    -> timeout / unreachable / upstream_error / ...
    breaker report, call log

Whatever happens, the caller gets an MCP tool result (errors as `isError: true`
with a plain sentence) and exactly one record goes to the call log. A scoped
caller asking for a tool outside its namespaces is told the same thing as for a
tool that does not exist, so namespaces cannot be probed.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any

from .auth import Caller
from .calllog import CallLogBuffer
from .connectors import TargetError, split_qualified, text_result
from .connectors.base import BREAKER_KINDS, TIMEOUT
from .guards import Breaker, CircuitOpen, RateLimited, TokenBucket
from .targetset import TargetSet

log = logging.getLogger("tectum.gateway.dispatch")


def _size(value: Any) -> int | None:
    try:
        return len(json.dumps(value, default=str))
    except (TypeError, ValueError):
        return None


class Dispatcher:
    def __init__(self, targets: TargetSet, bucket: TokenBucket, breaker: Breaker,
                 calls: CallLogBuffer, *, call_timeout_s: float = 60.0, metrics: Any = None):
        self.targets = targets
        self.bucket = bucket
        self.breaker = breaker
        self.calls = calls
        self.call_timeout_s = call_timeout_s
        self.timeouts: dict[str, float] = {}   # target or <target>__<tool> -> seconds
        self._metrics = metrics

    def timeout_for(self, target: str, tool: str = "") -> float:
        """Seconds one call may take: the tool's own entry, else the target's, else the default."""
        return self.timeouts.get(f"{target}__{tool}") or self.timeouts.get(target) or self.call_timeout_s

    def longest_for(self, target: str) -> float:
        """The longest any call to this target may take (what its HTTP client must allow)."""
        own = [s for name, s in self.timeouts.items() if name == target or name.startswith(f"{target}__")]
        return max([self.timeout_for(target), *own])

    def visible_tools(self, caller: Caller) -> list[tuple[str, Any]]:
        return [(q, spec) for target, q, spec in self.targets.tools() if caller.allows(target)]

    async def call(self, caller: Caller, qualified: str, arguments: dict[str, Any]) -> dict[str, Any]:
        started = time.monotonic()
        target_name, tool = split_qualified(qualified)
        error_kind: str | None = None
        result: dict[str, Any] | None = None
        try:
            found = self.targets.find(qualified) if caller.allows(target_name) else None
            if found is None:
                error_kind = "unknown_tool" if caller.allows(target_name) else "not_permitted"
                result = text_result(f"unknown tool: {qualified}", is_error=True)
                return result
            entry, tool = found
            if isinstance(arguments, dict) and arguments.get("allow_large") and not caller.allow_large:
                # Large models take the whole model host. Only the master key, or a scoped
                # key marked allow_large, may ask for that; the target trusts this check.
                error_kind = "not_permitted"
                result = text_result(
                    "allow_large needs the master key or a scoped key that has allow_large: true; "
                    "ask again without it, or with models within the size cap", is_error=True)
                return result
            try:
                self.bucket.take(caller.label, target_name)
            except RateLimited as exc:
                error_kind = "rate_limited"
                result = text_result(
                    f"rate limit reached for {target_name} ({self.bucket.rpm} calls a minute); "
                    f"retry in {max(1, round(exc.retry_after_s))}s", is_error=True)
                return result
            try:
                self.breaker.admit(target_name)
            except CircuitOpen as exc:
                error_kind = "circuit_open"
                result = text_result(
                    f"{target_name} is unavailable (it kept failing); retry in "
                    f"{max(1, round(exc.retry_after_s))}s", is_error=True)
                return result
            limit = self.timeout_for(target_name, tool)
            try:
                async with asyncio.timeout(limit):
                    result = await entry.target.call(tool, arguments)
            except TimeoutError:
                error_kind = TIMEOUT
                self.breaker.report(target_name, False)
                result = text_result(
                    f"{target_name} did not answer within {round(limit)}s. The gateway stopped "
                    f"waiting; whatever {tool} started may still be going on.", is_error=True)
                return result
            except TargetError as exc:
                error_kind = exc.kind
                self.breaker.report(target_name, exc.kind not in BREAKER_KINDS)
                result = text_result(exc.message, is_error=True)
                return result
            except Exception as exc:  # noqa: BLE001 - a connector bug must not become a 500
                log.exception("target raised", extra={"target": target_name, "tool": tool})
                error_kind = "internal"
                self.breaker.report(target_name, False)
                result = text_result(f"{target_name} failed: {type(exc).__name__}", is_error=True)
                return result
            self.breaker.report(target_name, True)
            if not isinstance(result, dict) or not isinstance(result.get("content"), list):
                result = text_result(result)
            if result.get("isError"):
                error_kind = "tool_error"   # the tool's own answer; the backend is healthy
            return result
        finally:
            latency_ms = (time.monotonic() - started) * 1000
            ok = error_kind is None
            self.calls.record(
                caller=caller.label, target=target_name or "unknown", tool=tool or qualified,
                ok=ok, latency_ms=latency_ms, error_kind=error_kind,
                bytes_in=_size(arguments), bytes_out=_size(result),
            )
            if self._metrics is not None:
                self._metrics.observe_tool(qualified if error_kind not in ("unknown_tool", "not_permitted")
                                           else "unknown", "ok" if ok else (error_kind or "error"))
            log.info("call", extra={"caller": caller.label, "target": target_name, "tool": tool,
                                    "ok": ok, "kind": error_kind, "ms": round(latency_ms)})
