"""A pool of model servers: each model goes to the highest-priority healthy endpoint
that has it.

``models.endpoints`` in tectum.yaml lists the model servers. Besides ``name``, ``kind``
and ``url``, an entry may say:

* ``priority``: higher is tried first (default 0; equal priorities keep the order of
  the list, so a file that sets none behaves exactly as before);
* ``gpu_card_gb`` / ``gpu_total_gb``: that host's largest card and all its VRAM, when
  they differ from the ``models`` section's own figures; a model is fitted against the
  cards of the endpoint it runs on;
* ``arbiter``: true for the endpoint on the GPU arbiter's own host. Core marks the one
  that ``arbiter.endpoint`` names; leases are asked for models on that endpoint only.

Health is ``GET /api/version`` (an OpenAI-compatible server: ``GET /v1/models``), asked
at most every ``health_ttl_s``. What a server has is ``GET /api/tags`` (``/v1/models``),
read at most every ``tags_ttl_s``. A server that stops answering keeps its last list,
used only to tell that a model has been sent past its preferred endpoint; that is
logged as a warning, once each time the route changes.

Nothing here pulls, loads, unloads or deletes a model.
"""

from __future__ import annotations

import asyncio
import logging
import math
import os
import re
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

import httpx

log = logging.getLogger("tectum.modelpool")

KINDS = ("ollama", "openai")
ENV_NAME = re.compile(r"^[A-Z][A-Z0-9_]{0,63}$")
DEFAULT_TAGS_TTL_S = 60.0
DEFAULT_HEALTH_TTL_S = 15.0


def _gb(raw: Any) -> float | None:
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    return float(raw) if math.isfinite(raw) and raw > 0 else None


def _priority(raw: Any) -> int:
    if isinstance(raw, bool):
        return 0
    try:
        return int(raw)
    except (TypeError, ValueError):
        return 0


@dataclass(frozen=True)
class PoolEndpoint:
    name: str
    kind: str
    url: str
    priority: int = 0
    order: int = 0                     # place in models.endpoints: breaks priority ties
    gpu_total_gb: float | None = None  # this host's VRAM, when it says
    gpu_card_gb: float | None = None   # this host's largest card, when it says
    arbiter: bool | None = None        # the arbiter's host (True), not it (False), unsaid (None)
    api_key_env: str | None = None

    def as_dict(self) -> dict[str, Any]:
        """The endpoint object modules already pass around ({name, kind, url, ...})."""
        out: dict[str, Any] = {"name": self.name, "kind": self.kind, "url": self.url,
                               "priority": self.priority}
        for key in ("gpu_total_gb", "gpu_card_gb", "arbiter", "api_key_env"):
            if getattr(self, key) is not None:
                out[key] = getattr(self, key)
        return out


def pool_endpoints(entries: Any) -> list[PoolEndpoint]:
    """The usable entries of ``models.endpoints``, best first: priority high to low, then
    the order of the list. An entry without a URL or of an unknown kind is left out; a
    name used twice keeps its first entry."""
    out: list[PoolEndpoint] = []
    seen: set[str] = set()
    for order, e in enumerate(entries if isinstance(entries, (list, tuple)) else []):
        if not isinstance(e, Mapping) or not e.get("url"):
            continue
        kind = e.get("kind", "ollama")
        if kind not in KINDS:
            continue
        url = str(e["url"]).strip().rstrip("/")
        name = str(e.get("name") or url)
        if name in seen:
            continue
        seen.add(name)
        key_env = e.get("api_key_env")
        out.append(PoolEndpoint(
            name=name, kind=kind, url=url, priority=_priority(e.get("priority", 0)), order=order,
            gpu_total_gb=_gb(e.get("gpu_total_gb")), gpu_card_gb=_gb(e.get("gpu_card_gb")),
            arbiter=e["arbiter"] if isinstance(e.get("arbiter"), bool) else None,
            api_key_env=key_env if isinstance(key_env, str) and ENV_NAME.match(key_env) else None))
    out.sort(key=lambda p: (-p.priority, p.order))
    return out


def arbiter_endpoints(endpoints: Sequence[PoolEndpoint | Mapping[str, Any]]) -> frozenset[str] | None:
    """Names of the endpoints the arbiter manages. None when no entry says (a file from
    before the pool, or no arbiter endpoint named): then, as before, every Ollama
    endpoint is treated as the arbiter's."""
    marked = set()
    for e in endpoints:
        flag = e.arbiter if isinstance(e, PoolEndpoint) else e.get("arbiter")
        name = e.name if isinstance(e, PoolEndpoint) else e.get("name")
        if flag is True and isinstance(name, str):
            marked.add(name)
    return frozenset(marked) if marked else None


def managed_by_arbiter(endpoint_name: str, managed: frozenset[str] | None) -> bool:
    return managed is None or endpoint_name in managed


def same_name(listed: str, wanted: str) -> bool:
    """``qwen3`` also finds ``qwen3:latest``."""
    return listed in (wanted, f"{wanted}:latest")


def _name_of(item: Any) -> str:
    if isinstance(item, Mapping):
        return str(item.get("name") or "")
    return str(getattr(item, "name", "") or "")


@dataclass
class EndpointHealth:
    healthy: bool | None = None          # None: not asked yet
    version: str = ""
    error: str = ""
    checked_at: float = -math.inf
    models: tuple[Any, ...] | None = None  # the last list read; kept while the server is down
    models_at: float = -math.inf
    models_error: str = ""


@dataclass(frozen=True)
class Route:
    endpoint: PoolEndpoint
    item: Any                                  # what the lister gave for the model there
    preferred: PoolEndpoint | None = None      # a better endpoint that had it and is down
    skipped: tuple[tuple[str, str], ...] = ()  # (endpoint, why) passed over on the way

    @property
    def fallback(self) -> bool:
        return self.preferred is not None


Lister = Callable[[PoolEndpoint], Awaitable[Sequence[Any]]]
Pinger = Callable[[PoolEndpoint], Awaitable[str]]
Fits = Callable[[PoolEndpoint, Any], "bool | None"]


@dataclass
class HttpProbe:
    """The plain probes: version and model list over HTTP, with a hard timeout. An
    endpoint that names ``api_key_env`` gets that variable's key and no other."""

    transport: httpx.AsyncBaseTransport | None = None
    timeout_s: float = 5.0
    # A client the caller already has (a module's runtime.http), else one per request.
    client: Callable[[], httpx.AsyncClient | None] | None = field(default=None, repr=False)
    environ: Mapping[str, str] = field(default_factory=lambda: os.environ, repr=False)

    def _headers(self, ep: PoolEndpoint) -> dict[str, str]:
        key = self.environ.get(ep.api_key_env) if ep.api_key_env else ""
        return {"Authorization": f"Bearer {key}"} if key else {}

    @staticmethod
    def _v1(url: str) -> str:
        return url if url.endswith("/v1") else f"{url}/v1"

    async def _get(self, ep: PoolEndpoint, url: str) -> Any:
        shared = self.client() if self.client is not None else None
        async with asyncio.timeout(self.timeout_s):
            if shared is not None:
                resp = await shared.get(url, headers=self._headers(ep),
                                        timeout=httpx.Timeout(self.timeout_s))
            else:
                async with httpx.AsyncClient(transport=self.transport, trust_env=False,
                                             timeout=httpx.Timeout(self.timeout_s)) as client:
                    resp = await client.get(url, headers=self._headers(ep))
        resp.raise_for_status()
        return resp.json()

    async def version(self, ep: PoolEndpoint) -> str:
        if ep.kind == "ollama":
            try:
                data = await self._get(ep, f"{ep.url}/api/version")
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code >= 500:
                    raise
                return ""   # it answered: up, just without that route; its list decides
            return str(data.get("version") or "") if isinstance(data, Mapping) else ""
        try:
            await self._get(ep, f"{self._v1(ep.url)}/models")
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code >= 500:
                raise
        return ""   # an answer (even "who are you?") is a server that is up

    async def models(self, ep: PoolEndpoint) -> list[dict[str, Any]]:
        if ep.kind == "ollama":
            data = await self._get(ep, f"{ep.url}/api/tags")
            return [m for m in (data.get("models") or []) if isinstance(m, dict) and m.get("name")]
        data = await self._get(ep, f"{self._v1(ep.url)}/models")
        return [{"name": str(m["id"])} for m in (data.get("data") or [])
                if isinstance(m, dict) and m.get("id")]


def _why(exc: BaseException) -> str:
    if isinstance(exc, TimeoutError):
        return "no answer in time"
    if isinstance(exc, httpx.HTTPStatusError):
        return f"HTTP {exc.response.status_code}"
    text = str(exc).strip()
    return f"{type(exc).__name__}: {text}"[:160] if text else type(exc).__name__


class ModelPool:
    """The endpoints, their health and what each has, cached. ``configure`` with the
    current ``pool_endpoints``; ``refresh``; then ``route`` a model."""

    def __init__(self, *, lister: Lister | None = None, pinger: Pinger | None = None,
                 probe: HttpProbe | None = None, tags_ttl_s: float = DEFAULT_TAGS_TTL_S,
                 health_ttl_s: float = DEFAULT_HEALTH_TTL_S,
                 clock: Callable[[], float] = time.monotonic,
                 name_of: Callable[[Any], str] = _name_of) -> None:
        probe = probe or HttpProbe()
        self._list = lister or probe.models
        self._ping = pinger or probe.version
        self.tags_ttl_s = tags_ttl_s
        self.health_ttl_s = health_ttl_s
        self._clock = clock
        self._name_of = name_of
        self._endpoints: tuple[PoolEndpoint, ...] = ()
        self._health: dict[tuple[str, str], EndpointHealth] = {}
        self._routes: dict[str, tuple[str, str | None]] = {}   # model -> (endpoint, preferred)

    @property
    def endpoints(self) -> tuple[PoolEndpoint, ...]:
        return self._endpoints

    def configure(self, endpoints: Sequence[PoolEndpoint]) -> None:
        """Set the endpoints, best first. What is known about one whose name and URL did not
        change is kept."""
        self._endpoints = tuple(sorted(endpoints, key=lambda p: (-p.priority, p.order)))
        keep = {(e.name, e.url) for e in self._endpoints}
        self._health = {k: v for k, v in self._health.items() if k in keep}

    def health(self, ep: PoolEndpoint) -> EndpointHealth:
        return self._health.setdefault((ep.name, ep.url), EndpointHealth())

    def invalidate(self) -> None:
        """Ask every endpoint again at the next refresh."""
        for h in self._health.values():
            h.checked_at = h.models_at = -math.inf

    async def check(self, ep: PoolEndpoint, force: bool = False) -> EndpointHealth:
        h = self.health(ep)
        now = self._clock()
        if force or now - h.checked_at >= self.health_ttl_s:
            h.checked_at = now
            try:
                h.version = await self._ping(ep)
                if h.healthy is False:
                    log.info("model endpoint answering again", extra={"endpoint": ep.name})
                h.healthy, h.error = True, ""
            except Exception as exc:  # noqa: BLE001 - a server that is off is a state, not a crash
                if h.healthy is not False:
                    log.warning("model endpoint not answering",
                                extra={"endpoint": ep.name, "reason": _why(exc)})
                h.healthy, h.error = False, _why(exc)
        if h.healthy and (force or h.models is None or now - h.models_at >= self.tags_ttl_s):
            try:
                h.models = tuple(await self._list(ep))
                h.models_at, h.models_error = now, ""
            except Exception as exc:  # noqa: BLE001
                # Answers /api/version but cannot list: no model is sent there this time.
                h.models_error = f"model list: {_why(exc)}"
                h.models_at = now
        return h

    async def refresh(self, force: bool = False) -> None:
        await asyncio.gather(*(self.check(ep, force) for ep in self._endpoints))

    def usable(self, ep: PoolEndpoint) -> bool:
        h = self._health.get((ep.name, ep.url))
        return bool(h and h.healthy and h.models is not None and not h.models_error)

    def models(self, ep: PoolEndpoint) -> list[Any]:
        """What a healthy endpoint has; nothing for one that is down or cannot list."""
        h = self._health.get((ep.name, ep.url))
        return list(h.models or ()) if self.usable(ep) and h else []

    def problem(self, ep: PoolEndpoint) -> str:
        """Why the endpoint is not used now ("" when it is)."""
        h = self._health.get((ep.name, ep.url)) or EndpointHealth()
        return "" if self.usable(ep) else (h.error or h.models_error or "not asked yet")

    def _find(self, ep: PoolEndpoint, model: str, *, last_known: bool = False) -> Any | None:
        h = self._health.get((ep.name, ep.url))
        if h is None or h.models is None or (not last_known and not self.usable(ep)):
            return None
        exact = next((m for m in h.models if self._name_of(m) == model), None)
        return exact if exact is not None else next(
            (m for m in h.models if same_name(self._name_of(m), model)), None)

    def routes(self, model: str, fits: Fits | None = None) -> Route | None:
        """Where ``model`` goes now, from what is cached (no I/O): the best healthy
        endpoint that has it and, when ``fits`` says, on whose cards it fits. When it fits
        on none, the best healthy one that has it. None when no healthy endpoint has it."""
        preferred: PoolEndpoint | None = None
        skipped: list[tuple[str, str]] = []
        first_found: tuple[PoolEndpoint, Any] | None = None
        for ep in self._endpoints:
            item = self._find(ep, model)
            if item is None:
                last = self._find(ep, model, last_known=True) if not self.usable(ep) else None
                # Down, and it had the model (and it would have fitted): this is a fallback.
                if last is not None and (fits is None or fits(ep, last) is not False):
                    preferred = preferred or ep
                    skipped.append((ep.name, f"down ({self.problem(ep)})"))
                continue
            if first_found is None:
                first_found = (ep, item)
            if fits is not None and fits(ep, item) is False:
                skipped.append((ep.name, "does not fit its GPU"))
                continue
            return Route(ep, item, preferred, tuple(skipped))
        if first_found is None:
            return None
        return Route(first_found[0], first_found[1], preferred, tuple(skipped))

    def route(self, model: str, fits: Fits | None = None) -> Route | None:
        """``routes``, and a warning when the model is sent past an endpoint that is down
        (logged once each time where it goes changes)."""
        r = self.routes(model, fits)
        key = (r.endpoint.name, r.preferred.name if r and r.preferred else None) if r else ("", None)
        if self._routes.get(model) != key:
            self._routes[model] = key
            if r is not None and r.preferred is not None:
                log.warning("model sent to a fallback endpoint: its preferred endpoint is down",
                            extra={"model": model, "endpoint": r.endpoint.name,
                                   "preferred": r.preferred.name, "skipped": list(r.skipped)})
            elif r is not None and len(self._endpoints) > 1:
                log.info("model routed", extra={"model": model, "endpoint": r.endpoint.name})
        return r

    def holders(self, model: str) -> list[str]:
        """The healthy endpoints that have the model, best first."""
        return [ep.name for ep in self._endpoints if self._find(ep, model) is not None]

    def status(self) -> list[dict[str, Any]]:
        """Each endpoint as pulse and /models/endpoints show it."""
        out = []
        now = self._clock()
        for ep in self._endpoints:
            h = self._health.get((ep.name, ep.url)) or EndpointHealth()
            out.append({
                **ep.as_dict(),
                "healthy": h.healthy, "version": h.version or None,
                "error": h.error or h.models_error or None,
                "models": len(h.models) if h.models is not None else None,
                "checked_s_ago": None if h.checked_at == -math.inf else round(now - h.checked_at, 1),
            })
        return out


__all__ = ["PoolEndpoint", "ModelPool", "Route", "HttpProbe", "EndpointHealth", "pool_endpoints",
           "arbiter_endpoints", "managed_by_arbiter", "same_name"]
