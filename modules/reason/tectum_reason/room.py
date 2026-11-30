"""Room on a shared model host.

Before a batch of models is asked anything, the endpoint is asked what it has in
memory (``/api/ps``). Everything resident counts against ``models.gpu_total_gb``,
whoever loaded it. A model of the batch that is already resident costs nothing
more; one that is not must fit beside everything that is. If it does not, the
batch is not sent: asking would make the server push another program's model out.
The run goes back on the queue instead (``NoRoom``; the worker defers the job, no
attempt spent).

A later batch of the same run may wait a little first: the models of the batch
before it leave after ``keep_alive``, and that alone may make the room.

A run with a large model (one over Tectum's own share) needs the whole host. It is
let through only when nothing is resident that this run did not ask for: other
programs' models are waited for, never pushed out.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Awaitable, Callable, Mapping, Sequence

from tectum_common.modelguard import is_resident, same_model

from .config import Lineup
from .llm import ModelClient, ModelError, ModelInfo

log = logging.getLogger("tectum.reason.room")

# One wording for every deferral, so a run that waits an hour carries the note once.
BUSY_NOTE = "model host has no room beside what else is resident; the run is waiting for room"
_POLL_S = 5.0
_MAX_WAIT_S = 300.0


class NoRoom(Exception):
    """The batch would not fit beside what is resident. ``detail`` is for the log."""

    def __init__(self, detail: str, *, unreachable: bool = False,
                 busy: dict[str, Any] | None = None, eta_s: float | None = None) -> None:
        super().__init__(detail)
        self.detail = detail
        self.unreachable = unreachable   # the endpoint itself did not answer: the host is off
        self.busy = busy                 # the busy reply, when the arbiter said who has the host
        self.eta_s = eta_s


def keep_alive_seconds(value: str | int) -> float:
    if isinstance(value, (int, float)):
        return float(value)
    for suffix, factor in (("ms", 0.001), ("s", 1.0), ("m", 60.0), ("h", 3600.0)):
        if value.endswith(suffix):
            try:
                return float(value[: -len(suffix)]) * factor
            except ValueError:
                break
    return 120.0


def shortfall(models: Sequence[ModelInfo], needs: Mapping[str, float],
              resident: Mapping[str, float], gpu_total_gb: float) -> str | None:
    """Why these models (all on one endpoint) cannot be used now, or None when they can.
    Resident models are free to use; a new load must fit beside everything resident."""
    new = [m for m in models if not is_resident(m.name, resident)]
    if not new:
        return None
    held = sum(resident.values())
    wanted = sum(needs[m.name] for m in new)
    if held + wanted <= gpu_total_gb:
        return None
    return (f"{held:.1f} GB resident + {wanted:.1f} GB to load "
            f"({', '.join(m.name for m in new)}) > gpu_total_gb {gpu_total_gb:g}")


def foreign(resident: Mapping[str, float], own: Sequence[str]) -> list[str]:
    """Resident models that are not among `own` (the models this run uses)."""
    return [name for name in resident if not any(same_model(name, mine) for mine in own)]


class HostGate:
    def __init__(self, client: ModelClient, lineup: Lineup, *, probe_timeout_s: float = 5.0,
                 sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
                 own: Sequence[str] = ()) -> None:
        self.client = client
        self.lineup = lineup
        self.probe_timeout_s = probe_timeout_s
        self._sleep = sleep
        self.own = list(own)   # every model of the run: what an exclusive run may find resident

    async def _check(self, models: Sequence[ModelInfo], needs: Mapping[str, float],
                     exclusive: bool) -> tuple[tuple[str, bool] | None, dict[str, float]]:
        """((why not, endpoint unreachable) or None when the models may be used,
        what the endpoints had resident)."""
        by_endpoint: dict[str, list[ModelInfo]] = {}
        seen: dict[str, float] = {}
        for m in models:
            if m.local and m.kind == "ollama":   # anything else runs somewhere that is not ours to count
                by_endpoint.setdefault(m.endpoint, []).append(m)
        for name, group in by_endpoint.items():
            endpoint = {"name": name, "kind": "ollama", "url": group[0].url}
            try:
                resident = await self.client.resident(endpoint, self.probe_timeout_s)
            except ModelError as exc:
                # Not knowing what is resident is not permission to load.
                return (f"endpoint {name}: /api/ps could not be read ({exc})", exc.unreachable), seen
            seen.update(resident)
            if exclusive:
                others = foreign(resident, self.own or [m.name for m in group])
                if others:
                    return (f"endpoint {name}: the run needs the whole host and "
                            f"{', '.join(sorted(others))} is resident (not this run's); "
                            "waiting for it to leave", False), seen
                continue   # the host is this run's alone: a large model has all of it
            why = shortfall(group, needs, resident, self.lineup.gpu_total_for(name))
            if why is not None:
                return (f"endpoint {name}: {why}", False), seen
        return None, seen

    async def admit(self, models: Sequence[ModelInfo], needs: Mapping[str, float], *,
                    wait: bool = False, exclusive: bool = False) -> dict[str, float]:
        """Return when the models may be asked, with what was resident at that moment.
        Raise NoRoom when they may not. ``wait``: keep looking for as long as this run's
        earlier models take to leave. ``exclusive``: the run needs the host to itself."""
        deadline = min(_MAX_WAIT_S, keep_alive_seconds(self.lineup.keep_alive) + 30.0) if wait else 0.0
        waited = 0.0
        while True:
            blocked, resident = await self._check(models, needs, exclusive)
            if blocked is None:
                return resident
            if blocked[1] or waited >= deadline:   # a host that is off will not make room by waiting
                raise NoRoom(blocked[0], unreachable=blocked[1])
            await self._sleep(_POLL_S)
            waited += _POLL_S
