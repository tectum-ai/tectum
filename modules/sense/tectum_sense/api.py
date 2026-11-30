"""HTTP surface of the sense module (port 4750), built on tectum_common, plus the
UDP syslog intake that runs in the same process."""

from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager, suppress
from datetime import datetime
from typing import Any, Mapping

import httpx
from fastapi import Body, FastAPI, Query, Request
from fastapi.responses import JSONResponse
from tectum_common import Principal, create_module_app
from tectum_common.db import DB_ERRORS, make_pool, quiet_pool_logging

from .config import DEFAULTS, ConfigView, Env
from .intake import Intake
from .manifest import build_manifest
from .mcp import build_mcp
from .service import EventBatch, EventIn, HealthState, NotFound, SenseService, Severity

log = logging.getLogger("tectum.sense.api")

_MAX_BODY = 2 * 1024 * 1024
_UPKEEP_S = 10.0


def create_app(
    env: Env,
    *,
    environ: Mapping[str, str] | None = None,
    pool=None,
    http_client: httpx.AsyncClient | None = None,
    background: bool = True,
    heartbeat: bool = True,
    listen: bool = True,
) -> FastAPI:
    """Build the app. ``listen=False`` starts the workers without a UDP socket (tests feed
    the intake directly); ``background=False`` skips the upkeep loop."""
    health = HealthState()
    state: dict[str, Any] = {"pool": pool}

    async def upkeep_loop() -> None:
        while True:
            try:
                await state["service"].upkeep()
            except Exception:  # noqa: BLE001 - the loop must survive anything
                log.exception("sense upkeep failed")
            await asyncio.sleep(_UPKEEP_S if "db" not in health.degraded else 3.0)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        quiet_pool_logging()
        await state["pool"].open(wait=False)
        intake: Intake = state["intake"]
        want_udp = listen and env.syslog_port > 0
        try:
            await intake.start(env.syslog_host if want_udp else None, env.syslog_port)
        except OSError as exc:
            # Stay up and say so: the HTTP intake and the query API still work.
            log.error("cannot bind the syslog port", extra={"port": env.syslog_port,
                                                           "reason": str(exc)[:120]})
            health.set("syslog_listener", False)
            await intake.start(None)
        task = asyncio.create_task(upkeep_loop()) if background else None
        try:
            yield
        finally:
            if task is not None:
                task.cancel()
                with suppress(asyncio.CancelledError, Exception):
                    await task
            await intake.stop()   # stop receiving, store what is queued, then stop the workers
            with suppress(Exception):
                await asyncio.wait_for(state["pool"].close(), timeout=5)

    app = create_module_app(
        build_manifest(env.port, env.syslog_port, env.syslog_published),
        health=lambda: state["service"].health_body(),
        config_defaults=DEFAULTS,
        migrations_dir=env.migrations_dir,
        heartbeat=heartbeat,
        http_client=http_client,
        environ=environ,
        lifespan=lifespan,
    )
    rt = app.state.tectum
    if state["pool"] is None:
        state["pool"] = make_pool(rt.db.connect_kwargs(), name="tectum-sense",
                                   max_size=env.workers + 4)
    config = ConfigView(rt.config)
    intake = Intake(config, lambda events: state["service"].sink(events), workers=env.workers,
                    queue_max=env.queue_max, max_datagram_bytes=env.max_datagram_bytes,
                    rcvbuf_bytes=env.rcvbuf_bytes)
    service = SenseService(state["pool"], config, intake, health, rt.metrics.registry,
                           migrated=lambda: rt.db.migrated)
    state["intake"], state["service"] = intake, service
    app.state.service, app.state.intake = service, intake

    @app.middleware("http")
    async def limit_body(request: Request, call_next):
        length = request.headers.get("content-length", "0")
        if length.isdigit() and int(length) > _MAX_BODY:
            return JSONResponse({"error": "request body too large"}, status_code=413)
        return await call_next(request)

    @app.exception_handler(NotFound)
    async def on_not_found(request: Request, exc: NotFound):
        return JSONResponse({"error": "no such event"}, status_code=404)

    async def on_db_error(request: Request, exc: Exception):
        health.set("db", False, fatal=True)
        log.warning("database unavailable during request", extra={"reason": type(exc).__name__})
        return JSONResponse({"error": "database unavailable"}, status_code=503,
                            headers={"Retry-After": "5"})

    for error_type in DB_ERRORS:
        app.add_exception_handler(error_type, on_db_error)

    api = rt.router()  # every route below requires a bearer token

    @api.post("/events", status_code=201)
    async def post_events(request: Request, body: EventBatch | EventIn = Body(...)):
        """Structured intake: one event, or {"events": [...]} with up to 500."""
        principal: Principal = request.state.principal
        batch = body.events if isinstance(body, EventBatch) else [body]
        source = principal.sub if principal.lan else f"module:{principal.sub}"
        return await service.ingest(batch, source)

    @api.get("/events")
    async def get_events(
        q: str | None = Query(default=None, max_length=300, description="Words in the message."),
        minutes: float | None = Query(default=None, gt=0, le=525600),
        since: datetime | None = None,
        until: datetime | None = None,
        severity: Severity | None = None,
        min_severity: Severity | None = None,
        host: str | None = Query(default=None, max_length=255),
        subsystem: str | None = Query(default=None, max_length=40),
        limit: int = Query(default=100, ge=1, le=5000),
        before_id: int | None = Query(default=None, ge=1),
        raw: bool = False,
    ):
        return await service.search(
            minutes=minutes, since=since, until=until, severity=severity,
            min_severity=min_severity, host=host, subsystem=subsystem, q=q, limit=limit,
            before_id=before_id, with_raw=raw)

    @api.get("/events/alerts")
    async def get_alerts(minutes: float | None = Query(default=1440, gt=0, le=525600),
                         min_severity: Severity = "high",
                         limit: int = Query(default=50, ge=1, le=500)):
        """Recent high and critical events."""
        return await service.recent_alerts(minutes=minutes, min_severity=min_severity, limit=limit)

    @api.get("/events/stats")
    async def get_stats(minutes: float | None = Query(default=None, gt=0, le=525600),
                        since: datetime | None = None, until: datetime | None = None,
                        host: str | None = Query(default=None, max_length=255)):
        return await service.stats(minutes=minutes, since=since, until=until, host=host)

    @api.get("/events/{event_id}")
    async def get_event(event_id: int):
        return await service.get(event_id)

    app.include_router(api)
    build_mcp(service).mount(app)
    return app
