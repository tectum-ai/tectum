"""Leases on a shared model host.

The arbiter does not own the host. It looks at it (`probes.Host.snapshot`), keeps a
list of who was told "go ahead" (leases), and a queue of who is waiting. The rules:

* A lease is granted when what it needs fits beside everything that is on the cards.
  A model that is already resident costs nothing more.
* The queue is ordered by priority (interactive, normal, background), then arrival.
  Nobody is granted ahead of someone waiting before them.
* Work the arbiter cannot control is never killed. A running image-generation job is
  waited for. Another program's model on the model server is waited for; it is never
  unloaded.
* When a lease needs VRAM that the idle image service holds (nothing running, nothing
  waiting), the service is first asked to let go (`POST /free`) and the cards are read
  again. Only if that is not enough, and the owner has configured how
  (`comfyui.control_socket`, or `stop_command` and `start_command`), is it stopped, for
  an interactive or normal lease. It is started again when the last lease that needed
  its room is gone, and counts as started only once it answers `GET /system_stats`. A
  start that does not come up in `comfyui.start_timeout_s` is recorded as failed, with
  the unit's last journal lines, and retried with backoff; it is never left stopped
  silently.
* A model the server loaded partly into system RAM (it did not fit on the cards) is
  unloaded, whoever loaded it, and that is recorded (`split_guard`). When the idle image
  service holds VRAM on the same card, it is asked to let go first (`POST /free`) and
  the unload waits for its VRAM to drop, so the model loads whole on its next request
  rather than splitting again; a busy image service is left alone. Running a big model
  at a fraction of its speed while the host swaps helps nobody. A lease that asks for it
  again while the room is not there is told so: not enough free VRAM.
* A model wholly in VRAM but spread across cards while it would fit on one is unloaded
  so it can load whole (`spread_guard`), after the idle image service on that card is
  asked to let go when the room needs it. Never while a lease is granted, and not again
  when it comes back spread within `spread_retry_s`: then the model server spreads it by
  itself and it is only recorded.
* Optionally (`comfyui.idle_release_gb`), an image service that has held more than that
  much VRAM with an empty queue for `comfyui.idle_release_min` minutes is asked to let go.
* A lease on the whole host (`exclusive`, for a large model) is granted only when
  nothing else holds VRAM that the arbiter may not free.
* A lease that stops renewing expires. When a lease ends, the models it loaded are
  unloaded, unless another lease uses them. A model that was resident before the lease
  was granted is not the lease's and is left alone.
* Each client (the identity in its token) may have a profile: its own size cap, the
  highest priority it may ask for, and whether it may take the whole host. The size cap
  judges only the models a lease names, which are the models that client will put on this
  host. For reason, the lineup the owner configured counts as reason counts it: an entry of
  ``models.contributors`` or ``models.synthesis`` with ``allow_large: true`` may exceed the
  cap, and so may the ``models.synthesis`` model when it fits whole on one card here. A
  refusal names the models it refused (``refused``), so the client can go on without them.
"""

from __future__ import annotations

import asyncio
import json
import logging
import secrets
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable, Mapping

from tectum_common.arbiter import busy_body, busy_message
from tectum_common.modelguard import PRIORITIES, client_profile, model_entry, same_model

from . import schedule
from .config import ArbiterConfig
from .probes import Host, Resident, Snapshot

log = logging.getLogger("tectum.arbiter")

RANK = {name: i for i, name in enumerate(PRIORITIES)}
HOLDING_GB = 0.5           # below this the image service is not "holding" anything worth freeing
UNKNOWN_ETA_S = 300.0      # for work that does not say when it ends
MAX_START_BACKOFF_S = 300.0
STOP_RETRY_S = 60.0         # after a stop command that failed
VRAM_SHORT_S = 900.0        # a model that was unloaded for not fitting: said so for this long


class LeaseError(Exception):
    def __init__(self, status: int, message: str, refused: list[str] | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.message = message
        self.refused = refused or []    # the models refused (over the client's size cap)


# The client that runs the owner's lineup (models.contributors, models.synthesis), and the
# planning overhead it uses by default (reason.vram_overhead): model file size times this.
LINEUP_CLIENT = "reason"
LINEUP_OVERHEAD = 1.2


@dataclass
class Lease:
    id: str
    identity: str            # who asked: the token's subject. Profiles are keyed by it.
    holder: str              # the name shown to people
    purpose: str
    models: list[str]
    vram_gb: float
    priority: str
    max_s: float
    exclusive: bool
    run_id: Any
    created: float
    renewed: float
    state: str = "queued"    # queued | granted
    granted_at: float | None = None
    loaded: list[str] = field(default_factory=list)   # its models that were not resident when granted
    needs_image_room: bool = False                    # the image service was stopped for it
    waiting_for: list[dict[str, Any]] = field(default_factory=list)


def _iso(epoch: float | None) -> str | None:
    return None if epoch is None else datetime.fromtimestamp(epoch, tz=timezone.utc).isoformat()


class Arbiter:
    def __init__(self, config: Callable[[], ArbiterConfig], host: Host, *,
                 models: Callable[[], Mapping[str, Any]] = dict,
                 clock: Callable[[], float] = time.time, state_file: str | Path | None = None,
                 sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep) -> None:
        self.config = config
        self.host = host
        self._models = models          # the shared models section (host size, client profiles)
        self._clock = clock
        self._sleep = sleep
        self.idle_since: float | None = None   # the image service: idle and holding a lot, since
        # card index -> since when its utilization has read 0% at every look (dropped at the
        # first look above 0, or that cannot say). The image service is freed or stopped only
        # when the cards it is on have been quiet for comfyui.idle_gpu_s.
        self.gpu_quiet_since: dict[int, float] = {}
        self.leases: dict[str, Lease] = {}
        self.snap = Snapshot()
        self.actions: deque[dict[str, Any]] = deque(maxlen=30)   # what the arbiter did to the host
        self.paused: dict[str, Any] | None = None                # the image service is stopped by us
        self.start_failures = 0
        self._next_start = 0.0
        self._next_stop = 0.0
        self._first_seen: dict[str, float] = {}
        self._ours: set[str] = set()   # models a lease loaded that are still resident
        self.starting: dict[str, float] | None = None   # a start was asked for; waiting for it to answer
        self.failure: dict[str, Any] | None = None       # the current failed start, with its journal
        self.last_failure: dict[str, Any] | None = None  # kept after it recovers, for diagnosis
        self._freed_at = -1e9
        self._split_seen: dict[str, float] = {}
        self._split_handled: set[str] = set()
        self._spread_seen: dict[str, float] = {}       # model -> when it was first seen spread
        self._spread_said: dict[str, str] = {}         # model -> the last outcome recorded this time
        self._spread_unloaded: dict[str, float] = {}   # model -> when it was last unloaded for it
        self.vram_short: dict[str, dict[str, float]] = {}   # model -> when it was unloaded, its size
        self._state_file = Path(state_file) if state_file else None
        self._load_state()

    # ── what is on the host ──────────────────────────────────────────────────────────

    def total_gb(self) -> float:
        """The host's VRAM. 0 = not known (no card readings and nothing configured)."""
        if self.snap.cards:
            return round(sum(c.total_gb for c in self.snap.cards), 2)
        cfg = self.config()
        if cfg.gpu_total_gb:
            return float(cfg.gpu_total_gb)
        # The arbiter's own endpoint may state its host's size; the models section's figure
        # is for the pool's default host, which need not be this one.
        own = cfg.endpoint.get("gpu_total_gb") if isinstance(cfg.endpoint, dict) else None
        if isinstance(own, (int, float)) and not isinstance(own, bool) and own > 0:
            return float(own)
        try:
            return float(self._models().get("gpu_total_gb") or 0)
        except (TypeError, ValueError):
            return 0.0

    def _resident(self) -> list[Resident]:
        return self.snap.resident or []

    def _image_held(self) -> float:
        comfy = self.snap.comfy
        return float(comfy.held_gb or 0) if comfy is not None and comfy.reachable else 0.0

    def used_gb(self) -> float:
        if self.snap.cards:
            return round(sum(c.used_gb for c in self.snap.cards), 2)
        return round(sum(r.vram_gb for r in self._resident()) + self._image_held(), 2)

    def _is_resident(self, model: str) -> bool:
        return any(same_model(model, r.name) for r in self._resident())

    def need_gb(self, lease: Lease) -> float:
        """What granting this lease would add: its estimate, less the share of its models
        that are resident already (those are free to use)."""
        if not lease.models:
            return lease.vram_gb
        missing = [m for m in lease.models if not self._is_resident(m)]
        return lease.vram_gb * len(missing) / len(lease.models)

    def granted(self) -> list[Lease]:
        return sorted((l for l in self.leases.values() if l.state == "granted"),
                      key=lambda l: l.granted_at or 0)

    def queue(self) -> list[Lease]:
        return sorted((l for l in self.leases.values() if l.state == "queued"),
                      key=lambda l: (RANK[l.priority], l.created))

    def _foreign_models(self, besides: Lease | None = None) -> list[Resident]:
        """Resident models no lease accounts for: another program loaded them."""
        known = [m for l in self.granted() for m in l.models]
        if besides is not None:
            known += besides.models
        return [r for r in self._resident() if not any(same_model(r.name, m) for m in known)]

    # ── deciding ─────────────────────────────────────────────────────────────────────

    def _lease_blocker(self, lease: Lease, now: float) -> dict[str, Any]:
        # A lease ends at its max_s at the latest; usually sooner, when its holder is done.
        return {"kind": "lease", "holder": lease.holder, "purpose": lease.purpose,
                "eta_s": max(0.0, (lease.granted_at or now) + lease.max_s - now),
                "run_id": lease.run_id}

    def _image_blocker(self, running: bool) -> dict[str, Any]:
        cfg, comfy = self.config().comfyui, self.snap.comfy
        if running and comfy is not None and not comfy.busy:
            # Nothing queued, but its GPU is working or has not been quiet long enough.
            _, why = self.comfy_gpu_quiet()
            return {"kind": "image", "holder": "comfyui",
                    "purpose": f"{cfg.purpose}: queue empty, GPU not idle yet ({why})",
                    "eta_s": cfg.idle_gpu_s}
        if running and comfy is not None:
            waiting = f", {comfy.pending} waiting" if comfy.pending else ""
            return {"kind": "image", "holder": "comfyui",
                    "purpose": f"{cfg.purpose}: {comfy.running} running{waiting}",
                    "eta_s": cfg.typical_job_s * (comfy.running + comfy.pending)}
        held = self._image_held()
        amount = f"{held:.1f} GB" if held else "memory"
        return {"kind": "image", "holder": "comfyui",
                "purpose": f"{cfg.purpose}: idle, holding {amount}", "eta_s": None}

    def _model_purpose(self, model: Resident) -> str:
        """A resident model no current lease accounts for. Usually another program's; it can
        also be what a lease of ours left behind (its holder was killed mid-run and another
        lease was using the model when it expired). Either way it is waited for."""
        if any(same_model(model.name, ours) for ours in self._ours):
            return f"model {model.name}, left loaded by an earlier lease"
        return f"model {model.name}, loaded by another program"

    def _model_blocker(self, model: Resident) -> dict[str, Any]:
        return {"kind": "model", "holder": "ollama", "purpose": self._model_purpose(model),
                "eta_s": model.expires_in_s}

    def _unnamed_gb(self) -> float:
        """VRAM in use that is neither a resident model nor the image service."""
        if not self.snap.cards:
            return 0.0
        return max(0.0, self.used_gb() - sum(r.vram_gb for r in self._resident()) - self._image_held())

    def decide(self, lease: Lease, now: float) -> tuple[bool, list[dict[str, Any]], bool]:
        """(grant now, what it is waiting for, stop the image service to make room)."""
        cfg = self.config()
        others = [l for l in self.granted() if l.id != lease.id]
        comfy = self.snap.comfy
        image_up = comfy is not None and comfy.reachable
        image_running = image_up and comfy.busy        # running, or with work waiting: left alone
        # Nothing queued, but its GPU not quiet for long enough: it is not freed or stopped
        # either; where it would be, it is waited for like a running job.
        image_active = image_up and not comfy.busy and not self.comfy_gpu_quiet(now)[0]
        image_held = self._image_held()
        # "pause" asks for room from the idle image service: /free first, then a stop.
        may_stop = cfg.comfyui.may_pause and lease.priority != "background"
        may_free = cfg.comfyui.free_before_stop and now - self._freed_at >= cfg.comfyui.free_cooldown_s
        may_pause = may_stop or may_free
        blockers: list[dict[str, Any]] = [self._lease_blocker(l, now) for l in others if l.exclusive]
        pause = False

        if lease.exclusive:
            blockers = [self._lease_blocker(l, now) for l in others]
            blockers += [self._model_blocker(r) for r in self._foreign_models(lease)]
            if image_running:
                blockers.append(self._image_blocker(True))
            elif image_up and (comfy.held_gb is None or image_held > HOLDING_GB):
                if image_active:
                    blockers.append(self._image_blocker(True))
                elif may_pause:
                    pause = True
                else:
                    blockers.append(self._image_blocker(False))
            unnamed = self._unnamed_gb()
            if unnamed > cfg.exclusive_tolerance_gb:
                names = sorted({p.name for p in self.snap.procs if "ollama" not in p.name.lower()})
                blockers.append({"kind": "process", "holder": names[0] if names else "another program",
                                 "purpose": f"other GPU work holding {unnamed:.1f} GB"
                                            + (f" ({', '.join(names[:3])})" if names else ""),
                                 "eta_s": None})
            return (not blockers and not pause), blockers, pause

        total = self.total_gb()
        need = self.need_gb(lease)
        reserved = sum(self.need_gb(l) for l in others)   # granted, not loaded yet
        free = total - self.used_gb() - reserved
        fits = total <= 0 or need <= free + 1e-6
        if fits and not blockers:
            return True, [], False
        if not fits:
            blockers += [self._lease_blocker(l, now) for l in others if not l.exclusive]
            if image_running:
                blockers.append(self._image_blocker(True))
            elif image_up and image_held > HOLDING_GB and need <= free + image_held + 1e-6:
                if image_active:
                    blockers.append(self._image_blocker(True))
                elif may_pause:
                    pause = True     # stopping it is enough to make the room
                else:
                    blockers.append(self._image_blocker(False))
            elif image_up and image_held > HOLDING_GB:
                blockers.append(self._image_blocker(False))
            blockers += [self._model_blocker(r) for r in self._foreign_models(lease)]
            if not blockers and not pause:
                blockers.append({"kind": "process", "holder": "another program",
                                 "purpose": f"other GPU work ({self.used_gb():.1f} of {total:g} GB in use)",
                                 "eta_s": None})
            short = [m for m in lease.models if any(same_model(m, k) for k in self.vram_short)]
            if short:
                blockers.insert(0, {"kind": "vram", "holder": "model host",
                                    "purpose": f"not enough free VRAM for {short[0]}: needs about {need:.1f} GB, "
                                               f"{max(0.0, free):.1f} GB free (it was loaded partly on the CPU "
                                               "and unloaded)", "eta_s": None})
        return False, blockers, pause

    @staticmethod
    def _eta(blockers: list[dict[str, Any]]) -> float | None:
        """All of them have to go: the longest. None when any of them does not say."""
        if not blockers:
            return 0.0
        times = [b.get("eta_s") for b in blockers]
        return None if any(t is None for t in times) else float(max(times))

    # ── the loop ─────────────────────────────────────────────────────────────────────

    async def tick(self) -> None:
        """Look at the host, end what has expired, grant what can be granted."""
        self.snap = await self.host.snapshot()
        now = self._clock()
        cfg = self.config()
        self._track_gpu_quiet(now)
        await self._guard_splits(now)
        await self._guard_spreads(now)
        await self._idle_release(now)
        self._note_freed()
        for lease in list(self.leases.values()):
            silent = now - lease.renewed > cfg.lease_ttl_s
            overtime = lease.state == "granted" and now - (lease.granted_at or now) > lease.max_s
            if silent or overtime:
                log.info("lease expired", extra={"holder": lease.holder, "state": lease.state,
                                                 "reason": "not renewed" if silent else "max_s reached"})
                await self._end(lease, "expired: not renewed" if silent else "expired: max_s reached")
        head_blockers: list[dict[str, Any]] | None = None
        for lease in self.queue():
            if head_blockers is not None:
                lease.waiting_for = head_blockers     # behind someone who is waiting
                continue
            ok, blockers, pause = self.decide(lease, now)
            if pause:
                await self._pause_image(lease, now)
                ok, blockers, pause = self.decide(lease, self._clock())
                if pause:   # asked to free or stop; the room shows at the next look
                    blockers = blockers or [{"kind": "image", "holder": "comfyui",
                                             "purpose": self._paused_text() or "ComfyUI is making room",
                                             "eta_s": cfg.poll_s * 2}]
            if ok:
                self._grant(lease, now)
            else:
                lease.waiting_for = blockers
                head_blockers = blockers
        await self._resume_image(now)
        self._track_first_seen(now)

    def _grant(self, lease: Lease, now: float) -> None:
        lease.state, lease.granted_at, lease.renewed = "granted", now, now
        lease.waiting_for = []
        lease.loaded = [m for m in lease.models if not self._is_resident(m)]
        self._ours.update(lease.loaded)
        log.info("lease granted", extra={"holder": lease.holder, "purpose": lease.purpose,
                                         "models": lease.models, "exclusive": lease.exclusive})

    async def _end(self, lease: Lease, reason: str) -> list[str]:
        """Remove a lease. Unload the models it loaded, unless another lease uses them."""
        self.leases.pop(lease.id, None)
        if self.paused is not None:
            self.paused["needed_by"].discard(lease.id)
        unloaded: list[str] = []
        if lease.state != "granted":
            return unloaded
        # Any other lease, holding or waiting: unloading what the next in line is about to
        # ask for would only make it load again.
        in_use = [m for l in self.leases.values() for m in l.models]
        for model in lease.loaded:
            if any(same_model(model, other) for other in in_use) or not self._is_resident(model):
                continue
            if await self.host.unload(model):
                unloaded.append(model)
        if unloaded:
            self._act("models_unloaded", holder=lease.holder, purpose=lease.purpose, models=unloaded,
                      reason=reason)
        return unloaded

    # ── the image service ────────────────────────────────────────────────────────────

    def _act(self, action: str, **detail: Any) -> None:
        self.actions.appendleft({"action": action, "at": _iso(self._clock()), **detail})
        log.info(action, extra={k: v for k, v in detail.items() if k != "reason"})

    def _paused_text(self) -> str | None:
        if self.paused is None:
            return None
        text = f"ComfyUI paused for {self.paused['purpose']}; restarts when done"
        if self.start_failures:
            text += f" (start failed {self.start_failures} times; retrying)"
        return text

    async def _pause_image(self, lease: Lease, now: float) -> None:
        cfg = self.config().comfyui
        if self.paused is not None:
            self.paused["needed_by"].add(lease.id)
            lease.needs_image_room = True
            return
        comfy = self.snap.comfy
        if comfy is None or not comfy.reachable or comfy.busy or not self.comfy_gpu_quiet(now)[0]:
            return   # a running job, one waiting, or a GPU at work is waited for, never stopped
        if cfg.free_before_stop and now - self._freed_at >= cfg.free_cooldown_s:
            self._freed_at = now
            used_before, held_before = self.used_gb(), comfy.held_gb
            ok, why = await self.host.free_image()
            self.snap = await self.host.snapshot()
            after = self.snap.comfy
            self._act("comfyui_freed", holder=lease.holder, purpose=lease.purpose, ok=ok, reason=why,
                      held_before_gb=held_before,
                      held_after_gb=after.held_gb if after is not None and after.reachable else None,
                      freed_gb=round(max(0.0, used_before - self.used_gb()), 2) if self.snap.cards else None)
            granted_now, _, still = self.decide(lease, self._clock())
            if granted_now or not still:
                return   # freeing was enough (or something else is now in the way)
            comfy = self.snap.comfy
            if comfy is None or not comfy.reachable or comfy.busy \
                    or not self.comfy_gpu_quiet(self._clock())[0]:
                return   # it took work, or its GPU woke up, while it was freeing
        if not cfg.may_pause or lease.priority == "background":
            return   # freeing is all that may be done
        if now < self._next_stop:
            return   # the stop command failed a moment ago: not tried on every look
        ok, why = await self._image_control("stop")
        if not ok:
            self._next_stop = now + STOP_RETRY_S
            self._act("comfyui_stop_failed", holder=lease.holder, purpose=lease.purpose, reason=why,
                      retry_in_s=round(STOP_RETRY_S))
            return
        lease.needs_image_room = True
        self.paused = {"since": now, "holder": lease.holder, "purpose": lease.purpose,
                       "needed_by": {lease.id}, "held_gb": comfy.held_gb, "used_before_gb": self.used_gb(),
                       "freed_gb": None}
        self._act("comfyui_stopped", holder=lease.holder, purpose=lease.purpose,
                  held_gb=comfy.held_gb, freed_gb=None)
        self._save_state()
        self.snap = await self.host.snapshot()
        self._note_freed()

    def _note_freed(self) -> None:
        """Once the cards show it: how much stopping the image service gave back."""
        paused = self.paused
        if paused is None or paused.get("freed_gb") is not None or paused.get("used_before_gb") is None:
            return
        comfy = self.snap.comfy
        if comfy is not None and comfy.reachable:
            return   # still going down
        freed = round(max(0.0, paused["used_before_gb"] - self.used_gb()), 2) if self.snap.cards \
            else paused.get("held_gb")
        paused["freed_gb"] = freed
        for action in self.actions:
            if action["action"] == "comfyui_stopped" and action.get("freed_gb") is None:
                action["freed_gb"] = freed
                break

    async def _image_control(self, verb: str) -> tuple[bool, str]:
        """Stop or start the image service: through the host control socket when one is
        configured, else with the configured command."""
        cfg = self.config().comfyui
        if cfg.control_socket.strip():
            reply = await self.host.control({"action": verb}, cfg.command_timeout_s)
            return bool(reply.get("ok")), str(reply.get("error") or "")
        return await self.host.command(cfg.stop_command if verb == "stop" else cfg.start_command,
                                       cfg.command_timeout_s)

    async def _journal(self, lines: int) -> list[str]:
        cfg = self.config().comfyui
        if not cfg.control_socket.strip():
            return ["(no control socket configured: the service's journal is not readable from here)"]
        reply = await self.host.control({"action": "journal", "n": lines}, cfg.command_timeout_s)
        if not reply.get("ok"):
            return [f"(journal not readable: {reply.get('error')})"]
        return [str(line) for line in reply.get("lines") or []][-lines:]

    async def _resume_image(self, now: float) -> None:
        paused = self.paused
        if paused is None:
            return
        alive = {l.id for l in self.leases.values()}
        paused["needed_by"] &= alive
        if paused["needed_by"]:
            return
        cfg = self.config().comfyui
        if self.starting is not None:
            comfy = self.snap.comfy
            if comfy is not None and comfy.reachable and comfy.stats_ok:
                self._act("comfyui_started", paused_for=paused["purpose"],
                          paused_s=round(now - paused["since"]), took_s=round(now - self.starting["since"]),
                          after_failures=self.start_failures)
                self.paused, self.starting, self.failure = None, None, None
                self.start_failures, self._next_start = 0, 0.0
                self._save_state()
            elif now >= self.starting["deadline"]:
                await self._start_failed(now, f"started, but did not answer GET /system_stats within "
                                              f"{cfg.start_timeout_s:g}s")
            return
        if now < self._next_start:
            return
        ok, why = await self._image_control("start")
        if ok:
            self.starting = {"since": now, "deadline": now + cfg.start_timeout_s}
            self._act("comfyui_start_requested", paused_for=paused["purpose"], attempt=self.start_failures + 1)
            return
        await self._start_failed(now, why or "the start command failed")

    async def _start_failed(self, now: float, why: str) -> None:
        cfg = self.config().comfyui
        self.starting = None
        self.start_failures += 1
        delay = min(MAX_START_BACKOFF_S, 5.0 * 2 ** (self.start_failures - 1))
        self._next_start = now + delay
        journal = await self._journal(cfg.journal_lines)
        self.failure = self.last_failure = {"at": _iso(now), "reason": why, "attempts": self.start_failures,
                                            "retry_at": _iso(now + delay), "journal": journal}
        if self.start_failures == 1 or self.start_failures % 5 == 0:
            self._act("comfyui_start_failed", reason=why, failures=self.start_failures,
                      retry_in_s=round(delay), journal_lines=len(journal))
        log.error("the image service could not be started; retrying",
                  extra={"failures": self.start_failures, "reason": why})

    # ── models that did not fit ──────────────────────────────────────────────────────

    def splits(self) -> list[Resident]:
        tolerance = self.config().split_tolerance
        return [r for r in self._resident() if r.split(tolerance)]

    async def _guard_splits(self, now: float) -> None:
        cfg = self.config()
        self.vram_short = {k: v for k, v in self.vram_short.items() if now - v["at"] < VRAM_SHORT_S}
        if self.snap.resident is None:
            return   # the model server is not readable: nothing to judge
        split_now = {r.name: r for r in self.splits()}
        for name in list(self._split_seen):
            if name not in split_now:
                del self._split_seen[name]
                self._split_handled.discard(name)
        if cfg.split_guard == "off":
            return
        unloaded = False
        for name, model in split_now.items():
            first = self._split_seen.setdefault(name, now)
            if name in self._split_handled or now - first < cfg.split_grace_s:
                continue
            self._split_handled.add(name)
            self.vram_short[name] = {"at": now, "size_gb": model.size_gb or model.vram_gb}
            detail = {"model": name, "size_gb": model.size_gb, "gpu_gb": model.vram_gb, "cpu_gb": model.cpu_gb}
            if cfg.split_guard == "report":
                self._act("model_split", **detail)
                continue
            freed = cfg.comfyui.free_for_split and await self._free_for_split(model, now)
            ok = await self.host.unload(name)
            unloaded = unloaded or ok
            self._act("model_split_unloaded" if ok else "model_split_unload_failed", **detail,
                      comfyui_freed=freed,
                      reason="loaded partly into system RAM: it did not fit on the cards")
            log.warning("model loaded partly on the CPU", extra={**detail, "unloaded": ok})
        if unloaded:
            self.snap = await self.host.snapshot()

    def _comfy_cards(self) -> tuple[set[int], set[int]]:
        """(cards the image service has processes on, cards the model server has processes on)."""
        match = getattr(self.host, "comfy_match", "")
        comfy, models = set(), set()
        for p in self.snap.procs:
            if p.card is None:
                continue
            unit = (p.unit or "").lower()
            if match and (match in p.name.lower() or match in unit):
                comfy.add(p.card)
            elif "ollama" in p.name.lower() or unit.startswith("ollama"):
                models.add(p.card)
        return comfy, models

    def _track_gpu_quiet(self, now: float) -> None:
        """Note, per card, since when every look has read 0% utilization."""
        seen = set()
        for card in self.snap.cards or []:
            seen.add(card.index)
            if card.util_pct == 0:
                self.gpu_quiet_since.setdefault(card.index, now)
            else:
                self.gpu_quiet_since.pop(card.index, None)   # busy, or it cannot say
        for index in [i for i in self.gpu_quiet_since if i not in seen]:
            del self.gpu_quiet_since[index]

    def comfy_gpu_quiet(self, now: float | None = None) -> tuple[bool, str]:
        """(may the image service be freed or stopped, why not). Its queue being empty is
        not enough: a generation can be on the card with nothing queued (a node still
        working, a job the queue no longer lists). The cards it is on (every card when that
        cannot be told) must read 0% now and have read 0% at every look for
        ``comfyui.idle_gpu_s``. A card that does not report its utilization, or no card
        readings at all, never counts as quiet."""
        window = self.config().comfyui.idle_gpu_s
        now = self._clock() if now is None else now
        cards = self.snap.cards
        if not cards:
            return False, "its GPU's utilization cannot be read"
        comfy_cards, _ = self._comfy_cards()
        watched = [c for c in cards if c.index in comfy_cards] or cards
        for card in watched:
            if card.util_pct is None:
                return False, f"card {card.index} does not report its utilization"
            if card.util_pct > 0:
                return False, f"card {card.index} is {card.util_pct:g}% busy"
            since = self.gpu_quiet_since.get(card.index)
            quiet = 0.0 if since is None else now - since
            if quiet < window:
                return False, f"card {card.index} idle for {quiet:.0f} of {window:g} s"
        return True, ""

    def _comfy_idle_holding(self, more_than: float) -> bool:
        comfy = self.snap.comfy
        return (comfy is not None and comfy.reachable and not comfy.busy and self.paused is None
                and self.starting is None and comfy.held_gb is not None and comfy.held_gb > more_than
                and self.comfy_gpu_quiet()[0])

    async def _free_for_split(self, model: Resident, now: float, *, want_gb: float | None = None,
                              cause: str = "cpu_split") -> bool:
        """The idle image service holds VRAM on the model's card: ask it to let go and wait
        (at most `free_wait_s`) for the VRAM to drop by `want_gb` (default: the part of the
        model in system RAM). True when it was asked."""
        want = model.cpu_gb if want_gb is None else want_gb
        cfg = self.config().comfyui
        if not self._comfy_idle_holding(HOLDING_GB):
            return False      # busy (running or waiting), stopped, or holding nothing worth it
        comfy_cards, model_cards = self._comfy_cards()
        if comfy_cards and model_cards and not comfy_cards & model_cards:
            return False      # it is on another card: freeing it gives the model nothing
        held_before, used_before = self.snap.comfy.held_gb or 0.0, self.used_gb()
        self._freed_at = now
        self.idle_since = None
        ok, why = await self.host.free_image()
        started, held_after, dropped = self._clock(), held_before, False
        while True:
            self.snap = await self.host.snapshot()
            comfy = self.snap.comfy
            if comfy is None or not comfy.reachable:
                held_after, dropped = 0.0, True        # gone altogether: nothing held
            else:
                held_after = comfy.held_gb             # None: this read did not say; keep waiting
                dropped = held_after is not None and (held_after <= HOLDING_GB
                                                      or held_before - held_after >= max(want, 0.1))
            if dropped or not ok or self._clock() - started >= cfg.free_wait_s:
                break
            await self._sleep(1.0)
        self._act("comfyui_freed_for_split", model=model.name, cause=cause, ok=ok, reason=why, dropped=dropped,
                  held_before_gb=held_before, held_after_gb=held_after,
                  freed_gb=round(max(0.0, used_before - self.used_gb()), 2) if self.snap.cards else None,
                  waited_s=round(self._clock() - started, 1))
        return True

    # ── models spread across cards that would fit on one ─────────────────────────────

    def spreads(self) -> list[dict[str, Any]]:
        """Resident models wholly on the cards but across more than one, with where they
        would fit whole. A model in system RAM is the split guard's, not this."""
        cfg = self.config()
        cards = {c.index: c for c in self.snap.cards or []}
        if not cards:
            return []
        comfy_cards, _ = self._comfy_cards()
        idle_comfy = self._comfy_idle_holding(HOLDING_GB)
        match = getattr(self.host, "comfy_match", "")
        comfy_on: dict[int, float] = {}
        for p in self.snap.procs:
            if p.card is not None and match and (match in p.name.lower() or match in (p.unit or "").lower()):
                comfy_on[p.card] = comfy_on.get(p.card, 0.0) + p.used_gb
        if idle_comfy and self.snap.comfy and self.snap.comfy.held_gb and len(comfy_cards) == 1:
            only = next(iter(comfy_cards))      # torch may say more than the process line
            comfy_on[only] = max(comfy_on.get(only, 0.0), self.snap.comfy.held_gb)
        out = []
        for r in self._resident():
            placed = self.snap.placement.get(r.name) or {}
            parts = {c: gb for c, gb in placed.items() if gb >= cfg.spread_min_gb}
            if len(parts) < 2 or r.split(cfg.split_tolerance):
                continue
            need = round(sum(placed.values()), 2)
            best = None
            for idx, card in cards.items():
                free = card.total_gb - card.used_gb + placed.get(idx, 0.0)
                freeable = comfy_on.get(idx, 0.0) if idle_comfy else 0.0
                room = free + freeable
                if room < need + cfg.spread_margin_gb:
                    continue
                cand = {"card": idx, "name": card.name, "total_gb": card.total_gb,
                        "free_gb": round(free, 2), "needs_image_freed": free < need + cfg.spread_margin_gb,
                        "short_gb": round(max(0.0, need + cfg.spread_margin_gb - free), 2)}
                if best is None or (not cand["needs_image_freed"], card.total_gb) > \
                        (not best["needs_image_freed"], best["total_gb"]):
                    best = cand
            out.append({"model": r.name, "resident": r, "need_gb": need,
                        "cards": {str(c): gb for c, gb in sorted(placed.items())}, "fits_on": best})
        return out

    async def _guard_spreads(self, now: float) -> None:
        cfg = self.config()
        if self.snap.resident is None:
            return
        spread_now = {s["model"]: s for s in self.spreads() if s["fits_on"] is not None}
        for name in list(self._spread_seen):
            if name not in spread_now:
                del self._spread_seen[name]
                self._spread_said.pop(name, None)
        if cfg.spread_guard == "off":
            return
        unloaded = False
        for name, sp in spread_now.items():
            first = self._spread_seen.setdefault(name, now)
            if now - first < cfg.split_grace_s or self._spread_said.get(name) in (
                    "unloaded", "unload_pending", "unload_failed", "reported", "spread_again"):
                continue
            target = sp["fits_on"]
            detail = {"model": name, "need_gb": sp["need_gb"], "cards": sp["cards"],
                      "fits_on_card": target["card"], "fits_on": target["name"]}

            def say(outcome: str, **extra: Any) -> None:
                self._spread_said[name] = outcome
                self._act("model_gpu_spread", outcome=outcome, **detail, **extra)

            if cfg.spread_guard == "report":
                say("reported", reason="spread across cards while it would fit on one")
                continue
            last = self._spread_unloaded.get(name)
            if last is not None and now - last < cfg.spread_retry_s:
                say("spread_again", reason="spread again after an unload: the model server places it "
                    "across cards by itself; pin its placement on the host (see the arbiter README)",
                    retry_in_s=round(cfg.spread_retry_s - (now - last)))
                log.warning("model spread again after unload", extra=detail)
                continue
            if self.granted():
                if self._spread_said.get(name) != "deferred":
                    say("deferred", reason="a lease is granted: never unloaded under a lease",
                        leases=len(self.granted()))
                continue
            freed = False
            if target["needs_image_freed"] and cfg.comfyui.free_for_split:
                freed = await self._free_for_split(sp["resident"], now, want_gb=target["short_gb"],
                                                   cause="gpu_spread")
            if self.granted():       # a lease may have been granted while waiting for the free
                say("deferred", reason="a lease is granted: never unloaded under a lease")
                continue
            ok = await self.host.unload(name)
            gone = False
            if ok:
                # The model server accepts an unload at once but keeps a model that is
                # serving a request until it is done: look again before saying it went.
                self.snap = await self.host.snapshot()
                gone = self.snap.resident is not None and not self._is_resident(name)
                self._spread_unloaded[name] = now
            unloaded = unloaded or gone
            say("unloaded" if gone else "unload_pending" if ok else "unload_failed", comfyui_freed=freed,
                reason="spread across cards while it would fit on one" if gone or not ok else
                "asked; the model server keeps it until the request it is serving ends")
            if gone:    # seeing it again is a new episode, and the brake applies
                self._spread_seen.pop(name, None)
                self._spread_said.pop(name, None)
            log.warning("model spread across cards", extra={**detail, "unloaded": ok})
        if unloaded:
            self.snap = await self.host.snapshot()

    async def _idle_release(self, now: float) -> None:
        """Optional: an image service idle with a lot of VRAM for too long is asked to let go."""
        cfg = self.config().comfyui
        if cfg.idle_release_gb is None or not self._comfy_idle_holding(cfg.idle_release_gb):
            self.idle_since = None
            return
        if self.idle_since is None:
            self.idle_since = now
            return
        if now - self.idle_since < cfg.idle_release_min * 60:
            return
        held_before, used_before = self.snap.comfy.held_gb, self.used_gb()
        self._freed_at = now
        self.idle_since = None     # one /free per idle stretch; a free that did not help waits again
        ok, why = await self.host.free_image()
        self.snap = await self.host.snapshot()
        comfy = self.snap.comfy
        self._act("comfyui_idle_released", ok=ok, reason=why, idle_min=round(cfg.idle_release_min, 1),
                  held_before_gb=held_before,
                  held_after_gb=comfy.held_gb if comfy is not None and comfy.reachable else None,
                  freed_gb=round(max(0.0, used_before - self.used_gb()), 2) if self.snap.cards else None)

    def _load_state(self) -> None:
        """An arbiter that restarts while the image service is stopped must still start it."""
        if self._state_file is None:
            return
        try:
            data = json.loads(self._state_file.read_text())
            paused = data.get("paused")
            if isinstance(paused, dict):
                self.paused = {"since": float(paused.get("since") or self._clock()),
                               "holder": str(paused.get("holder") or "?"),
                               "purpose": str(paused.get("purpose") or "an earlier lease"),
                               "needed_by": set(), "held_gb": None, "used_before_gb": None,
                               "freed_gb": paused.get("freed_gb")}
                log.warning("the image service was stopped before a restart; it will be started")
        except FileNotFoundError:
            pass
        except (OSError, ValueError) as exc:
            log.warning("state file unreadable", extra={"reason": type(exc).__name__})

    def _save_state(self) -> None:
        if self._state_file is None:
            return
        try:
            if self.paused is None:
                self._state_file.unlink(missing_ok=True)
            else:
                self._state_file.write_text(json.dumps({"paused": {
                    k: self.paused[k] for k in ("since", "holder", "purpose", "freed_gb")}}))
        except OSError as exc:
            log.warning("state file not written", extra={"reason": type(exc).__name__})

    # ── requests ─────────────────────────────────────────────────────────────────────

    def _profile(self, identity: str):
        return client_profile(self._models(), identity)

    def _largest_card_gb(self) -> float:
        """The largest single card here: read, else stated (the arbiter's endpoint, then the
        models section), else the whole host."""
        if self.snap.cards:
            return max(c.total_gb for c in self.snap.cards)
        cfg = self.config()
        own = cfg.endpoint.get("gpu_card_gb") if isinstance(cfg.endpoint, dict) else None
        for raw in (own, self._models().get("gpu_card_gb")):
            if isinstance(raw, (int, float)) and not isinstance(raw, bool) and raw > 0:
                return float(raw)
        return self.total_gb()

    def _lineup_allows(self, identity: str, model: str, size_gb: float | None) -> bool:
        """May `model` exceed the size cap because the owner's lineup says so? Only for the
        client that runs the lineup, and judged as that client judges it."""
        if identity != LINEUP_CLIENT:
            return False
        section = self._models()
        contributors = section.get("contributors")
        entries = [*(contributors if isinstance(contributors, list) else []), section.get("synthesis")]
        if any(large and same_model(name, model) for name, large in map(model_entry, entries) if name):
            return True
        synthesis, _ = model_entry(section.get("synthesis"))
        if not synthesis or not same_model(synthesis, model) or size_gb is None:
            return False
        card = self._largest_card_gb()
        return card > 0 and size_gb * LINEUP_OVERHEAD <= card

    def _check(self, identity: str, body: Mapping[str, Any]) -> Lease:
        cfg = self.config()
        profile = self._profile(identity)
        purpose = str(body.get("purpose") or "").strip()
        if not purpose:
            raise LeaseError(422, "purpose is required: one sentence a person can read")
        models = body.get("models") or []
        if not isinstance(models, list) or len(models) > 16 or not all(isinstance(m, str) and m for m in models):
            raise LeaseError(422, "models must be a list of up to 16 model names")
        try:
            vram = float(body.get("vram_gb") or 0)
            max_s = float(body.get("max_s") or cfg.default_max_s)
        except (TypeError, ValueError):
            raise LeaseError(422, "vram_gb and max_s must be numbers") from None
        if not 0 <= vram <= 4096 or not 1 <= max_s <= cfg.max_max_s:
            raise LeaseError(422, f"vram_gb must be 0 or more; max_s between 1 and {cfg.max_max_s:g}")
        wanted = body.get("priority") or "normal"
        if wanted not in PRIORITIES:
            raise LeaseError(422, f"priority must be one of {', '.join(PRIORITIES)}")
        exclusive = body.get("exclusive") is True
        if exclusive and not profile.exclusive_allowed:
            raise LeaseError(403, f"client {identity} may not take the whole host "
                                  f"(models.clients.{identity}.exclusive_allowed)")
        refused: dict[str, str] = {}
        for model in models:
            size = next((gb for name, gb in self.snap.sizes.items() if same_model(name, model)), None)
            why = profile.refusal(model, size, self._lineup_allows(identity, model, size))
            if why is not None:
                refused[model] = why.replace("its entry", "its client profile")
        if refused:
            log.warning("lease refused: over the client's size cap", extra={
                "client": identity, "refused": list(refused), "models": models,
                "purpose": purpose[:200], "run_id": body.get("run_id")})
            raise LeaseError(403, f"client {identity}: " + "; ".join(refused.values()),
                             refused=list(refused))
        total = self.total_gb()
        if total > 0 and not exclusive and vram > total:
            raise LeaseError(422, f"{vram:g} GB can never fit: the host has {total:g} GB")
        now = self._clock()
        return Lease(
            id=secrets.token_hex(12), identity=identity,
            holder=str(body.get("holder") or identity).strip()[:64] or identity,
            purpose=purpose[:200], models=list(dict.fromkeys(models)), vram_gb=vram,
            priority=profile.clamp_priority(wanted), max_s=max_s, exclusive=exclusive,
            run_id=body.get("run_id") if isinstance(body.get("run_id"), (int, str)) else None,
            created=now, renewed=now)

    async def request(self, identity: str, body: Mapping[str, Any]) -> tuple[int, dict[str, Any]]:
        if not self.snap.at:
            self.snap = await self.host.snapshot()     # sizes are needed to judge the request
        lease = self._check(identity, body)
        self.leases[lease.id] = lease
        await self.tick()
        return self.reply(lease)

    def _own(self, lease_id: str, identity: str) -> Lease:
        lease = self.leases.get(lease_id)
        if lease is None or lease.identity != identity:
            raise LeaseError(404, "no such lease (it may have expired: ask again)")
        return lease

    async def renew(self, lease_id: str, identity: str) -> tuple[int, dict[str, Any]]:
        lease = self._own(lease_id, identity)
        now = self._clock()
        if lease.state == "granted" and now - (lease.granted_at or now) > lease.max_s:
            self.snap = await self.host.snapshot()
            await self._end(lease, "expired: max_s reached")     # renewing does not outlast max_s
            raise LeaseError(404, "the lease reached its max_s and has ended: ask again")
        lease.renewed = now
        if lease.state == "queued":
            await self.tick()
            lease = self._own(lease_id, identity)
        return self.reply(lease)

    async def release(self, lease_id: str, identity: str) -> dict[str, Any]:
        lease = self._own(lease_id, identity)
        self.snap = await self.host.snapshot()
        unloaded = await self._end(lease, "released")
        await self.tick()      # whoever is next does not wait for the next look
        return {"released": True, "unloaded": unloaded}

    def position(self, lease: Lease) -> int | None:
        ids = [l.id for l in self.queue()]
        return ids.index(lease.id) + 1 if lease.id in ids else None

    def _queue_eta(self, lease: Lease) -> float | None:
        ahead = self.queue()[: (self.position(lease) or 1) - 1]
        base = self._eta(lease.waiting_for)
        return None if base is None else base + sum(min(l.max_s, 600.0) for l in ahead)

    def reply(self, lease: Lease) -> tuple[int, dict[str, Any]]:
        cfg = self.config()
        renew_every = round(cfg.lease_ttl_s / 3, 1)
        if lease.state == "granted":
            return 200, {
                "granted": True, "busy": False,
                "lease": {"id": lease.id, "holder": lease.holder, "purpose": lease.purpose,
                          "models": lease.models, "vram_gb": lease.vram_gb, "priority": lease.priority,
                          "exclusive": lease.exclusive, "max_s": lease.max_s,
                          "granted_at": _iso(lease.granted_at), "renew_every_s": renew_every,
                          "expires_in_s": round(cfg.lease_ttl_s)},
                "resident": {r.name: r.vram_gb for r in self._resident()},
                "note": self._paused_text(),
            }
        first = lease.waiting_for[0] if lease.waiting_for else {
            "holder": "model host", "purpose": "other work", "eta_s": None}
        purpose = first["purpose"]
        if self.paused is not None and first.get("kind") != "image":
            purpose += f". {self._paused_text()}"
        body = busy_body(holder=first["holder"], purpose=purpose, eta_s=self._queue_eta(lease),
                         position=self.position(lease), run_id=lease.run_id,
                         granted=False, lease_id=lease.id, renew_every_s=renew_every,
                         priority=lease.priority,
                         waiting_for=[{k: b.get(k) for k in ("holder", "purpose", "eta_s")}
                                      for b in lease.waiting_for])
        return 202, body

    # ── the picture ──────────────────────────────────────────────────────────────────

    def _track_first_seen(self, now: float) -> None:
        keys = {f"model:{r.name}" for r in self._resident()}
        keys |= {f"proc:{p.pid}" for p in self.snap.procs}
        comfy = self.snap.comfy
        if comfy is not None and comfy.reachable and (comfy.running or self._image_held() > HOLDING_GB):
            keys.add("image")
        if self.snap.resident is not None:   # forget what has left; keep it while the server is unreadable
            self._ours = {m for m in self._ours if self._is_resident(m)
                          or any(same_model(m, x) for l in self.granted() for x in l.models)}
        for key in keys:
            self._first_seen.setdefault(key, now)
        for gone in set(self._first_seen) - keys:
            del self._first_seen[gone]

    def _image_state(self) -> str:
        comfy = self.snap.comfy
        if self.paused is not None and self.failure is not None:
            return "failed"     # until it answers, even while a retry is under way
        if self.starting is not None:
            return "starting"
        if self.paused is not None:
            return "paused"
        if comfy is not None and comfy.reachable:
            return "busy" if comfy.busy else "up"
        return "stopped"

    def degraded(self) -> list[str]:
        out = list(self.snap.degraded)
        if self.start_failures:
            out.append("comfyui_restart")
        if self.splits():
            out.append("model_split")
        if any(s["fits_on"] is not None for s in self.spreads()):
            out.append("model_gpu_spread")
        if self.total_gb() <= 0:
            out.append("capacity_unknown")
        return sorted(set(out))

    def state(self) -> dict[str, Any]:
        now = self._clock()
        cfg = self.config()
        resident = self._resident()
        models_section = self._models()
        granted, queue = self.granted(), self.queue()
        leased = {m: l for l in granted for m in l.models}
        quiet = self.comfy_gpu_quiet(now)

        def owner(name: str) -> str | None:
            return next((l.holder for m, l in leased.items() if same_model(m, name)), None)

        cards = []
        names = [r.name for r in resident]
        with_ollama = {p.card for p in self.snap.procs if "ollama" in p.name.lower()}
        for card in self.snap.cards or []:
            # The model server does not say which card a model is on. Models are listed on a
            # card that runs the server's processes; with no process names, on any card in use.
            here = len(self.snap.cards or []) == 1 or (card.index in with_ollama if with_ollama
                                                       else card.used_gb > HOLDING_GB)
            cards.append({"index": card.index, "name": card.name, "vram_used_gb": card.used_gb,
                          "vram_total_gb": card.total_gb, "models": names if here else [],
                          "util_pct": card.util_pct,
                          "quiet_s": None if card.index not in self.gpu_quiet_since
                          else round(now - self.gpu_quiet_since[card.index], 1)})
        if not cards and self.total_gb() > 0:
            cards.append({"index": None, "name": "host (cards not readable)",
                          "vram_used_gb": self.used_gb(), "vram_total_gb": self.total_gb(),
                          "models": names})

        holders = [{"holder": l.holder, "purpose": l.purpose, "card": None, "vram_gb": l.vram_gb,
                    "run_id": l.run_id, "since": _iso(l.granted_at), "priority": l.priority,
                    "exclusive": l.exclusive, "models": l.models,
                    "ends_in_s": max(0, round((l.granted_at or now) + l.max_s - now))} for l in granted]

        external: list[dict[str, Any]] = []
        comfy = self.snap.comfy
        if self.paused is not None:
            external.append({"holder": "comfyui", "purpose": self._paused_text(), "card": None,
                             "vram_gb": 0.0, "since": _iso(self.paused["since"]), "paused": True})
        elif comfy is not None and comfy.reachable and (comfy.running or self._image_held() > HOLDING_GB):
            blocker = self._image_blocker(comfy.running > 0)
            external.append({"holder": "comfyui", "purpose": blocker["purpose"], "card": None,
                             "vram_gb": comfy.held_gb, "since": _iso(self._first_seen.get("image")),
                             "running": comfy.running, "pending": comfy.pending})
        for model in self._foreign_models():
            external.append({"holder": "ollama", "purpose": self._model_purpose(model),
                             "card": None, "vram_gb": model.vram_gb,
                             "since": _iso(self._first_seen.get(f"model:{model.name}")),
                             "leaves_in_s": None if model.expires_in_s is None else round(model.expires_in_s)})
        match = getattr(self.host, "comfy_match", "")
        for proc in self.snap.procs:
            if "ollama" in proc.name.lower() or (proc.unit or "").startswith("ollama"):
                continue   # shown as its models
            if comfy is not None and comfy.reachable and match and (
                    match in proc.name.lower() or match in (proc.unit or "").lower()):
                continue   # shown as the image service
            external.append({"holder": proc.name.rsplit("/", 1)[-1] or "process",
                             "purpose": f"GPU process {proc.name} (pid {proc.pid})", "card": proc.card,
                             "vram_gb": proc.used_gb, "since": _iso(self._first_seen.get(f"proc:{proc.pid}"))})

        waiting = [{"position": i + 1, "holder": l.holder, "purpose": l.purpose,
                    "eta_s": None if self._queue_eta(l) is None else round(self._queue_eta(l)),
                    "run_id": l.run_id, "priority": l.priority, "exclusive": l.exclusive,
                    "waiting_for": [b["purpose"] for b in l.waiting_for]} for i, l in enumerate(queue)]

        image_running = comfy is not None and comfy.reachable and comfy.running > 0
        busy = bool(granted or queue or image_running or self.paused)
        if granted:
            main = granted[0]
            message = busy_message(f"{main.holder}: {main.purpose}",
                                   max(0.0, (main.granted_at or now) + main.max_s - now), None)
        elif image_running:
            blocker = self._image_blocker(True)
            message = busy_message(blocker["purpose"], blocker["eta_s"], None)
        elif queue and queue[0].waiting_for:
            message = busy_message(queue[0].waiting_for[0]["purpose"], self._eta(queue[0].waiting_for), None)
        else:
            message = "Model host free."
        if self.paused is not None:
            message = f"{message} {self._paused_text()}."

        clients = models_section.get("clients") if isinstance(models_section.get("clients"), Mapping) else {}
        windows = {name: client_profile(models_section, name).schedule for name in clients}
        return {
            "busy": busy, "message": message,
            "cards": cards, "holders": holders, "external": external, "queue": waiting,
            "resident": [{"model": r.name, "vram_gb": r.vram_gb, "size_gb": r.size_gb, "cpu_gb": r.cpu_gb,
                          "split": r.split(cfg.split_tolerance),
                          "leaves_in_s": None if r.expires_in_s is None else round(r.expires_in_s),
                          "used_by": owner(r.name)} for r in resident],
            "splits": [{"model": r.name, "size_gb": r.size_gb, "vram_gb": r.vram_gb, "cpu_gb": r.cpu_gb,
                        "since": _iso(self._split_seen.get(r.name))} for r in self.splits()],
            "split_guard": cfg.split_guard,
            "spreads": [{"model": s["model"], "need_gb": s["need_gb"], "cards": s["cards"],
                         "fits_on_card": None if s["fits_on"] is None else s["fits_on"]["card"],
                         "since": _iso(self._spread_seen.get(s["model"]))} for s in self.spreads()],
            "spread_guard": cfg.spread_guard,
            "total_gb": self.total_gb(), "used_gb": self.used_gb(),
            "comfyui": None if comfy is None else {
                "watched": True, "reachable": comfy.reachable, "running": comfy.running,
                "pending": comfy.pending, "held_gb": comfy.held_gb, "torch_gb": comfy.torch_gb,
                "process_gb": comfy.process_gb, "paused": self.paused is not None,
                "may_be_paused": cfg.comfyui.may_pause, "start_failures": self.start_failures,
                "state": self._image_state(), "starting_since": _iso(self.starting["since"]) if self.starting else None,
                "failure": self.failure, "last_failure": self.last_failure,
                "idle_since": _iso(self.idle_since), "idle_release_gb": cfg.comfyui.idle_release_gb,
                "gpu_quiet": quiet[0], "gpu_not_quiet": quiet[1] or None,
                "idle_gpu_s": cfg.comfyui.idle_gpu_s,
                "note": self._paused_text()},
            "actions": list(self.actions),
            "schedules": schedule.upcoming({n: w for n, w in windows.items() if w},
                                           datetime.fromtimestamp(now, tz=timezone.utc)),
            "degraded": self.degraded(),
            "updated_at": _iso(self.snap.at or now),
        }
