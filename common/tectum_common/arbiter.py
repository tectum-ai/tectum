"""Waiting politely for a shared model host, and saying why (contract section 10).

Three things live here:

* the **busy reply**: what a module answers when a request has to wait
  (`busy_body`, `busy_message`);
* `ArbiterClient`: asks the arbiter module (if one is registered with core) for a
  lease on the model host before a model is used, renews it, releases it;
* `LeaseKeeper`: the same for a module that makes many small calls (an embedder, a
  classifier): one lease, kept while the calls keep coming.

No arbiter registered means `acquire` returns None, and the caller falls back to the
plain check in `tectum_common.modelguard` (read /api/ps, never force a load).
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any

import httpx

from .modelguard import is_resident, resident_models

log = logging.getLogger("tectum.arbiter-client")

ARBITER = "arbiter"
_LOCATE_TTL_S = 30.0
_TIMEOUT_S = 10.0


def busy_message(purpose: str, eta_s: float | None, position: int | None) -> str:
    """The one line a person reads: who has the host, for how long, and where they stand."""
    text = f"Model host busy: {purpose.strip().rstrip('.') or 'other work'}"
    if eta_s is not None:
        minutes = max(1, round(eta_s / 60))
        text += f"; back in about {minutes} min"
    text += "."
    if position:
        text += f" Your request is #{position} in line."
    return text


def busy_body(*, holder: str, purpose: str, eta_s: float | None, position: int | None,
              run_id: Any = None, **extra: Any) -> dict[str, Any]:
    """The busy reply (contract section 10). Sent with HTTP 202, or as an MCP tool result
    that is not an error."""
    body: dict[str, Any] = {
        "busy": True, "holder": holder, "purpose": purpose,
        "eta_s": None if eta_s is None else round(eta_s),
        "position": position,
        "message": busy_message(purpose, eta_s, position),
    }
    if run_id is not None:
        body["run_id"] = run_id
    body.update(extra)
    return body


@dataclass
class Busy:
    """The host is in use: the arbiter queued the request (`lease_id`) or, without an
    arbiter, the plain check found no room."""

    holder: str
    purpose: str
    eta_s: float | None = None
    position: int | None = None
    lease_id: str | None = None
    renew_every_s: float = 15.0

    def body(self, run_id: Any = None) -> dict[str, Any]:
        return busy_body(holder=self.holder, purpose=self.purpose, eta_s=self.eta_s,
                         position=self.position, run_id=run_id)

    @property
    def message(self) -> str:
        return busy_message(self.purpose, self.eta_s, self.position)


@dataclass
class Lease:
    id: str
    renew_every_s: float = 15.0
    resident: dict[str, float] = field(default_factory=dict)   # what the host had when granted
    granted_at: float = 0.0


class Refused(Exception):
    """The arbiter will never grant this request as asked (the client's profile forbids it).
    `models`: the models it named as the reason (over the client's size cap), when it says;
    the request may be asked again without them."""

    def __init__(self, message: str, models: Sequence[str] = ()) -> None:
        super().__init__(message)
        self.models = tuple(models)


class ArbiterClient:
    """`runtime` is the module's ModuleRuntime (tokens, HTTP client, core's address)."""

    def __init__(self, runtime: Any, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._rt = runtime
        self._clock = clock
        self._url: str | None = None
        self._located_at = -1e9

    async def locate(self) -> str | None:
        """Where the arbiter is, from core's registry. None when none is registered, or
        core cannot be asked: the caller then uses the plain check."""
        if self._clock() - self._located_at < _LOCATE_TTL_S:
            return self._url
        self._located_at = self._clock()
        try:
            token = await self._rt.token_for("core")
            resp = await self._rt.http.get(f"{self._rt.core_url}/registry/{ARBITER}", timeout=_TIMEOUT_S,
                                           headers={"Authorization": f"Bearer {token}"})
            if resp.status_code == 404:
                self._url = None
                return None
            resp.raise_for_status()
            live = [s for s in resp.json().get("services") or []
                    if s.get("status") in ("up", "degraded") and isinstance(s.get("url"), str) and s["url"]]
            self._url = live[0]["url"].rstrip("/") if live else None
        except Exception as exc:  # noqa: BLE001 - not finding the arbiter is never fatal
            log.debug("arbiter not located", extra={"reason": type(exc).__name__})
            self._url = None
        return self._url

    async def _call(self, method: str, path: str, body: dict[str, Any] | None = None) -> httpx.Response | None:
        url = await self.locate()
        if url is None:
            return None
        try:
            token = await self._rt.token_for(ARBITER)
            return await self._rt.http.request(method, f"{url}{path}", json=body, timeout=_TIMEOUT_S,
                                               headers={"Authorization": f"Bearer {token}"})
        except Exception as exc:  # noqa: BLE001 - an arbiter that went away is "no arbiter"
            log.warning("arbiter unreachable; using the plain check", extra={"reason": type(exc).__name__})
            self._located_at = -1e9
            self._url = None
            return None

    @staticmethod
    def _read(resp: httpx.Response) -> Lease | Busy | None:
        try:
            data = resp.json()
        except ValueError:
            return None
        if resp.status_code == 200 and data.get("granted"):
            lease = data.get("lease") or {}
            return Lease(id=str(lease.get("id")), renew_every_s=float(lease.get("renew_every_s") or 15.0),
                         resident=dict(data.get("resident") or {}), granted_at=time.time())
        if resp.status_code == 202 and data.get("busy"):
            return Busy(holder=str(data.get("holder") or "?"), purpose=str(data.get("purpose") or "other work"),
                        eta_s=data.get("eta_s"), position=data.get("position"),
                        lease_id=data.get("lease_id"), renew_every_s=float(data.get("renew_every_s") or 15.0))
        return None

    async def acquire(self, *, purpose: str, models: Sequence[str], vram_gb: float,
                      priority: str = "normal", max_s: float = 600.0, exclusive: bool = False,
                      holder: str | None = None, run_id: Any = None) -> Lease | Busy | None:
        """A lease (go ahead), Busy (queued: renew `lease_id` to keep the place and learn
        when it is granted), or None (no arbiter: use the plain check). Raises Refused when
        the arbiter says this client may never have what it asked for."""
        body = {"purpose": purpose, "models": list(models), "vram_gb": round(float(vram_gb), 2),
                "priority": priority, "max_s": max_s, "exclusive": exclusive}
        if holder:
            body["holder"] = holder
        if run_id is not None:
            body["run_id"] = run_id
        resp = await self._call("POST", "/lease", body)
        if resp is None:
            return None
        if resp.status_code in (403, 422):
            refused: list[str] = []
            try:
                data = resp.json()
                reason = str(data.get("error") or resp.text[:200])
                refused = [m for m in data.get("refused") or [] if isinstance(m, str)]
            except (ValueError, AttributeError):
                reason = resp.text[:200]
            raise Refused(reason, refused)
        return self._read(resp)

    async def renew(self, lease_id: str) -> Lease | Busy | None:
        """Keep a lease, or a place in the queue. None: the lease is gone (expired), or the
        arbiter is; ask again."""
        resp = await self._call("POST", f"/lease/{lease_id}/renew")
        return None if resp is None else self._read(resp)

    async def release(self, lease_id: str) -> None:
        await self._call("DELETE", f"/lease/{lease_id}")


class LeaseKeeper:
    """One lease for a stream of small calls to the same model.

    `ensure()` before each call: True (go ahead), a Busy (skip the model this time and do
    what the module does without it), or None (no arbiter: use the plain check). The lease
    is renewed while calls keep coming and simply runs out when they stop."""

    def __init__(self, client: ArbiterClient | None, *, purpose: str, priority: str = "normal",
                 max_s: float = 300.0, clock: Callable[[], float] = time.monotonic) -> None:
        self._client = client
        self.purpose = purpose
        self.priority = priority
        self.max_s = max_s
        self._clock = clock
        self._lease: Lease | None = None
        self._fresh_until = 0.0
        self._model: str | None = None
        self.busy: Busy | None = None       # why the last call was skipped, for /health and replies
        self.refused: str | None = None

    async def ensure(self, model: str, vram_gb: float) -> bool | Busy | None:
        if self._client is None:
            return None
        now = self._clock()
        if self._lease is not None and self._model == model and now < self._fresh_until:
            return True
        got: Lease | Busy | None = None
        if self._lease is not None and self._model == model:
            got = await self._client.renew(self._lease.id)
        elif self.busy is not None and self.busy.lease_id and self._model == model:
            got = await self._client.renew(self.busy.lease_id)     # keep our place in line
        if got is None:
            try:
                got = await self._client.acquire(purpose=self.purpose, models=[model], vram_gb=vram_gb,
                                                 priority=self.priority, max_s=self.max_s)
                self.refused = None
            except Refused as exc:
                self.refused = str(exc)
                self._lease, self.busy = None, Busy(holder=ARBITER, purpose=f"refused: {exc}")
                return self.busy
        self._model = model
        if isinstance(got, Lease):
            self._lease, self.busy = got, None
            self._fresh_until = now + got.renew_every_s
            return True
        self._lease = None
        if isinstance(got, Busy):
            self.busy = got
            return got
        self.busy = None
        return None     # the arbiter went away between locate and the call


async def plain_room_check(http: httpx.AsyncClient, *, url: str, model: str, need_gb: float,
                           gpu_total_gb: float | None, headers: dict[str, str] | None = None,
                           timeout_s: float = 5.0) -> Busy | None:
    """Without an arbiter: read /api/ps and say whether loading `model` would fit beside
    what is resident. None = go ahead (it is resident already, it fits, or the host's size
    is not known so there is nothing to compare with). Raises what httpx raises when the
    server cannot be asked."""
    if not gpu_total_gb:
        return None
    resp = await http.get(f"{url}/api/ps", headers=headers or {}, timeout=timeout_s)
    resp.raise_for_status()
    resident = resident_models(resp.json())
    if is_resident(model, resident):
        return None
    held = sum(resident.values())
    if held + need_gb <= gpu_total_gb:
        return None
    return Busy(holder="model host",
                purpose=f"other models are loaded ({', '.join(sorted(resident))})", eta_s=None)
