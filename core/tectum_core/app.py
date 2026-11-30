"""The core service: registry, config API, token issuing, database provisioning.

Core is itself a module built on tectum_common, so it serves /health, /metrics
and /manifest like every other part and shows up in its own registry. It is the
only holder of TECTUM_ROOT_KEY and of every module secret, and has no /mcp.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import hashlib
import hmac
import logging
import os
import socket
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from pydantic import BaseModel, Field

from tectum_common import Manifest, Principal, create_module_app, require_env, tokens
from tectum_common.siteconfig import require_secret
from tectum_common.app import route_endpoints
from tectum_common.manifest import NAME_RE, ManifestError
from tectum_common.settings import env_int

from . import __version__
from .calllog import (
    MAX_PAGE,
    CallBatch,
    CallFilter,
    decode_cursor,
    encode_cursor,
    parse_group_by,
    parse_time,
    to_rows,
)
from .config_store import ConfigStore
from .db import Database, DatabaseUnavailable, PostgresDatabase
from .keeper import Keeper
from .registry import Registry
from .resolve import endpoints_by_name, mark_arbiter, resolve_endpoints
from .secrets import identify, load_module_secrets

log = logging.getLogger("tectum.core")

CORE_DEFAULTS: dict[str, Any] = {
    "heartbeat_interval_s": 30,
    "down_after_missed": 3,
    "forget_after_s": 86400,
    "forget_replaced_after_s": 86400,
    "token_ttl_s": 300,
    "token_max_ttl_s": 3600,
    "jobs_retention_days": 14,
    "call_log_retention_days": 0,
}
# Only this identity may write the call log.
CALL_LOG_WRITER = "gateway"

MANIFEST = Manifest(
    name="core",
    version=__version__,
    port=4700,
    capabilities=("cpu",),
    needs=("db",),
    tools=(),
    schema="core",
    config_schema={
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "heartbeat_interval_s": {
                "type": "integer", "minimum": 1, "default": 30,
                "description": "Seconds between module heartbeats.",
            },
            "down_after_missed": {
                "type": "integer", "minimum": 1, "default": 3,
                "description": "Missed heartbeats before a module is shown as down.",
            },
            "forget_after_s": {
                "type": "integer", "minimum": 60, "default": 86400,
                "description": "Drop an instance from the registry after this much silence.",
            },
            "forget_replaced_after_s": {
                "type": "integer", "minimum": 60, "default": 86400,
                "description": "Drop a replaced instance (a down one whose place a newer live "
                               "instance at the same address has taken) after this much silence. "
                               "Instances that are up or degraded are never dropped.",
            },
            "token_ttl_s": {
                "type": "integer", "minimum": 10, "default": 300,
                "description": "Default lifetime of an issued token.",
            },
            "token_max_ttl_s": {
                "type": "integer", "minimum": 10, "default": 3600,
                "description": "Longest lifetime a caller may ask for.",
            },
            "jobs_retention_days": {
                "type": "integer", "minimum": 0, "default": 14,
                "description": "Delete finished jobs (done, failed, dead) after this many days. 0 keeps them forever.",
            },
            "call_log_retention_days": {
                "type": "integer", "minimum": 0, "default": 0,
                "description": "Delete call-log rows after this many days. 0 keeps them forever.",
            },
        },
    },
)

DEFAULT_MIGRATIONS_DIR = Path(__file__).resolve().parent.parent / "db"


class TokenRequest(BaseModel):
    aud: str = Field(max_length=32)
    sub: str | None = Field(default=None, max_length=32)  # admin only; modules get their own
    ttl_s: int | None = Field(default=None, ge=1)
    scope: list[str] | None = Field(default=None, max_length=32)


class VerifyRequest(BaseModel):
    token: str = Field(max_length=tokens.MAX_TOKEN_BYTES)
    aud: str = Field(max_length=32)


class HeartbeatRequest(BaseModel):
    manifest: dict[str, Any]
    health: dict[str, Any] = Field(default_factory=dict)
    instance: str | None = Field(default=None, min_length=1, max_length=128)
    url: str | None = Field(default=None, min_length=1, max_length=512)  # null: no port


def _positive_int(value: Any, default: int, minimum: int = 1) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        return default
    return value


_REGISTRY_WAIT_STEP_S = 0.2


def create_core_app(
    *,
    root_key: str,
    config: ConfigStore,
    db: Database,
    module_secrets: Mapping[str, str] | None = None,
    instance: str | None = None,
    keeper_interval_s: float = 5.0,
    run_keeper: bool = True,
    configure_logging: bool = True,
    environ: Mapping[str, str] | None = None,
) -> FastAPI:
    env = os.environ if environ is None else environ
    instance = instance or socket.gethostname()
    # Where LAN callers reach the modules (docs/LAN.md): a DNS name or address, no scheme.
    lan_host = (env.get("TECTUM_LAN_HOST") or "").strip().rstrip("/")
    core_manifest = {"value": MANIFEST}
    module_secrets = dict(module_secrets or {})
    # Tokens are signed with a key derived from the *audience's* secret.
    signing_keys = {name: tokens.derive_signing_key(s) for name, s in module_secrets.items()}
    signing_keys[MANIFEST.name] = tokens.derive_signing_key(root_key)

    def setting(key: str) -> int:
        section, _ = config.section("core")
        minimum = 0 if key.endswith("_retention_days") else 1
        return _positive_int(section.get(key), CORE_DEFAULTS[key], minimum)

    registry = Registry(
        heartbeat_interval_s=setting("heartbeat_interval_s"),
        down_after_missed=setting("down_after_missed"),
        forget_after_s=setting("forget_after_s"),
        forget_replaced_after_s=setting("forget_replaced_after_s"),
    )

    def health() -> dict[str, Any]:
        config.reload_if_changed()
        degraded, detail = [], {}
        if not keeper.db_ok:
            degraded.append("db")
            detail["db"] = "unreachable" if keeper.failures else "connecting"
        if config.error is not None:
            degraded.append("config")
            detail["config"] = config.error
            detail["config_fix"] = config.fix
        elif config.problems:
            degraded.append("config")
            detail["config"] = f"{len(config.problems)} setting(s) not valid; served anyway"
            detail["config_fix"] = "run ./tectum config check, which names each one"
        # Core can always issue and verify tokens and serve the in-memory registry,
        # so it is never "cannot do its job at all".
        return {"ok": True, "degraded": degraded, "detail": detail}

    def self_beat() -> None:
        body = health()
        body["version"] = MANIFEST.version
        registry.heartbeat(
            core_manifest["value"], body, instance=instance,
            url=f"http://{MANIFEST.name}:{MANIFEST.port}",
        )


    keeper = Keeper(
        db,
        registry,
        module_secrets=module_secrets,
        self_beat=self_beat,
        interval_s=keeper_interval_s,
        retention=lambda: (setting("jobs_retention_days"), setting("call_log_retention_days")),
    )

    def config_rev() -> str:
        config.reload_if_changed()
        return hashlib.sha256(repr((config.stamp, config.error)).encode()).hexdigest()[:12]

    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI):
        core_manifest["value"] = dataclasses.replace(MANIFEST, endpoints=route_endpoints(app))
        task = asyncio.create_task(keeper.run(), name="tectum-keeper") if run_keeper else None
        try:
            yield
        finally:
            if task is not None:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task
            with contextlib.suppress(Exception):
                await asyncio.wait_for(db.close(), timeout=3)

    app = create_module_app(
        MANIFEST,
        health=health,
        secret=root_key,
        admin_key=root_key,
        heartbeat=False,  # core registers itself in-process (self_beat)
        instance=instance,
        lifespan=lifespan,
        configure_logging=configure_logging,
        environ=env,
    )
    runtime = app.state.tectum
    app.state.registry = registry
    app.state.keeper = keeper
    app.state.config_store = config
    api = runtime.router()

    # -- tokens ----------------------------------------------------------------

    @app.post("/token")
    async def issue_token(body: TokenRequest, request: Request) -> dict[str, Any]:
        """Issue a short-lived token.

        A module presents its own secret and gets a token for its own identity.
        The root key (admin) may name any `sub`.
        """
        scheme, _, credential = (request.headers.get("authorization") or "").partition(" ")
        credential = credential.strip()
        unauthorized = HTTPException(
            401, "module secret required", headers={"WWW-Authenticate": 'Bearer realm="tectum"'}
        )
        known = None
        if scheme.lower() == "bearer" and credential:
            if hmac.compare_digest(credential.encode(), root_key.encode()):
                known = "admin"
            else:
                known = identify(module_secrets, credential)
        if known is None and runtime.lan_open:
            known = "admin"   # open LAN: provisioning needs no key (docs/LAN.md)
            log.info("token issued to a LAN caller", extra={
                "caller": runtime.auth.lan_caller(request).sub, "sub": body.sub, "aud": body.aud})
        if known is None:
            raise unauthorized
        if known == "admin":
            if not body.sub or not NAME_RE.match(body.sub):
                raise HTTPException(422, "admin must name sub, a module name")
            sub = body.sub
        else:
            sub = known
            if body.sub is not None and body.sub != sub:
                raise HTTPException(403, "a module may only get tokens for its own identity")
        key = signing_keys.get(body.aud)
        if key is None:
            raise HTTPException(422, "aud must be core or an enabled module")
        ttl = min(body.ttl_s or setting("token_ttl_s"), setting("token_max_ttl_s"))
        token, claims = tokens.issue(key, sub, body.aud, ttl_s=ttl, scope=body.scope)
        return {"token": token, "token_type": "Bearer", "expires_at": claims["exp"], "ttl_s": ttl}

    @api.post("/token/verify")
    async def verify_token(body: VerifyRequest) -> dict[str, Any]:
        """Debug aid. Modules verify locally and never need this."""
        key = signing_keys.get(body.aud)
        if key is None:
            return {"valid": False, "error": "unknown audience"}
        try:
            claims = tokens.verify(key, body.token, body.aud)
        except tokens.TokenError as exc:
            return {"valid": False, "error": str(exc)}
        return {"valid": True, "claims": claims}

    # -- registry --------------------------------------------------------------

    @api.post("/registry/heartbeat")
    async def heartbeat(
        body: HeartbeatRequest, principal: Principal = Depends(runtime.auth)
    ) -> dict[str, Any]:
        try:
            manifest = Manifest.from_dict(body.manifest)
        except ManifestError as exc:
            raise HTTPException(422, str(exc)) from None
        if not principal.admin and principal.sub != manifest.name:
            raise HTTPException(403, "token subject does not match manifest.name")
        record = registry.heartbeat(
            manifest,
            body.health,
            instance=body.instance or manifest.name,
            url=body.url,
        )
        return {
            "ok": True,
            "status": registry.status(record),
            "heartbeat_interval_s": registry.heartbeat_interval_s,
            "config_rev": config_rev(),
        }

    def discovery(entry: dict[str, Any]) -> dict[str, Any]:
        """Add what a LAN caller needs to find a module: its port, MCP path and LAN URL."""
        manifest = entry.get("manifest") or {}
        port = manifest.get("port") if entry.get("url") else None
        paths = {e.get("path") for e in entry.get("endpoints") or [] if isinstance(e, dict)}
        has_mcp = bool(manifest.get("tools")) or "/mcp" in paths
        lan_url = f"http://{lan_host}:{port}" if lan_host and port else None
        return {**entry, "port": port, "mcp": "/mcp" if has_mcp else None, "lan_url": lan_url,
                "lan_mcp_url": f"{lan_url}/mcp" if lan_url and has_mcp else None}

    @api.get("/registry")
    async def list_services(
        name: str | None = None,
        after: str | None = Query(default=None, max_length=64),
        wait_s: float = Query(default=0.0, ge=0, le=30),
    ) -> dict[str, Any]:
        """`rev` identifies the registry as a reader sees it. With `after=<rev>&wait_s=N` the
        reply is held until the registry differs from that rev, or N seconds have passed:
        a reader (the gateway) learns of a change when it happens, not at its next poll."""
        waited = 0.0
        while after is not None and waited < wait_s and registry.rev() == after:
            await asyncio.sleep(_REGISTRY_WAIT_STEP_S)
            waited += _REGISTRY_WAIT_STEP_S
        return {"services": [discovery(s) for s in registry.list(name)],
                "persisted": keeper.db_ok, "rev": registry.rev(), "lan_host": lan_host or None}

    @api.get("/registry/{name}")
    async def get_service(name: str) -> dict[str, Any]:
        found = registry.list(name)
        if not found:
            raise HTTPException(404, "no such service")
        return {"services": [discovery(s) for s in found], "persisted": keeper.db_ok}

    # -- config ----------------------------------------------------------------

    @api.get("/config")
    async def list_sections() -> dict[str, Any]:
        sections = config.sections()
        if not config.loaded:
            raise HTTPException(503, f"config unavailable: {config.error}")
        return {"sections": sections, "rev": config_rev(), "stale": config.error is not None}

    @api.get("/config/{name}")
    async def get_section(name: str) -> dict[str, Any]:
        section, present = config.section(name)
        if not config.loaded:
            raise HTTPException(503, f"config unavailable: {config.error}")
        models = mark_arbiter(config.section("models")[0], config.section("arbiter")[0])
        if name == "models":
            section = models
        resolved, unresolved = resolve_endpoints(section, endpoints_by_name(models, client=name))
        return {
            "name": name,
            "config": resolved,
            "present": present,
            "unresolved": unresolved,
            "rev": config_rev(),
            "stale": config.error is not None,
        }

    # -- call log ----------------------------------------------------------------

    def call_filter(
        since: str | None, until: str | None, window_s: float | None,
        target: str | None, tool: str | None, caller: str | None, ok: bool | None,
    ) -> CallFilter:
        try:
            start, end = parse_time(since, "since"), parse_time(until, "until")
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        if window_s is not None:
            if start is not None:
                raise HTTPException(422, "give since or window_s, not both")
            start = (end if end is not None else time.time()) - window_s
        return CallFilter(start, end, target or None, tool or None, caller or None, ok)

    async def with_db(awaitable):
        try:
            return await awaitable
        except DatabaseUnavailable:
            raise HTTPException(
                503, "database unavailable", headers={"Retry-After": "5"}
            ) from None

    @api.post("/call-log", status_code=201)
    async def write_call_log(
        batch: CallBatch, principal: Principal = Depends(runtime.auth)
    ) -> dict[str, Any]:
        """Record a batch of calls. The gateway records any call; another module only
        calls made to itself (direct LAN calls). Entries carrying an `id` (a UUID) are
        stored once however often the batch is resent. A 503 means nothing was
        stored: keep the batch and send it again."""
        if not principal.admin and principal.sub != CALL_LOG_WRITER:
            if principal.sub not in signing_keys or any(e.target != principal.sub for e in batch.entries):
                raise HTTPException(403, "a module writes only calls made to itself")
        inserted = await with_db(db.insert_calls(to_rows(batch)))
        return {"received": len(batch.entries), "inserted": inserted}

    @api.get("/call-log")
    async def read_call_log(
        since: str | None = None,
        until: str | None = None,
        window_s: float | None = Query(default=None, gt=0),
        target: str | None = None,
        tool: str | None = None,
        caller: str | None = None,
        ok: bool | None = None,
        limit: int = Query(default=100, ge=1, le=MAX_PAGE),
        before: str | None = None,
    ) -> dict[str, Any]:
        """Calls, newest first. Page with `before=<next>` from the previous reply."""
        flt = call_filter(since, until, window_s, target, tool, caller, ok)
        try:
            cursor = decode_cursor(before)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        entries = await with_db(db.query_calls(flt, limit + 1, cursor))
        page = entries[:limit]
        more = len(entries) > limit
        return {
            "entries": page,
            "next": encode_cursor(page[-1]["at"], page[-1]["id"]) if more else None,
        }

    @api.get("/call-log/summary")
    async def summarize_call_log(
        since: str | None = None,
        until: str | None = None,
        window_s: float | None = Query(default=None, gt=0),
        target: str | None = None,
        tool: str | None = None,
        caller: str | None = None,
        group_by: str | None = None,
    ) -> dict[str, Any]:
        """Counts, error rate and latency percentiles, grouped by any of
        target, tool, caller. Default window: the last hour."""
        if since is None and window_s is None:
            window_s = 3600.0
        flt = call_filter(since, until, window_s, target, tool, caller, None)
        try:
            groups = parse_group_by(group_by)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        out = await with_db(db.summarize_calls(flt, groups))
        return {"since": flt.since, "until": flt.until, "group_by": list(groups), **out}

    @api.get("/jobs/summary")
    async def summarize_jobs() -> dict[str, Any]:
        """The queue at a glance: job counts by kind, capability and state. For pulse."""
        return {"counts": await with_db(db.summarize_jobs())}

    app.include_router(api)
    return app


def build_from_env(environ: Mapping[str, str] | None = None) -> FastAPI:
    """Wire the real service. Raises MissingSetting naming the absent variable."""
    env = os.environ if environ is None else environ
    root_key = require_secret("TECTUM_ROOT_KEY", env)
    db_password = require_secret("TECTUM_DB_PASSWORD", env)
    db = PostgresDatabase(
        host=env.get("DATABASE_HOST") or "db",
        port=env_int("DATABASE_PORT", 5432, env),
        user=env.get("DATABASE_USER") or "tectum",
        password=db_password,
        # Only while the superuser password is being rotated (./tectum secrets rotate db).
        previous_password=env.get("TECTUM_DB_PASSWORD_PREVIOUS") or None,
        dbname=env.get("DATABASE_NAME") or "tectum",
        migrations_dir=env.get("TECTUM_MIGRATIONS_DIR") or DEFAULT_MIGRATIONS_DIR,
    )
    config = ConfigStore(env.get("TECTUM_CONFIG") or "/etc/tectum/tectum.yaml")
    return create_core_app(
        root_key=root_key,
        config=config,
        db=db,
        module_secrets=load_module_secrets(env, root_key),
        environ=env,
    )
