"""HTTP surface of the reason module (port 4720), built on tectum_common.

The API never asks a model anything. It answers from memory or queues a run and returns
a run id; reason-worker does the inference. It does read what the model endpoints have
(``/api/tags``, ``/api/ps``) to report the lineup, which loads nothing.
"""

from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager, suppress
from typing import Any, Literal, Mapping

import httpx
from fastapi import Depends, FastAPI, Query, Request
from fastapi.responses import JSONResponse, Response
from tectum_common import Principal, create_module_app

from tectum_common.db import DB_ERRORS, make_pool, quiet_pool_logging

from . import planner
from .config import DEFAULTS, ConfigView, Env
from .directory import ModelDirectory
from .llm import ModelClient, ModelError
from .manifest import build_manifest
from .mcp import build_mcp
from .peers import Peers
from .service import (MAX_WAIT_S, AskRequest, HealthState, NotAllowed, NotFound, ReasonMetrics,
                      ReasonService)

log = logging.getLogger("tectum.reason.api")

_DB_CHECK_S = 10.0
_MAX_BODY = 256 * 1024


def create_app(
    env: Env,
    *,
    environ: Mapping[str, str] | None = None,
    pool=None,
    http_client: httpx.AsyncClient | None = None,
    model_transport: httpx.AsyncBaseTransport | None = None,
    peers=None,
    background: bool = True,
    heartbeat: bool = True,
) -> FastAPI:
    health = HealthState()
    state: dict[str, Any] = {"pool": pool}

    def health_body() -> dict[str, Any]:
        health.set("config", state["service"].config.error is None)
        problems = state["directory"].lineup_problems
        health.set("lineup", not problems)
        body = health.body()
        if problems:   # no run can be planned until the lineup is listed; say exactly why
            body["lineup_problems"] = list(problems)
        return body

    async def db_loop() -> None:
        while True:
            healthy = await state["service"].check_db()
            with suppress(Exception):   # keeps the lineup's state current for /health
                await state["directory"].lineup()
            await asyncio.sleep(_DB_CHECK_S if healthy else 3.0)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        quiet_pool_logging()
        await state["pool"].open(wait=False)
        task = asyncio.create_task(db_loop()) if background else None
        try:
            yield
        finally:
            if task is not None:
                task.cancel()
                with suppress(asyncio.CancelledError, Exception):
                    await task
            await state["models"].aclose()
            with suppress(Exception):
                await asyncio.wait_for(state["pool"].close(), timeout=5)

    app = create_module_app(
        build_manifest(env.port),
        health=health_body,
        config_defaults=DEFAULTS,
        migrations_dir=env.migrations_dir,
        heartbeat=heartbeat,
        http_client=http_client,
        environ=environ,
        lifespan=lifespan,
    )
    rt = app.state.tectum
    if state["pool"] is None:
        state["pool"] = make_pool(rt.db.connect_kwargs(), name="tectum-reason")
    config = ConfigView(rt.config)
    state["models"] = ModelClient(transport=model_transport, api_key=env.model_api_key)
    directory = state["directory"] = ModelDirectory(rt, config, state["models"])
    service = ReasonService(
        state["pool"], config, peers if peers is not None else Peers(rt, config), health,
        ReasonMetrics(rt.metrics.registry), migrated=lambda: rt.db.migrated)
    state["service"] = service
    app.state.service = service
    app.state.directory = directory

    @app.middleware("http")
    async def limit_body(request: Request, call_next):
        length = request.headers.get("content-length", "0")
        if length.isdigit() and int(length) > _MAX_BODY:
            return JSONResponse({"error": "request body too large"}, status_code=413)
        return await call_next(request)

    @app.exception_handler(NotFound)
    async def on_not_found(request: Request, exc: NotFound):
        return JSONResponse({"error": "no such run"}, status_code=404)

    @app.exception_handler(NotAllowed)
    async def on_not_allowed(request: Request, exc: NotAllowed):
        return JSONResponse({"error": str(exc)}, status_code=403)

    async def on_db_error(request: Request, exc: Exception):
        health.set("db", False, fatal=True)
        log.warning("database unavailable during request", extra={"reason": type(exc).__name__})
        return JSONResponse({"error": "database unavailable"}, status_code=503,
                            headers={"Retry-After": "5"})

    for error_type in DB_ERRORS:
        app.add_exception_handler(error_type, on_db_error)

    api = rt.router()  # every route below requires a bearer token

    @api.post("/ask", status_code=202)
    async def ask(req: AskRequest, response: Response,
                  wait_seconds: float = Query(default=0, ge=0),
                  principal: Principal = Depends(rt.auth)):
        """Queue a run (202), or answer at once from memory (200). `wait_seconds` (at
        most 25; more is treated as 25) waits for a queued run; 200 if it finished in
        that time. Otherwise poll `GET /runs/{id}`."""
        out = await service.ask(req, caller=principal.sub)
        if wait_seconds > 0 or out["state"] == "done":
            out["run"] = await service.wait(out["run_id"], min(wait_seconds, MAX_WAIT_S))
            out["state"] = out["run"]["state"]
            service.with_busy(out, out["run"])     # still waiting for the host: say who has it
        if out["state"] in ("done", "failed"):
            response.status_code = 200
        else:
            out["next"] = service.next_step(out["run_id"], out["state"])
        return out

    @api.get("/runs")
    async def runs(state: Literal["queued", "running", "done", "failed"] | None = None,
                   limit: int = Query(default=20, ge=1, le=200),
                   offset: int = Query(default=0, ge=0)):
        return await service.runs(state=state, limit=limit, offset=offset)

    @api.get("/runs/{run_id}")
    async def run_status(run_id: int):
        return await service.status(run_id)

    @api.get("/runs/{run_id}/divergence")
    async def run_divergence(run_id: int):
        return await service.divergence(run_id)

    @api.get("/drift")
    async def drift(model: str | None = Query(default=None, max_length=200),
                    topic: str | None = Query(default=None, max_length=120),
                    intent: str | None = Query(default=None, max_length=20),
                    limit: int = Query(default=100, ge=1, le=1000)):
        return await service.model_drift(model=model, topic=topic, intent=intent, limit=limit)

    @api.get("/models")
    async def models():
        """The lineup as configured, checked against what the endpoints have: who would
        contribute, who would synthesize, what is refused and why, how the contributors
        fit the VRAM budget, and what the host has in memory right now.
        Read-only: it lists, it does not load or run any model."""
        cfg = config()
        defaults = await directory.defaults(force=True)
        lineup = await directory.lineup()
        available, problems = await directory.available()
        choice = planner.choose(
            available, contributors=defaults.contributors, synthesis=defaults.synthesis,
            max_model_gb=lineup.max_model_gb, allow_large=lineup.may_be_large,
            card_gb=lineup.gpu_card_gb, card_for=lineup.gpu_card_for,
            overhead=cfg.vram_overhead, unknown_gb=cfg.unknown_model_gb)
        the_plan = planner.plan(
            choice.contributors, budget_gb=lineup.vram_budget_gb, overhead=cfg.vram_overhead,
            unknown_gb=cfg.unknown_model_gb, allow_over_budget=cfg.allow_over_budget,
            large_ok=lineup.may_be_large, sequential=cfg.contributors_one_at_a_time)
        resident: dict[str, Any] = {}
        for endpoint in lineup.endpoints:
            try:
                held = await state["models"].resident(endpoint, cfg.probe_timeout_s)
                resident[endpoint["name"]] = {
                    "models": held, "resident_gb": round(sum(held.values()), 2),
                    "gpu_total_gb": lineup.gpu_total_for(endpoint["name"])}
            except ModelError as exc:
                resident[endpoint["name"]] = {"error": str(exc)}
        return {
            "endpoints": [e["name"] for e in lineup.endpoints],
            "reachable": directory.access, "problems": problems + directory.lineup_problems,
            "configured": not directory.lineup_problems,
            "defaults": {"contributors_source": defaults.contributors_source,
                         "synthesis_source": defaults.synthesis_source, "count": defaults.count,
                         "missing": defaults.missing, "why": defaults.reasons},
            "available": [{"model": m.name, "endpoint": m.endpoint, "size_gb": m.size_gb,
                           "family": m.family, "embedding": m.is_embedding} for m in available],
            "contributors": [m.name for m in choice.contributors],
            "synthesis": choice.synthesis.name if choice.synthesis else None,
            "embed": lineup.embed_model or None,
            "refused": [{"model": m, "reason": why} for m, why in choice.refused],
            "limits": {"vram_budget_gb": lineup.vram_budget_gb, "gpu_total_gb": lineup.gpu_total_gb,
                       "max_model_gb": lineup.max_model_gb, "keep_alive": lineup.keep_alive,
                       "max_contributors": lineup.max_contributors,
                       "exclusive_allowed": lineup.exclusive_allowed,
                       "allow_large": sorted(lineup.allow_large)},
            "resident": resident,
            "plan": the_plan.to_dict(), "notes": choice.notes,
            "warnings": [choice.synthesis_warning] if choice.synthesis_warning else [],
        }

    @api.get("/models/picker")
    async def models_picker():
        """For a model chooser: every model the endpoints have (each name once; embedding
        models left out), with only the default contributors selected and the default
        synthesis model named. Configured names no endpoint has are listed as missing.
        A model is never selected because it was found. Read-only: it loads nothing."""
        return await directory.picker(force=True)

    @api.get("/models/endpoints")
    async def models_endpoints():
        """The model pool: each endpoint, best first (priority, then the order in
        models.endpoints), whether it answers (/api/version), its version, how many models
        it has, and whether the arbiter manages it. Read-only."""
        await directory.available()
        lineup = await directory.lineup()
        managed = lineup.arbiter_endpoints
        return {"endpoints": [{**e, "arbiter": managed is None or e["name"] in managed}
                              for e in directory.endpoints()],
                "routes": {name: {"endpoint": r.endpoint.name,
                                  "fallback_from": r.preferred.name if r.preferred else None}
                           for name, r in sorted(directory.routes.items())}}

    @api.get("/models/suggest")
    async def models_suggest():
        """A lineup that could be configured, from what the endpoints have: one model per
        family, within the size cap and the VRAM budget. Advice only. Nothing uses it
        until the names are written into tectum.yaml, and this call loads nothing."""
        cfg = config()
        lineup = await directory.lineup()
        available, problems = await directory.available(force=True)
        return {
            **planner.suggest(available, max_contributors=lineup.max_contributors,
                              budget_gb=lineup.vram_budget_gb, max_model_gb=lineup.max_model_gb,
                              overhead=cfg.vram_overhead, unknown_gb=cfg.unknown_model_gb,
                              card_gb=lineup.gpu_card_gb),
            "limits": {"vram_budget_gb": lineup.vram_budget_gb, "max_model_gb": lineup.max_model_gb},
            "problems": problems,
        }

    app.include_router(api)
    build_mcp(service).mount(app)
    return app
