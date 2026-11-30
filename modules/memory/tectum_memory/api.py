"""HTTP surface of the memory module (port 4740), built on tectum_common."""

from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager, suppress
from typing import Any, Mapping

import httpx
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse, Response
from tectum_common import create_module_app

from .config import DEFAULTS, ConfigView, Env
from tectum_common.arbiter import ArbiterClient, LeaseKeeper
from tectum_common.db import DB_ERRORS, make_pool, quiet_pool_logging
from .embed import Embedder
from .manifest import build_manifest
from .mcp import build_mcp
from .service import (
    HealthState,
    Intent,
    MemoryMetrics,
    MemoryService,
    NotFound,
    RecallRequest,
    StoreRequest,
)

log = logging.getLogger("tectum.memory.api")

_MAX_BODY = 1024 * 1024


def create_app(
    env: Env,
    *,
    environ: Mapping[str, str] | None = None,
    pool=None,
    http_client: httpx.AsyncClient | None = None,
    embed_transport: httpx.AsyncBaseTransport | None = None,
    background: bool = True,
    heartbeat: bool = True,
) -> FastAPI:
    """Build the app. ``background=False`` skips the upkeep loop (tests call
    ``service.upkeep()`` themselves)."""
    health = HealthState()
    state: dict[str, Any] = {"pool": pool}

    async def upkeep_loop() -> None:
        service: MemoryService = state["service"]
        while True:
            try:
                await service.upkeep()
            except Exception:  # noqa: BLE001 - the loop must survive anything
                log.exception("memory upkeep failed")
            healthy = "db" not in health.degraded
            await asyncio.sleep(service.config().embed_poll_s if healthy else 3.0)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        quiet_pool_logging()
        pool = state["pool"]
        await pool.open(wait=False)  # returns at once; the pool keeps trying if the db is down
        task = asyncio.create_task(upkeep_loop()) if background else None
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
        health=lambda: state["service"].health_body(),
        config_defaults=DEFAULTS,
        migrations_dir=env.migrations_dir,  # applied at boot by tectum_common, as our own role
        heartbeat=heartbeat,
        http_client=http_client,
        environ=environ,
        lifespan=lifespan,
    )
    rt = app.state.tectum
    if state["pool"] is None:
        state["pool"] = make_pool(rt.db.connect_kwargs(), name="tectum-memory")
    pool = state["pool"]
    config = ConfigView(rt.config)
    keeper = LeaseKeeper(ArbiterClient(rt), purpose="embedding text for memory (store and recall)",
                         priority="interactive") if heartbeat else None
    embedder = Embedder(config, transport=embed_transport, api_key=env.embed_api_key, keeper=keeper,
                        models=(lambda: rt.core_config("models")) if heartbeat else None)
    service = MemoryService(
        pool, config, embedder, health, MemoryMetrics(rt.metrics.registry),
        worker_id=f"memory-{rt.instance}", migrated=lambda: rt.db.migrated,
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
        return JSONResponse({"error": "no such memory entry"}, status_code=404)

    async def on_db_error(request: Request, exc: Exception):
        health.set("db", False, fatal=True)
        log.warning("database unavailable during request", extra={"reason": type(exc).__name__})
        return JSONResponse(
            {"error": "database unavailable"}, status_code=503, headers={"Retry-After": "5"}
        )

    for error_type in DB_ERRORS:
        app.add_exception_handler(error_type, on_db_error)

    api = rt.router()  # every route below requires a bearer token

    @api.post("/memory", status_code=201)
    async def store_entry(req: StoreRequest, response: Response):
        result = await service.store(req)
        if not result["stored"]:
            response.status_code = 200
        return result

    @api.post("/memory/recall")
    async def recall(req: RecallRequest):
        return await service.recall(req)

    @api.get("/memory")
    async def browse(
        q: str | None = Query(default=None, max_length=500,
                              description="Search words; omit to list newest first."),
        intent: Intent | None = None,
        fetch_request_id: int | None = Query(default=None, ge=1),
        include_expired: bool = False,
        limit: int = Query(default=20, ge=1, le=200),
        offset: int = Query(default=0, ge=0),
    ):
        return await service.browse(
            q=q, intent=intent, fetch_request_id=fetch_request_id,
            include_expired=include_expired, limit=limit, offset=offset,
        )

    @api.get("/memory/{entry_id}")
    async def get_entry(entry_id: int):
        return await service.get(entry_id)

    @api.delete("/memory/{entry_id}")
    async def delete_entry(entry_id: int):
        result = await service.forget([entry_id])
        if not result["deleted"]:
            raise NotFound(entry_id)
        return result

    @api.delete("/memory")
    async def delete_matching(
        intent: Intent | None = None,
        older_than_days: float | None = Query(default=None, ge=0),
        expired: bool = False,
    ):
        """Bulk delete. At least one filter is required: there is no "delete everything"."""
        if intent is None and older_than_days is None and not expired:
            raise HTTPException(400, "give at least one of: intent, older_than_days, expired")
        return await service.forget_where(
            intent=intent, older_than_days=older_than_days, expired=expired
        )

    app.include_router(api)
    build_mcp(service).mount(app)  # POST /mcp: memory_store, memory_recall, memory_forget
    return app
