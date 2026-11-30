"""HTTP surface of the fetch module (port 4730), built on tectum_common.

tectum_common supplies /health, /metrics, /manifest, bearer auth, the registry
heartbeat, config from core and JSON logs. This file adds the module's routes.
"""

from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager, suppress
from typing import Any, Mapping

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from tectum_common import create_module_app

from .config import DEFAULTS, ConfigView, Env
from tectum_common.arbiter import ArbiterClient, LeaseKeeper
from tectum_common.db import DB_ERRORS, make_pool, quiet_pool_logging
from .intent import IntentOptimizer
from .labels import BIAS_LABELS
from .manifest import build_manifest
from .mcp import build_mcp
from .service import FetchMetrics, FetchRequest, FetchService, HealthState, NotFound

log = logging.getLogger("tectum.fetch.api")

_DB_CHECK_S = 10.0
_MAX_BODY = 256 * 1024


def create_app(
    env: Env,
    *,
    environ: Mapping[str, str] | None = None,
    pool=None,
    http_client: httpx.AsyncClient | None = None,
    model_transport: httpx.AsyncBaseTransport | None = None,
    background: bool = True,
    heartbeat: bool = True,
) -> FastAPI:
    """Build the app. ``background=False`` skips the database loop (tests drive it by
    hand); ``http_client`` replaces the client used to reach core (tests)."""
    health = HealthState()
    state: dict[str, Any] = {"pool": pool}

    def health_body() -> dict[str, Any]:
        service: FetchService = state["service"]
        service.note_model_state()
        health.set("config", service.config.error is None)
        labels = BIAS_LABELS.resolve(service.config().bias_labels, service.config().lean_map)
        health.set("bias_labels", labels.error is None)
        body = health.body()
        if labels.error:
            body["problems"] = {"bias_labels": labels.error}
        return body

    async def db_loop() -> None:
        service: FetchService = state["service"]
        while True:
            healthy = await service.check_db()
            await asyncio.sleep(_DB_CHECK_S if healthy else 3.0)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        quiet_pool_logging()
        pool = state["pool"]
        await pool.open(wait=False)  # returns at once; the pool keeps trying if the db is down
        task = asyncio.create_task(db_loop()) if background else None
        try:
            yield
        finally:
            if task is not None:
                task.cancel()
                with suppress(asyncio.CancelledError, Exception):
                    await task
            with suppress(Exception):
                await asyncio.wait_for(pool.close(), timeout=5)

    app = create_module_app(
        build_manifest(env.port),
        health=health_body,
        config_defaults=DEFAULTS,
        migrations_dir=env.migrations_dir,  # applied at boot by tectum_common, as our own role
        heartbeat=heartbeat,
        http_client=http_client,
        environ=environ,
        lifespan=lifespan,
    )
    rt = app.state.tectum
    if state["pool"] is None:
        state["pool"] = make_pool(rt.db.connect_kwargs(), name="tectum-fetch")
    pool = state["pool"]
    config = ConfigView(rt.config)
    keeper = LeaseKeeper(ArbiterClient(rt), purpose="classifying a query for fetch",
                         priority="interactive") if heartbeat else None
    optimizer = IntentOptimizer(config, transport=model_transport, api_key=env.model_api_key,
                                keeper=keeper)
    service = FetchService(
        pool, config, optimizer, health, FetchMetrics(rt.metrics.registry),
        migrated=lambda: rt.db.migrated,
    )
    state["service"] = service
    app.state.service = service

    @app.middleware("http")
    async def limit_body(request: Request, call_next):
        length = request.headers.get("content-length", "0")
        if length.isdigit() and int(length) > _MAX_BODY:
            return JSONResponse({"error": "request body too large"}, status_code=413)
        return await call_next(request)

    @app.exception_handler(NotFound)
    async def on_not_found(request: Request, exc: NotFound):
        return JSONResponse({"error": "no such fetch request"}, status_code=404)

    async def on_db_error(request: Request, exc: Exception):
        health.set("db", False, fatal=True)
        log.warning("database unavailable during request", extra={"reason": type(exc).__name__})
        return JSONResponse(
            {"error": "database unavailable"}, status_code=503, headers={"Retry-After": "5"}
        )

    for error_type in DB_ERRORS:
        app.add_exception_handler(error_type, on_db_error)

    api = rt.router()  # every route below requires a bearer token

    @api.post("/classify")
    async def classify(req: FetchRequest):
        return (await service.classify(req)).model_dump()

    @api.post("/fetch", status_code=202)
    async def submit(req: FetchRequest):
        return await service.submit(req)

    @api.get("/fetch/{request_id}")
    async def status(request_id: int):
        return await service.status(request_id)

    @api.get("/fetch/{request_id}/context")
    async def context(request_id: int):
        return await service.context(request_id)

    @api.get("/fetch/{request_id}/documents")
    async def documents(request_id: int):
        return await service.documents(request_id)

    app.include_router(api)
    build_mcp(service).mount(app)  # POST /mcp: fetch_sources, fetch_status
    return app
