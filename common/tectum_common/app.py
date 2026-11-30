"""create_module_app: everything the contract asks of a module, in one call.

    manifest = Manifest(name="fetch", version="0.1.0", port=4730, schema="tectum_fetch")
    app = create_module_app(manifest, health=my_health, config_defaults={...},
                            migrations_dir="/app/migrations")
    rt = app.state.tectum
    api = rt.router()                 # every route on it requires a bearer token
    @api.get("/things")
    async def things(): ...
    app.include_router(api)

Gives: GET /health, /metrics, /manifest (no auth), bearer auth for the rest
(none on an open LAN, see docs/LAN.md), the edge-header guard, a call record for
each direct LAN call, registry heartbeat with capped backoff (listing the module's
endpoints), config from core with env overrides, migrations at boot, JSON logs.
The app starts and keeps serving when core or the database is unreachable.
"""

from __future__ import annotations

import contextlib
import dataclasses
import logging
import time
from collections.abc import Callable
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from starlette.routing import Mount

from .lan import EdgeHeaderGuard
from .manifest import MAX_ENDPOINTS, Manifest
from .runtime import ModuleRuntime

log = logging.getLogger("tectum.lan")
# Routes that say what a module is rather than do anything: not worth an endpoint entry.
_CONTRACT_ROUTES = {"/health", "/metrics", "/manifest"}

__all__ = ["ModuleRuntime", "create_module_app", "serve"]


def create_module_app(
    manifest: Manifest,
    *,
    lifespan: Callable[[FastAPI], contextlib.AbstractAsyncContextManager[Any]] | None = None,
    public_metrics: bool = True,
    **runtime_kwargs: Any,
) -> FastAPI:
    """Build the FastAPI app for a module. Keyword arguments are ModuleRuntime's.

    `public_metrics=False` leaves /metrics out so a module whose port is published
    beyond the compose network (the gateway) can serve it behind its own auth.
    """
    runtime = ModuleRuntime(manifest, **runtime_kwargs)

    @contextlib.asynccontextmanager
    async def _lifespan(app: FastAPI):
        # Every route is registered by now: list them for discovery (core /registry),
        # after any the module declared itself (a syslog port, say).
        declared = [dict(e) for e in runtime.manifest.endpoints]
        merged = declared + [e for e in route_endpoints(app) if e not in declared]
        runtime.manifest = dataclasses.replace(runtime.manifest, endpoints=merged[:MAX_ENDPOINTS])
        await runtime.start()
        try:
            if lifespan is not None:
                async with lifespan(app):
                    yield
            else:
                yield
        finally:
            await runtime.stop()

    app = FastAPI(
        title=f"tectum-{manifest.name}",
        version=manifest.version,
        lifespan=_lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.state.tectum = runtime
    runtime.metrics.install(app)

    @app.middleware("http")
    async def _lan_calls(request: Request, call_next):
        started = time.monotonic()
        response = await call_next(request)
        principal = getattr(request.state, "principal", None)
        if principal is not None and getattr(principal, "lan", False):
            _record_lan_call(runtime, request, principal.sub, response.status_code,
                             (time.monotonic() - started) * 1000)
        return response

    # Outermost: a request that came through Cloudflare never reaches a route.
    app.add_middleware(EdgeHeaderGuard)

    @app.get("/health")
    async def _health() -> JSONResponse:
        # 200 when ok (degraded or not); 503 only when the module cannot do its job.
        body = await runtime.health()
        return JSONResponse(body, status_code=200 if body["ok"] else 503)

    if public_metrics:

        @app.get("/metrics")
        async def _metrics():
            return runtime.metrics.render()

    @app.get("/manifest")
    async def _manifest() -> dict[str, Any]:
        return manifest.to_dict()

    return app


def route_endpoints(app: FastAPI) -> list[dict[str, Any]]:
    """[{"method": "GET", "path": "/memory/{id}"}, ...] for the app's own routes."""
    out: list[dict[str, Any]] = []

    def walk(routes: Any, prefix: str) -> None:
        for route in routes:
            nested = getattr(route, "original_router", None)   # FastAPI's included router
            if nested is not None:
                context = getattr(route, "include_context", None)
                walk(nested.routes, prefix + (getattr(context, "prefix", "") or ""))
                continue
            path = getattr(route, "path", None)
            if not path or isinstance(route, Mount) or path in _CONTRACT_ROUTES:
                continue
            for method in sorted((getattr(route, "methods", None) or {"ANY"}) - {"HEAD"}):
                entry = {"method": method, "path": prefix + path}
                if entry not in out:
                    out.append(entry)

    walk(app.routes, "")
    return out[:MAX_ENDPOINTS]


def _record_lan_call(runtime: ModuleRuntime, request: Request, caller: str, status: int,
                     latency_ms: float) -> None:
    tools = getattr(request.state, "tectum_tools", None)
    route = request.scope.get("route")
    path = getattr(route, "path", None) or request.url.path
    source = request.client.host if request.client else None
    if tools:      # an MCP tools/call: one record per tool called
        for tool, ok in tools:
            runtime.record_lan_call(caller=caller, tool=tool, ok=ok, latency_ms=latency_ms,
                                    error_kind=None if ok else "tool_error")
    elif not path.endswith("/mcp"):   # MCP initialize, tools/list and pings are not calls
        ok = status < 400
        runtime.record_lan_call(caller=caller, tool=f"{request.method} {path}", ok=ok,
                                latency_ms=latency_ms, error_kind=None if ok else f"http_{status}")
    log.info("lan call", extra={"caller": caller, "source": source, "method": request.method,
                                "route": path, "status": status, "tools": [t for t, _ in tools or ()]})


def serve(app: Any, port: int, host: str = "0.0.0.0",  # noqa: S104 - container network
          *, extra: list[tuple[Any, int]] | None = None) -> None:
    """Run under uvicorn with a graceful stop inside the contract's 10 s.

    `extra` adds more listeners in the same process and event loop, as (asgi_app, port):
    the gateway's edge listener. They run without a lifespan (the main app's runs the
    shared state) and stop when the main one does."""
    import asyncio

    import uvicorn

    def config(asgi: Any, listen_port: int, lifespan: str) -> uvicorn.Config:
        return uvicorn.Config(asgi, host=host, port=listen_port, log_config=None, access_log=False,
                              timeout_graceful_shutdown=8, lifespan=lifespan)

    if not extra:
        uvicorn.Server(config(app, port, "auto")).run()
        return

    class _Quiet(uvicorn.Server):
        @contextlib.contextmanager
        def capture_signals(self):   # the main server owns SIGTERM/SIGINT
            yield

    others = [_Quiet(config(asgi, p, "off")) for asgi, p in extra]

    class _Main(uvicorn.Server):
        def handle_exit(self, sig, frame) -> None:
            for other in others:
                other.should_exit = True
            super().handle_exit(sig, frame)

    main = _Main(config(app, port, "auto"))

    async def run_all() -> None:
        tasks = [asyncio.create_task(s.serve()) for s in others]
        try:
            await main.serve()
        finally:
            for other in others:
                other.should_exit = True
            await asyncio.gather(*tasks, return_exceptions=True)

    asyncio.run(run_all())
