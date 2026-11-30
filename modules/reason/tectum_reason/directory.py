"""What models there are: the configured lineup and what the endpoints actually have.

This is the one place the endpoints' model lists are read. The endpoints are a pool
(``tectum_common.modelpool``): each model is routed to the highest-priority healthy
endpoint that has it and on whose cards it fits; ``available`` lists that copy first, so
everything downstream that takes the first match uses the routed one, and
``endpoint/model`` still names one copy in particular. A model found here is only
listed: it is never selected for being found. Which contributors a run uses by default
is decided by ``planner.defaults`` (the configured ones, else the smallest that fit on
one GPU card) and logged whenever that choice changes."""

from __future__ import annotations

import logging
import time
from typing import Any, Callable

from tectum_common.modelpool import ModelPool, PoolEndpoint, Route

from . import planner
from .config import Lineup, ReasonConfig
from .llm import ModelClient, ModelError, ModelInfo

log = logging.getLogger("tectum.reason.directory")

_LINEUP_TTL_S = 60.0
_MODELS_TTL_S = 30.0    # an endpoint's model list (/api/tags) is read again after this
_HEALTH_TTL_S = 10.0    # ... and asked whether it is up (/api/version) after this


class ModelDirectory:
    def __init__(self, runtime, config: Callable[[], ReasonConfig], client: ModelClient,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self._rt = runtime
        self._config = config
        self._client = client
        self._clock = clock
        self._shared: dict[str, Any] | None = None
        self._shared_at = -1e9
        self.pool = ModelPool(lister=self._list, pinger=self._ping, tags_ttl_s=_MODELS_TTL_S,
                              health_ttl_s=_HEALTH_TTL_S, clock=clock)
        self.routes: dict[str, Route] = {}   # model -> where it runs now
        self.access = False  # at least one endpoint answered the last time we asked
        self.lineup_problems: list[str] = []   # why no run can be planned; for /health
        self._defaults_key: tuple | None = None
        self._defaults_problems: list[str] = []  # no default contributor among what was found

    async def _list(self, ep: PoolEndpoint) -> list[ModelInfo]:
        return await self._client.list_models(ep.as_dict(), self._config().probe_timeout_s)

    async def _ping(self, ep: PoolEndpoint) -> str:
        try:
            return await self._client.version(ep.as_dict(), self._config().probe_timeout_s)
        except ModelError as exc:
            if exc.unreachable:
                raise
            return ""   # it answered, only not that route: its model list decides

    def invalidate(self) -> None:
        self.pool.invalidate()

    async def lineup(self) -> Lineup:
        """models: from tectum.yaml (via core), with reason.models laid over it. When core
        cannot be asked, the last copy (or just the override) is used."""
        if self._rt is not None and self._clock() - self._shared_at >= _LINEUP_TTL_S:
            self._shared_at = self._clock()
            try:
                self._shared = await self._rt.core_config("models")
            except Exception as exc:  # noqa: BLE001 - core being away is not fatal
                log.debug("models section unavailable", extra={"reason": type(exc).__name__})
        lineup = Lineup.from_sections(self._shared, self._config().models)
        self._client.keep_alive = lineup.keep_alive
        self._client.key_envs = {e["url"]: e["api_key_env"] for e in lineup.endpoints if e.get("api_key_env")}
        problems = lineup.problems() + self._defaults_problems
        if problems != self.lineup_problems:
            if problems:
                log.error("lineup not configured; no run will be planned", extra={"problems": problems})
            else:
                log.info("lineup configured")
        self.lineup_problems = problems
        return lineup

    async def available(self, force: bool = False) -> tuple[list[ModelInfo], list[str]]:
        """Every model on every healthy endpoint, and what could not be asked. Each model's
        routed copy comes first (best endpoint that has it and fits it), then the others."""
        lineup = await self.lineup()
        cfg = self._config()
        self.pool.configure(lineup.pool())
        await self.pool.refresh(force)

        def fits(ep: PoolEndpoint, m: ModelInfo) -> bool | None:
            return planner.fits_one_card(m, lineup.gpu_card_for(ep.name),
                                         overhead=cfg.vram_overhead, unknown_gb=cfg.unknown_model_gb)

        everything = [m for ep in self.pool.endpoints for m in self.pool.models(ep)]
        routes: dict[str, Route] = {}
        for m in everything:
            if m.name not in routes:
                r = self.pool.route(m.name, fits)
                if r is not None:
                    routes[m.name] = r
        self.routes = routes
        routed = [r.item for r in routes.values()]
        models = routed + [m for m in everything if m not in routed]
        problems = [f"endpoint {ep.name}: {self.pool.problem(ep)}"
                    for ep in self.pool.endpoints if not self.pool.usable(ep)]
        if not lineup.endpoints:
            problems.append("no model endpoints configured")
        reached = any(self.pool.usable(ep) for ep in self.pool.endpoints)
        if self.access != reached:
            log.info("model access changed", extra={"access": reached, "problems": problems})
        self.access = reached
        return models, problems

    def endpoints(self) -> list[dict[str, Any]]:
        """Each endpoint's health and how many models it has (pool order, best first)."""
        return self.pool.status()

    async def defaults(self, force: bool = False) -> planner.Defaults:
        """The contributors and synthesis model a run uses when the request names none."""
        available, _ = await self.available(force=force)
        lineup = await self.lineup()
        cfg = self._config()
        d = planner.defaults(available, lineup, count=cfg.contributor_count,
                             overhead=cfg.vram_overhead, unknown_gb=cfg.unknown_model_gb)
        if self.access:
            self._defaults_problems = [] if d.contributors else [planner.NO_CONTRIBUTORS]
            self.lineup_problems = lineup.problems() + self._defaults_problems
        if d.key() != self._defaults_key:
            self._defaults_key = d.key()
            log.info("default contributors: %s (%s); synthesis: %s (%s)",
                     ", ".join(d.contributors) or "none", d.contributors_source,
                     d.synthesis or "none", d.synthesis_source,
                     extra={"contributors": d.contributors, "source": d.contributors_source,
                            "synthesis": d.synthesis, "synthesis_source": d.synthesis_source,
                            "missing": d.missing, "why": d.reasons, "found": len(available)})
            if d.missing:
                log.warning("configured models that no endpoint has",
                            extra={"missing": d.missing})
        return d

    async def picker(self, force: bool = False) -> dict[str, Any]:
        """Every model found, with only the defaults selected (``planner.picker``)."""
        await self.defaults(force=force)     # logs the choice if it changed
        available, problems = await self.available()
        cfg = self._config()
        out = planner.picker(available, await self.lineup(), count=cfg.contributor_count,
                             overhead=cfg.vram_overhead, unknown_gb=cfg.unknown_model_gb)
        out["problems"] = problems
        lineup = await self.lineup()
        for row in out["models"]:
            route = self.routes.get(row["model"])
            row["endpoints"] = self.pool.holders(row["model"]) if not row["missing"] else []
            row["gpu_card_gb"] = lineup.gpu_card_for(row["endpoint"]) if row["endpoint"] else None
            row["fallback_from"] = route.preferred.name if route and route.preferred else None
        out["endpoints"] = self.endpoints()
        fallen = [f"{r['model']} runs on {r['endpoint']}: {r['fallback_from']} is down"
                  for r in out["models"] if r.get("fallback_from")]
        if fallen:
            out["notes"] = out.get("notes", []) + fallen
        return out
