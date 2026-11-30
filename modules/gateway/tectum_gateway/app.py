"""The gateway service: wiring.

A Tectum module on port 4710 (so /health, /manifest, heartbeat, config from
core), whose /mcp is the one endpoint clients use: the LAN listener. A second
listener (the edge, port 4711) serves the same /mcp to Cloudflare Access callers
only; it is the one thing a tunnel may point at (docs/LAN.md). Starts and keeps answering
with core down: the last known modules stay listed, external targets keep
working, call records wait in a bounded buffer.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
from collections.abc import Mapping
from typing import Any

import httpx
from fastapi import FastAPI, HTTPException, Request
from starlette.datastructures import Headers
from starlette.responses import JSONResponse
from starlette.routing import Route

from tectum_common import Manifest, create_module_app, require_env
from tectum_common.siteconfig import require_secret
from tectum_common.settings import BadSetting

from . import __version__
from .access import AccessVerifier
from .auth import AuthFailed, Caller, ClientAuth
from .calllog import CallLogBuffer
from .connectors import (
    Filtered, HomeAssistantTarget, McpPeer, OpenApiTarget, RestTarget, SshTarget, SynologyTarget, Target,
    TargetError, ToolFilter,
)
from .dispatch import Dispatcher
from .guards import Breaker, TokenBucket
from .server import GatewayMcp, McpEndpoint
from .settings import CONFIG_SCHEMA, DEFAULTS, MIN_KEY_CHARS, ExternalSpec, GatewaySettings, parse
from .targetset import TargetSet
from .web import settings as web_settings
from .web import setup as web_setup
from .web.guard import SetupGuard
from .setupmode import announce_code

EDGE_PORT = 4711     # TECTUM_GATEWAY_EDGE_PORT overrides
PEER_MARGIN_S = 5.0   # a peer's HTTP timeout sits this far above the dispatcher's, which decides
log = logging.getLogger("tectum.gateway")

MANIFEST = Manifest(
    name="gateway",
    version=__version__,
    port=4710,
    capabilities=("cpu",),
    needs=("core",),
    tools=(),          # its /mcp fronts other targets' tools; it has none of its own
    schema="tectum_gateway",
    config_schema=CONFIG_SCHEMA,
)


_CHANGE_SETTLE_S = 0.25

class Gateway:
    def __init__(self, app: FastAPI, master_key: str, secret: str, environ: Mapping[str, str]):
        self.rt = app.state.tectum
        self._environ = environ
        self._master_key = master_key
        self.settings: GatewaySettings = parse(DEFAULTS, environ, master_key)
        self._raw_settings: Any = None
        self.auth = ClientAuth(master_key, secret, MANIFEST.name, lan_open=self.rt.lan_open)
        self.bucket = TokenBucket(self.settings.rate_limit_rpm)
        self.breaker = Breaker(self.settings.breaker_threshold, self.settings.breaker_reset_s)
        self.calls = CallLogBuffer(self._post_calls)
        self.targets = TargetSet(
            make_module=self._make_module,
            make_external=self._make_external,
            on_change=lambda: self.mcp.notify_tools_changed(),
            on_remove=self.breaker.forget,
        )
        self.dispatcher = Dispatcher(self.targets, self.bucket, self.breaker, self.calls,
                                     call_timeout_s=self.settings.call_timeout_s,
                                     metrics=self.rt.metrics)
        self.mcp = GatewayMcp(self.dispatcher, __version__)
        self.registry_ok = False
        self.registry_rev: str | None = None   # core's registry rev as last read; None = plain read
        self._access: AccessVerifier | None = None

    # -- settings ------------------------------------------------------------------

    def apply_settings(self) -> None:
        """Pick up tectum.yaml changes delivered by core (and the first load)."""
        raw = self.rt.config.value
        if raw == self._raw_settings:
            return
        self._raw_settings = dict(raw)
        new = parse(raw, self._environ, self._master_key)
        if new.access != self.settings.access or (new.access.enabled and self._access is None):
            self._access = AccessVerifier(new.access, http=self.rt.http) if new.access.enabled else None
        self.settings = new
        self.auth.configure(new, self._access)
        self.bucket.rpm = max(1, new.rate_limit_rpm)
        self.breaker.threshold, self.breaker.reset_s = new.breaker_threshold, new.breaker_reset_s
        self.dispatcher.call_timeout_s = new.call_timeout_s
        self.dispatcher.timeouts = dict(new.timeouts)
        # A peer's HTTP client must wait at least as long as the dispatcher lets a call run.
        for entry in self.targets.entries.values():
            if isinstance(entry.target, McpPeer):
                entry.target.timeout_s = self.dispatcher.longest_for(entry.target.name) + PEER_MARGIN_S
        log.info("settings applied", extra={
            "scoped_keys": len(new.keys), "access": new.access.enabled,
            "external": [e.name for e in new.external], "problems": len(new.problems),
        })
        for problem in new.problems:
            log.warning("config problem", extra={"problem": problem})

    # -- targets -------------------------------------------------------------------

    def _make_module(self, name: str, url: str) -> Target:
        async def headers() -> dict[str, str]:
            try:
                return {"Authorization": f"Bearer {await self.rt.token_for(name)}"}
            except Exception as exc:  # noqa: BLE001 - core's fault, not the module's
                raise TargetError("no_token", f"could not get a token for {name} from core "
                                              f"({type(exc).__name__})") from None

        return McpPeer(name, f"{url}/mcp", self.rt.http, headers=headers,
                       on_unauthorized=lambda: self.rt.tokens.invalidate(name),
                       timeout_s=self.dispatcher.longest_for(name) + PEER_MARGIN_S)

    def _make_external(self, spec: ExternalSpec) -> Target:
        tools = ToolFilter(spec.options.get("allow_tools"), spec.options.get("deny_tools"))
        target = self._build_external(spec)
        return Filtered(target, tools) if tools else target

    def _build_external(self, spec: ExternalSpec) -> Target:
        opts = spec.options
        if spec.kind == "mcp":
            url = str(opts.get("url") or "")
            if not url.startswith(("http://", "https://")):
                raise ValueError("url must be an http(s) URL")
            static = {**(opts.get("static_headers") or {}), **spec.headers}

            async def headers() -> dict[str, str]:
                return static

            return McpPeer(spec.name, url, self.rt.http, headers=headers,
                           timeout_s=self.dispatcher.longest_for(spec.name) + PEER_MARGIN_S)
        if spec.kind == "rest":
            return RestTarget(spec.name, opts, self.rt.http,
                              {**(opts.get("static_headers") or {}), **spec.headers})
        if spec.kind == "openapi":
            return OpenApiTarget(spec.name, opts, self.rt.http,
                                 {**(opts.get("static_headers") or {}), **spec.headers})
        if spec.kind == "synology":
            return SynologyTarget(spec.name, opts, spec.username, spec.password)
        if spec.kind == "homeassistant":
            return HomeAssistantTarget(spec.name, opts, spec.token, self.rt.http)
        if spec.kind == "ssh":
            return SshTarget(spec.name, opts, spec.password)
        raise ValueError(f"unknown kind {spec.kind}")

    async def _fetch_registry(self) -> list[dict[str, Any]] | None:
        try:
            token = await self.rt.token_for("core")
            # Long poll: core answers when the registry changes, or after registry_poll_s.
            wait_s = min(30.0, self.settings.registry_poll_s)
            params = ({"after": self.registry_rev, "wait_s": wait_s}
                      if self.registry_rev is not None else {})
            resp = await self.rt.http.get(f"{self.rt.core_url}/registry", params=params,
                                          timeout=wait_s + 10.0,
                                          headers={"Authorization": f"Bearer {token}"})
            if resp.status_code == 401:
                self.rt.tokens.invalidate("core")
            resp.raise_for_status()
            body = resp.json()
            services = body.get("services")
            rev = body.get("rev")
            self.registry_rev = rev if isinstance(rev, str) else None
            return services if isinstance(services, list) else None
        except (httpx.HTTPError, ValueError) as exc:
            self.registry_rev = None
            if self.registry_ok:
                log.warning("registry not readable; keeping the current module list",
                            extra={"error": type(exc).__name__})
            return None

    async def tick(self) -> None:
        """One pass: settings, module list, external list, tool lists, change notice."""
        self.apply_settings()
        services = await self._fetch_registry()
        self.registry_ok = services is not None
        if services is not None:
            await self.targets.sync_modules(services)
        await self.targets.sync_externals(self.settings.external)
        await self.targets.refresh_tools(self.settings.tools_refresh_s)
        self.targets.announce_if_changed()

    async def run(self) -> None:
        loop = asyncio.get_running_loop()
        while True:
            before, started = self.registry_rev, loop.time()
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - the loop must outlive any one bad pass
                log.exception("refresh pass failed")
            took = loop.time() - started
            if self.registry_rev is not None and self.registry_rev != before:
                # The registry changed: core already held the request until it did. Look again
                # at once (a short breath, so a burst of changes is one pass, not ten).
                await asyncio.sleep(_CHANGE_SETTLE_S)
            elif self.registry_rev is None or took < self.settings.registry_poll_s:
                # No long poll (core away, or an older core): the plain interval.
                await asyncio.sleep(max(_CHANGE_SETTLE_S, self.settings.registry_poll_s - took))

    # -- call log ------------------------------------------------------------------

    async def _post_calls(self, batch: list[dict[str, Any]]) -> None:
        token = await self.rt.token_for("core")
        resp = await self.rt.http.post(f"{self.rt.core_url}/call-log", json={"entries": batch},
                                       headers={"Authorization": f"Bearer {token}"})
        if resp.status_code == 401:
            self.rt.tokens.invalidate("core")
        resp.raise_for_status()

    # -- reporting -----------------------------------------------------------------

    def health(self) -> dict[str, Any]:
        degraded = []
        if not self.registry_ok:
            degraded.append("registry")
        if self.calls.failures:
            degraded.append("call_log")
        # Clients can always reach external targets and get clear errors for the rest,
        # so the gateway is never "cannot do its job at all".
        return {"ok": True, "degraded": degraded}

    def status(self) -> dict[str, Any]:
        return {
            "version": __version__,
            "registry_ok": self.registry_ok,
            "targets": self.targets.describe(),
            "tools": len(self.targets.tools()),
            "breakers": self.breaker.state(),
            "call_log": self.calls.stats(),
            "auth": {"lan": self.rt.lan_mode,
                     "scoped_keys": [k.label for k in self.settings.keys],
                     "access": self.settings.access.enabled,
                     "edge": "access" if self.auth.edge_ready else "refusing everything"},
            "limits": {"rate_limit_rpm": self.bucket.rpm, "call_timeout_s": self.dispatcher.call_timeout_s,
                       "timeouts": dict(self.dispatcher.timeouts)},
            "problems": [*self.settings.problems,
                         *(f"external {n}: {p}" for n, p in sorted(self.targets.problems.items()))],
        }


def create_gateway_app(
    *,
    gateway_key: str | None = None,
    secret: str | None = None,
    environ: Mapping[str, str] | None = None,
    run_loops: bool = True,
    **runtime_kwargs: Any,
) -> FastAPI:
    """Raises MissingSetting / BadSetting naming the variable at fault."""
    env = os.environ if environ is None else environ
    if secret is None:
        secret = require_secret("TECTUM_MODULE_SECRET", env)
    if gateway_key is None:
        gateway_key = require_secret("TECTUM_GATEWAY_KEY", env)
    if len(gateway_key) < MIN_KEY_CHARS:
        raise BadSetting("TECTUM_GATEWAY_KEY", f"is shorter than {MIN_KEY_CHARS} characters; run ./tectum init")
    if gateway_key == secret:
        raise BadSetting("TECTUM_GATEWAY_KEY", "must differ from the gateway's module secret")

    holder: dict[str, Gateway] = {}

    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI):
        gw = holder["gw"]
        tasks: list[asyncio.Task[Any]] = []
        async with gw.mcp.manager.run():
            if run_loops:
                tasks = [asyncio.create_task(gw.run(), name="gateway-refresh"),
                         asyncio.create_task(gw.calls.run(), name="gateway-calllog")]
            try:
                yield
            finally:
                for task in tasks:
                    task.cancel()
                for task in tasks:
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await task
                await gw.calls.drain()
                await gw.targets.close()

    app = create_module_app(
        MANIFEST,
        health=lambda: holder["gw"].health(),
        config_defaults=DEFAULTS,
        secret=secret,
        environ=env,
        lifespan=lifespan,
        public_metrics=False,   # the port is published; /metrics sits behind auth here
        **runtime_kwargs,
    )
    gw = holder["gw"] = Gateway(app, gateway_key, secret, env)
    app.state.gateway = gw

    async def status_caller(request: Request) -> Caller:
        """Master key, an allowed Access identity, or a module token. Not a scoped key."""
        try:
            caller = await gw.auth.authenticate(
                request.headers, allow_module_token=True,
                client_host=request.client.host if request.client else None)
        except AuthFailed as exc:
            raise HTTPException(401, exc.message, headers={"WWW-Authenticate": exc.challenge()}) from None
        if caller.kind == "key" or (caller.kind == "access" and caller.namespaces is not None):
            raise HTTPException(403, "this credential is limited to tool calls")
        return caller

    @app.get("/status")
    async def status(request: Request) -> dict[str, Any]:
        await status_caller(request)
        return gw.status()

    @app.get("/tools")
    async def tools(request: Request) -> dict[str, Any]:
        await status_caller(request)
        return {"tools": [{"name": q, "target": t, "tool": s.name, "description": s.description}
                          for t, q, s in gw.targets.tools()]}

    @app.get("/metrics")
    async def metrics(request: Request):
        await status_caller(request)
        return gw.rt.metrics.render()

    # /setup (locked: 404 once configured, which a running gateway normally is) and
    # /settings (master key only), on this LAN listener only; the edge serves /mcp alone.
    site = web_setup.Site.from_env(env)
    web_setup.install(app, site, SetupGuard(announce=announce_code))
    web_settings.install(app, site, gw.auth.is_master)

    app.router.routes.append(Route("/mcp", endpoint=McpEndpoint(gw.mcp, gw.auth, lambda: gw.settings)))
    app.state.edge_app = EdgeApp(gw)
    return app


class EdgeApp:
    """The edge listener (ASGI). Every request needs a valid Cloudflare Access assertion,
    whatever the LAN mode; /mcp is the only route. Run it without a lifespan: the LAN
    app's lifespan runs the session manager both listeners share."""

    def __init__(self, gw: Gateway):
        self._gw = gw
        self._mcp = McpEndpoint(gw.mcp, gw.auth, lambda: gw.settings, edge=True)

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            return
        if scope.get("path") == "/mcp":
            await self._mcp(scope, receive, send)   # checks the assertion itself
            return
        try:
            await self._gw.auth.authenticate_edge(Headers(scope=scope))
        except AuthFailed as exc:
            response = JSONResponse({"error": "unauthorized", "detail": exc.message}, status_code=401,
                                    headers={"WWW-Authenticate": exc.challenge()})
        else:
            response = JSONResponse({"error": "not found", "detail": "the edge serves /mcp only"},
                                    status_code=404)
        await response(scope, receive, send)
