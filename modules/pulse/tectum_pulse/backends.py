"""Everything pulse knows comes from here: core's HTTP API and the modules' HTTP APIs,
called with core-issued tokens. Pulse never opens a database connection.

A call never raises. It returns a ``Result``; when ``ok`` is false the page shows the
panel as unavailable, with the reason, and renders everything else.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import Any, Callable

import httpx

from tectum_common.modelpool import HttpProbe, ModelPool, arbiter_endpoints, pool_endpoints

from . import gpu
from .config import PulseConfig

log = logging.getLogger("tectum.pulse.backends")

_REGISTRY_TTL_S = 5.0
_ARBITER_TTL_S = 4.0
_POOL_TIMEOUT_S = 2.0      # a model server that is off must not hold the Hosts page up
_ARBITER_TIMEOUT_S = 2.0   # the banner is on every page: a slow arbiter must not slow them all


@dataclass
class Result:
    ok: bool
    data: Any = None
    error: str = ""
    status: int | None = None
    busy: dict | None = None   # the module is waiting for the model host: not an error

    @classmethod
    def fail(cls, error: str, status: int | None = None) -> "Result":
        return cls(ok=False, error=error, status=status)


def _reason(module: str, exc: Exception) -> str:
    if isinstance(exc, httpx.TimeoutException):
        return f"{module} did not answer in time"
    if isinstance(exc, httpx.TransportError):
        return f"{module} is unreachable"
    return f"{module}: {type(exc).__name__}"


class Backends:
    def __init__(self, runtime, config: Callable[[], PulseConfig],
                 clock: Callable[[], float] = time.monotonic) -> None:
        self._rt = runtime
        self._config = config
        self._clock = clock
        self._registry: Result | None = None
        self._registry_at = -1e9
        self._arbiter: Result | None = None
        self._arbiter_at = -1e9
        # The model pool (models.endpoints): each server asked directly whether it is up.
        self.pool = ModelPool(probe=HttpProbe(client=lambda: self._rt.http, timeout_s=_POOL_TIMEOUT_S),
                              clock=clock)

    async def _request(self, module: str, method: str, url: str, *,
                       params: dict[str, Any] | None = None, timeout: float | None = None,
                       busy_aware: bool = True, json_body: dict[str, Any] | None = None) -> Result:
        try:
            token = await self._rt.token_for(module)
        except Exception as exc:  # noqa: BLE001 - core down or the module not enabled
            status = getattr(getattr(exc, "response", None), "status_code", None)
            if status == 422:
                return Result.fail(f"{module} is not enabled (core issues no token for it)", 422)
            return Result.fail("core is unreachable, so no token could be issued"
                               if status is None else f"core refused a token for {module} (HTTP {status})")
        try:
            resp = await self._rt.http.request(
                method, url, params={k: v for k, v in (params or {}).items() if v not in (None, "")},
                headers={"Authorization": f"Bearer {token}"}, json=json_body,
                timeout=timeout or self._config().backend_timeout_s)
        except httpx.HTTPError as exc:
            return Result.fail(_reason(module, exc))
        if resp.status_code == 401:
            self._rt.tokens.invalidate(module)
        if busy_aware:
            # A module waiting for the model host says so in a busy body, whatever the
            # status code. That is "queued", with a place in line; it is not a failure.
            try:
                body = resp.json() if resp.content else None
            except ValueError:
                body = None
            if gpu.is_busy(body):
                return Result(ok=False, busy=body, status=resp.status_code,
                              error=f"{module} is waiting for the model host")
        if resp.status_code >= 400:
            if resp.status_code == 404:
                return Result.fail(f"{module} has no such resource", 404)
            if resp.status_code == 503:
                return Result.fail(f"{module} reports it is unavailable (HTTP 503)", 503)
            return Result.fail(f"{module} answered HTTP {resp.status_code}", resp.status_code)
        try:
            data = resp.json() if resp.content else {}
        except ValueError:
            return Result.fail(f"{module} sent a reply that is not JSON", resp.status_code)
        if not isinstance(data, dict):   # every API pulse reads answers with an object
            return Result.fail(f"{module} sent a reply pulse does not understand", resp.status_code)
        return Result(ok=True, data=data, status=resp.status_code)

    # ── core ─────────────────────────────────────────────────────────────────

    async def core(self, path: str, params: dict[str, Any] | None = None) -> Result:
        return await self._request("core", "GET", f"{self._rt.core_url}{path}", params=params)

    async def registry(self, fresh: bool = False) -> Result:
        if not fresh and self._registry is not None and self._clock() - self._registry_at < _REGISTRY_TTL_S:
            return self._registry
        self._registry = await self.core("/registry")
        self._registry_at = self._clock()
        return self._registry

    async def module_url(self, module: str) -> tuple[str | None, str]:
        """(base url, reason when there is none). Taken from core's registry."""
        registry = await self.registry()
        if not registry.ok:
            return None, registry.error
        services = registry.data.get("services")
        instances = [s for s in services if isinstance(s, dict)
                     and s.get("name") == module and isinstance(s.get("url"), str) and s["url"]
                     ] if isinstance(services, list) else []
        if not instances:
            return None, f"{module} is not registered with core"
        live = [s for s in instances if s.get("status") != "down"] or instances
        return str(live[0]["url"]).rstrip("/"), ""

    async def host_agent(self, base_url: str, path: str, params: dict[str, Any] | None = None) -> Result:
        """GET from a host agent. Not a Tectum module: no token, plain read-only JSON."""
        url = base_url.rstrip("/") + path
        try:
            resp = await self._rt.http.get(url, params=params,
                                           timeout=min(self._config().backend_timeout_s, 8.0))
        except httpx.HTTPError as exc:
            return Result.fail(_reason("the host agent", exc))
        if resp.status_code >= 400:
            return Result.fail(f"the host agent answered HTTP {resp.status_code}", resp.status_code)
        try:
            data = resp.json()
        except ValueError:
            return Result.fail("the host agent sent a reply that is not JSON", resp.status_code)
        if not isinstance(data, dict):
            return Result.fail("the host agent sent a reply pulse does not understand", resp.status_code)
        return Result(ok=True, data=data, status=resp.status_code)

    async def arbiter_state(self, fresh: bool = False) -> Result:
        """The GPU arbiter's GET /state, briefly cached. Fails (quietly) until an
        arbiter is registered with core."""
        if not fresh and self._arbiter is not None and self._clock() - self._arbiter_at < _ARBITER_TTL_S:
            return self._arbiter
        base, why = await self.module_url("arbiter")
        if base is None:
            result = Result.fail(why)
        else:
            result = await self._request(
                "arbiter", "GET", f"{base}/state", busy_aware=False,
                timeout=min(_ARBITER_TIMEOUT_S, self._config().backend_timeout_s))
        self._arbiter, self._arbiter_at = result, self._clock()
        return result

    async def model_endpoints(self) -> Result:
        """Every model server of the pool (models.endpoints, best first) and its health:
        GET /api/version, at most every few seconds. Not a module: no token is sent,
        except an endpoint's own key (api_key_env), which pulse does not have."""
        got = await self.core("/config/models")
        if not got.ok:
            return got
        section = got.data.get("config")
        eps = pool_endpoints(section.get("endpoints") if isinstance(section, dict) else None)
        self.pool.configure(eps)
        await self.pool.refresh()
        managed = arbiter_endpoints(eps)
        rows = [{**row, "arbiter": managed is not None and row["name"] in managed}
                for row in self.pool.status()]
        return Result(ok=True, data={"endpoints": rows}, status=200)

    # ── modules ──────────────────────────────────────────────────────────────

    async def module(self, module: str, path: str, params: dict[str, Any] | None = None,
                     method: str = "GET", json_body: dict[str, Any] | None = None) -> Result:
        base, why = await self.module_url(module)
        if base is None:
            return Result.fail(why)
        return await self._request(module, method, f"{base}{path}", params=params,
                                   json_body=json_body)

    # ── login ────────────────────────────────────────────────────────────────

    async def check_key(self, key: str) -> tuple[str | None, str]:
        """Ask the gateway whether this is one of its keys. Returns (role, problem):
        ("admin", "") for the master key, ("viewer", "") for a scoped key, (None, why)
        otherwise. The key goes to the gateway and nowhere else; it is never logged."""
        base, _ = await self.module_url("gateway")
        base = base or self._config().gateway_url.rstrip("/")
        try:
            resp = await self._rt.http.get(f"{base}/status",
                                           headers={"Authorization": f"Bearer {key}"},
                                           timeout=self._config().backend_timeout_s)
        except httpx.HTTPError as exc:
            return None, _reason("the gateway", exc) + ", so keys cannot be checked right now"
        if resp.status_code == 200:
            return "admin", ""
        if resp.status_code == 403:   # a real key, limited to tool calls: a scoped key
            return "viewer", ""
        if resp.status_code == 401:
            return None, "that key was not accepted"
        return None, f"the gateway answered HTTP {resp.status_code}"
