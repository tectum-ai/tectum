"""ModuleRuntime: the parts of a module that are not HTTP.

Auth, metrics, config, tokens, the heartbeat and migrations. `create_module_app`
wraps one in a FastAPI app; `run_worker` runs one for a process with no port.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import logging
import os
import socket
import time
from collections.abc import AsyncIterator, Callable, Mapping
from pathlib import Path
from typing import Any

import httpx
from fastapi import APIRouter, Depends

from .auth import Authenticator
from .calllog import CallLogBuffer
from .config import ModuleConfig
from .coreclient import DEFAULT_TIMEOUT, HEARTBEAT_INTERVAL_S, Heartbeater, TokenSource
from .db import ModuleDatabase
from .healthcheck import DEFAULT_FILE as DEFAULT_HEARTBEAT_FILE
from .jsonlog import setup_logging
from .lan import lan_mode
from .manifest import Manifest
from .metrics import Metrics
from .settings import require_env
from .siteconfig import require_secret

log = logging.getLogger("tectum.runtime")

DEFAULT_CORE_URL = "http://core:4700"
HEARTBEAT_FILE_INTERVAL_S = 10.0
AUTO = "auto"


class ModuleRuntime:
    def __init__(
        self,
        manifest: Manifest,
        *,
        health: Callable[[], Any] | None = None,
        config_defaults: Mapping[str, Any] | None = None,
        secret: str | None = None,
        admin_key: str | None = None,
        core_url: str | None = None,
        heartbeat: bool = True,
        heartbeat_interval_s: float = HEARTBEAT_INTERVAL_S,
        instance: str | None = None,
        advertise_url: str | None = AUTO,
        migrations_dir: str | Path | None = None,
        heartbeat_file: str | Path | None = None,
        http_client: httpx.AsyncClient | None = None,
        environ: Mapping[str, str] | None = None,
        configure_logging: bool = True,
    ):
        """Raises MissingSetting (naming the variable) when TECTUM_MODULE_SECRET is absent.

        `health` returns {"ok": bool, "degraded": [...]} (sync or async); extra keys pass through.
        `advertise_url=None` registers a portless worker. `migrations_dir` makes the
        runtime apply the module's migrations at start (retrying until the database is there).
        `heartbeat_file` is kept fresh while the process is alive and `ok`; a portless
        worker's container healthcheck tests it (`python -m tectum_common.healthcheck`).
        `http_client` is for tests (an httpx.MockTransport client); it is not closed here.
        """
        env = os.environ if environ is None else environ
        if configure_logging:
            setup_logging(manifest.name, env.get("TECTUM_LOG_LEVEL") or "INFO")
        if secret is None:
            secret = require_secret("TECTUM_MODULE_SECRET", env)
        self.manifest = manifest
        self.core_url = (core_url or env.get("CORE_URL") or DEFAULT_CORE_URL).rstrip("/")
        self.instance = instance or env.get("TECTUM_INSTANCE") or socket.gethostname()
        if advertise_url == AUTO:
            advertise_url = env.get("TECTUM_ADVERTISE_URL") or (
                f"http://{manifest.name}:{manifest.port}" if manifest.port else None
            )
        self.advertise_url = advertise_url
        # TECTUM_LAN=open: this module's port answers anyone on the LAN (docs/LAN.md).
        self.lan_mode = lan_mode(env)
        self.lan_open = self.lan_mode == "open"
        self.auth = Authenticator(secret, manifest.name, admin_key=admin_key, lan_open=self.lan_open)
        # Calls that reach this module directly on the open LAN listener go to core's call
        # log (target = this module); calls through the gateway are logged by the gateway.
        self.calls = CallLogBuffer(self._post_calls)
        self.metrics = Metrics(manifest.name)
        self.config = ModuleConfig(manifest.name, config_defaults, env)
        self.db: ModuleDatabase | None = None
        if migrations_dir is not None:
            self.db = ModuleDatabase(
                manifest.name, secret, migrations_dir=migrations_dir, environ=env
            )
        self.heartbeat_file = Path(heartbeat_file) if heartbeat_file else None
        self.http: httpx.AsyncClient | None = None
        self.tokens: TokenSource | None = None
        self.heartbeater: Heartbeater | None = None
        self._secret = secret
        self._health_fn = health
        self._heartbeat = heartbeat
        self._interval = heartbeat_interval_s
        self._given_client = http_client
        self._tasks: list[asyncio.Task[Any]] = []
        self._heartbeat_file_warned = False

    # -- what modules use ----------------------------------------------------------

    def router(self, **kwargs: Any) -> APIRouter:
        """An APIRouter whose routes all require a valid bearer token."""
        deps = list(kwargs.pop("dependencies", [])) + [Depends(self.auth)]
        return APIRouter(dependencies=deps, **kwargs)

    async def token_for(self, audience: str) -> str:
        """A core-issued token for calling `audience`. Raises if core is unreachable
        and no cached token is still valid."""
        if self.tokens is None:
            raise RuntimeError("module runtime is not started")
        return await self.tokens.get(audience)

    async def core_config(self, section: str) -> dict[str, Any]:
        """Another section of tectum.yaml (e.g. "models"), endpoints resolved. Raises on failure."""
        if self.http is None:
            raise RuntimeError("module runtime is not started")
        token = await self.token_for("core")
        resp = await self.http.get(
            f"{self.core_url}/config/{section}", headers={"Authorization": f"Bearer {token}"}
        )
        resp.raise_for_status()
        return resp.json()["config"]

    async def health(self, include_core: bool = True) -> dict[str, Any]:
        out = await _call_health(self._health_fn)
        degraded = set(out["degraded"])
        hb = self.heartbeater
        if include_core and hb is not None and not hb.core_reachable:
            degraded.add("core")
        if self.db is not None and not self.db.migrated:
            degraded.add("db")
        if self.config.problem is not None:
            # Core could not serve this module's config (an unreadable tectum.yaml, say):
            # it runs on defaults, or on the last copy, and says so.
            degraded.add("config")
            out.setdefault("config_problem", self.config.problem)
        out["degraded"] = sorted(degraded)
        out["version"] = self.manifest.version
        return out

    # -- lifecycle -----------------------------------------------------------------

    async def start(self) -> None:
        self.http = self._given_client or httpx.AsyncClient(timeout=DEFAULT_TIMEOUT)
        self.tokens = TokenSource(self.http, self.core_url, self._secret)
        if self._heartbeat:
            self.heartbeater = Heartbeater(
                self.http,
                self.core_url,
                self.tokens,
                self.manifest,
                # A heartbeat that arrives proves core is reachable; do not report otherwise.
                lambda: self.health(include_core=False),
                instance=self.instance,
                url=self.advertise_url,
                interval_s=self._interval,
                on_core_up=self._on_core_up,
            )
            self._tasks.append(
                asyncio.create_task(self.heartbeater.run(), name="tectum-heartbeat")
            )
            if self.lan_open:
                self._tasks.append(asyncio.create_task(self.calls.run(), name="tectum-calllog"))
        if self.db is not None and not self.db.migrated:
            self._tasks.append(
                asyncio.create_task(self.db.run_until_migrated(), name="tectum-migrations")
            )
        if self.heartbeat_file is not None:
            await self._touch_heartbeat_file()
            self._tasks.append(
                asyncio.create_task(self._heartbeat_file_loop(), name="tectum-heartbeat-file")
            )
        log.info(
            "module started",
            extra={"version": self.manifest.version, "port": self.manifest.port},
        )

    async def stop(self) -> None:
        for task in self._tasks:
            task.cancel()
        for task in self._tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        self._tasks.clear()
        if self.lan_open and self._heartbeat and len(self.calls):
            await self.calls.drain()
        if self.http is not None and self._given_client is None:
            await self.http.aclose()
        log.info("module stopped")

    async def _touch_heartbeat_file(self) -> None:
        """Refresh the file unless the module reports ok: false (the analogue of a 503).
        Being degraded, or core being unreachable, does not stop it."""
        try:
            if not (await self.health(include_core=False))["ok"]:
                return
            self.heartbeat_file.write_text(f"{time.time():.0f}\n")
        except OSError as exc:
            if not self._heartbeat_file_warned:
                self._heartbeat_file_warned = True
                log.warning(
                    "cannot write heartbeat file",
                    extra={"path": str(self.heartbeat_file), "error": type(exc).__name__},
                )

    async def _heartbeat_file_loop(self) -> None:
        while True:
            await asyncio.sleep(HEARTBEAT_FILE_INTERVAL_S)
            await self._touch_heartbeat_file()

    def record_lan_call(self, *, caller: str, tool: str, ok: bool, latency_ms: float,
                        error_kind: str | None = None) -> None:
        self.calls.record(caller=caller, target=self.manifest.name, tool=tool, ok=ok,
                          latency_ms=latency_ms, error_kind=error_kind)

    async def _post_calls(self, batch: list[dict[str, Any]]) -> None:
        if self.http is None or self.tokens is None:
            raise RuntimeError("module runtime is not started")
        token = await self.tokens.get("core")
        resp = await self.http.post(f"{self.core_url}/call-log", json={"entries": batch},
                                    headers={"Authorization": f"Bearer {token}"})
        if resp.status_code == 401:
            self.tokens.invalidate("core")
        resp.raise_for_status()

    async def _on_core_up(self) -> None:
        token = await self.tokens.get("core")
        if await self.config.refresh(self.http, self.core_url, token):
            log.info("config updated from core")


async def _call_health(fn: Callable[[], Any] | None) -> dict[str, Any]:
    if fn is None:
        return {"ok": True, "degraded": []}
    try:
        result = fn()
        if inspect.isawaitable(result):
            result = await result
        if not isinstance(result, dict):
            raise TypeError("health function must return a dict")
    except Exception as exc:  # noqa: BLE001 - /health itself must not fail
        log.warning("health check raised", extra={"error": type(exc).__name__})
        return {"ok": False, "degraded": ["health_check_error"]}
    out = dict(result)
    out["ok"] = bool(out.get("ok", True))
    out["degraded"] = sorted({str(d) for d in out.get("degraded") or []})
    return out


@contextlib.asynccontextmanager
async def run_worker(manifest: Manifest, **kwargs: Any) -> AsyncIterator[ModuleRuntime]:
    """Runtime for a process with no port (a queue worker): heartbeat with `url: null`,
    config, tokens and migrations, but no HTTP server. Keeps a heartbeat file fresh
    (TECTUM_HEARTBEAT_FILE, default /tmp/tectum-heartbeat) for the container healthcheck:

        healthcheck:
          test: ["CMD", "python", "-m", "tectum_common.healthcheck"]

        async with run_worker(MANIFEST, health=health) as rt:
            await work_forever(rt)
    """
    kwargs.setdefault("advertise_url", None)
    env = kwargs.get("environ")
    env = os.environ if env is None else env
    kwargs.setdefault("heartbeat_file", env.get("TECTUM_HEARTBEAT_FILE") or DEFAULT_HEARTBEAT_FILE)
    runtime = ModuleRuntime(manifest, **kwargs)
    await runtime.start()
    try:
        yield runtime
    finally:
        await runtime.stop()
