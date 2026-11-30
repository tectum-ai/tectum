"""HTTP surface of the arbiter (port 4770), built on tectum_common.

    GET    /state               the host as it is: cards, models, holders, queue
    POST   /lease               ask for the host: 200 granted, or 202 busy (queued)
    POST   /lease/{id}/renew    keep a lease or a place in the queue
    DELETE /lease/{id}          give the host back

Every route takes a module token addressed to `arbiter`; who asks is the token's
subject. The module keeps no database: it starts and works with core down, and with
any of its probes missing (see /health).
"""

from __future__ import annotations

import asyncio
import logging
import time
from contextlib import asynccontextmanager, suppress
from typing import Any, Callable, Mapping

import httpx
from fastapi import Body, Depends, FastAPI
from fastapi.responses import JSONResponse
from tectum_common import Principal, create_module_app

from .config import DEFAULTS, ConfigView, Env
from .engine import Arbiter, LeaseError
from .manifest import build_manifest
from .mcp import build_mcp
from .probes import Host, Runner, run_command

log = logging.getLogger("tectum.arbiter.api")

_MODELS_TTL_S = 30.0


class Service:
    """One arbiter, one lock: looks at the host and decisions never interleave."""

    def __init__(self, arbiter: Arbiter, host: Host, config: ConfigView) -> None:
        self.arbiter = arbiter
        self.host = host
        self.config = config
        self._lock = asyncio.Lock()

    def _aim(self) -> None:
        """Follow the configuration: which model server, which image service, which program."""
        cfg = self.config()
        self.host.ollama_url = cfg.ollama_url()
        self.host.comfy_url = cfg.comfyui.url.rstrip("/")
        self.host.nvidia_smi = cfg.nvidia_smi
        self.host.timeout_s = cfg.probe_timeout_s
        self.host.comfy_match = cfg.comfyui.process_match.lower()
        self.host.control_socket = cfg.comfyui.control_socket.strip()
        self.host.agent_url = cfg.host_agent_url.strip().rstrip("/")

    async def tick(self) -> None:
        async with self._lock:
            self._aim()
            await self.arbiter.tick()

    async def state(self) -> dict[str, Any]:
        async with self._lock:
            self._aim()
            if time.time() - self.arbiter.snap.at > 1.0:     # a fresh look, at most once a second
                await self.arbiter.tick()
            return self.arbiter.state()

    async def request(self, identity: str, body: Mapping[str, Any]) -> tuple[int, dict[str, Any]]:
        async with self._lock:
            self._aim()
            return await self.arbiter.request(identity, body)

    async def renew(self, lease_id: str, identity: str) -> tuple[int, dict[str, Any]]:
        async with self._lock:
            self._aim()
            return await self.arbiter.renew(lease_id, identity)

    async def release(self, lease_id: str, identity: str) -> dict[str, Any]:
        async with self._lock:
            self._aim()
            return await self.arbiter.release(lease_id, identity)


def create_app(
    env: Env,
    *,
    environ: Mapping[str, str] | None = None,
    http_client: httpx.AsyncClient | None = None,
    probe_transport: httpx.AsyncBaseTransport | None = None,
    runner: Runner = run_command,
    background: bool = True,
    heartbeat: bool = True,
    clock: Callable[[], float] = time.time,
) -> FastAPI:
    state: dict[str, Any] = {"models": {}, "models_at": -1e9}

    def health_body() -> dict[str, Any]:
        arbiter: Arbiter = state["arbiter"]
        degraded = arbiter.degraded()
        if state["config"].error is not None:
            degraded.append("config")
        # Never 503: with every probe gone the arbiter still keeps the queue in order.
        return {"ok": True, "degraded": sorted(set(degraded)), "leases": len(arbiter.granted()),
                "waiting": len(arbiter.queue()), "comfyui_paused": arbiter.paused is not None,
                "comfyui_state": arbiter._image_state() if arbiter.snap.comfy is not None else None,
                "split_models": [r.name for r in arbiter.splits()]}

    async def refresh_models(rt: Any) -> None:
        """The shared models section (host size, client profiles), from core. When core
        cannot be asked the last copy is kept."""
        if time.monotonic() - state["models_at"] < _MODELS_TTL_S:
            return
        state["models_at"] = time.monotonic()
        with suppress(Exception):
            state["models"] = await rt.core_config("models")

    async def loop() -> None:
        while True:
            try:
                await refresh_models(app.state.tectum)
                await state["service"].tick()
            except Exception:  # noqa: BLE001 - the loop must survive anything
                log.exception("arbiter pass failed")
            await asyncio.sleep(state["config"]().poll_s)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        task = asyncio.create_task(loop()) if background else None
        try:
            yield
        finally:
            if task is not None:
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task
            await state["probe_http"].aclose()

    app = create_module_app(
        build_manifest(env.port), health=health_body, config_defaults=DEFAULTS, lifespan=lifespan,
        http_client=http_client, heartbeat=heartbeat, environ=environ,
    )
    rt = app.state.tectum
    config = state["config"] = ConfigView(rt.config)
    state["probe_http"] = httpx.AsyncClient(transport=probe_transport, trust_env=False)
    cfg = config()
    host = Host(state["probe_http"], ollama_url=cfg.ollama_url(), comfy_url=cfg.comfyui.url,
                nvidia_smi=cfg.nvidia_smi, timeout_s=cfg.probe_timeout_s, runner=runner, clock=clock,
                comfy_match=cfg.comfyui.process_match, control_socket=cfg.comfyui.control_socket.strip(),
                agent_url=cfg.host_agent_url.strip())
    arbiter = state["arbiter"] = Arbiter(
        config, host, models=lambda: {**state["models"], **config().models}, clock=clock,
        state_file=env.state_file or None)
    service = state["service"] = Service(arbiter, host, config)
    app.state.service, app.state.arbiter = service, arbiter

    @app.exception_handler(LeaseError)
    async def on_lease_error(request, exc: LeaseError):
        body: dict[str, Any] = {"error": exc.message}
        if exc.refused:
            body["refused"] = exc.refused
        return JSONResponse(body, status_code=exc.status)

    api = rt.router()  # every route below requires a bearer token

    @api.get("/state")
    async def get_state():
        return await service.state()

    @api.post("/lease")
    async def post_lease(body: dict[str, Any] = Body(...), principal: Principal = Depends(rt.auth)):
        status, reply = await service.request(principal.sub, body)
        return JSONResponse(reply, status_code=status)

    @api.post("/lease/{lease_id}/renew")
    async def renew_lease(lease_id: str, principal: Principal = Depends(rt.auth)):
        status, reply = await service.renew(lease_id, principal.sub)
        return JSONResponse(reply, status_code=status)

    @api.delete("/lease/{lease_id}")
    async def delete_lease(lease_id: str, principal: Principal = Depends(rt.auth)):
        return await service.release(lease_id, principal.sub)

    app.include_router(api)
    build_mcp(service).mount(app)
    return app
