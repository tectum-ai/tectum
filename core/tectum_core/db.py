"""Core's database access.

The keeper loop owns one connection for migrations, provisioning, the registry
and pruning. The call-log API is the only request path that needs the database;
it uses two further connections ("lanes": one for writes, one for reads) so a
slow report cannot hold up the gateway's inserts. Every statement runs under a
server-side statement_timeout and every lane call under a deadline, and a
failure surfaces as DatabaseUnavailable (HTTP 503), never as a hung request.
Tokens, heartbeats, the registry and config never touch the database.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Iterable, Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Protocol

from tectum_common.manifest import db_name_for
from tectum_common.migrations import apply_migrations

from .calllog import MAX_GROUPS, CallFilter, CallRow, entry_dict
from .registry import ServiceRecord

log = logging.getLogger("tectum.core.db")

_PROVISION_LOCK = 4700002

# What a module's role may do in the core schema. Nothing else (contract section 6).
_PROVISION_STEPS = (
    "CREATE SCHEMA IF NOT EXISTS {role} AUTHORIZATION {role}",
    "ALTER SCHEMA {role} OWNER TO {role}",
    "ALTER ROLE {role} SET search_path = {role}, public",
    "REVOKE ALL ON ALL TABLES IN SCHEMA core FROM {role}",
    "REVOKE ALL ON ALL SEQUENCES IN SCHEMA core FROM {role}",
    "REVOKE ALL ON SCHEMA core FROM {role}",
    "GRANT USAGE ON SCHEMA core TO {role}",
    "GRANT SELECT, INSERT, UPDATE ON core.jobs TO {role}",
    "GRANT SELECT, INSERT ON core.migrations TO {role}",
)
_ROLE_ATTRS = "LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS"


class Database(Protocol):
    async def ensure_connected(self) -> None: ...
    async def migrate(self) -> list[str]: ...
    async def provision(self, modules: Mapping[str, str]) -> None: ...
    async def load_services(self) -> list[ServiceRecord]: ...
    async def save_services(self, records: Iterable[ServiceRecord]) -> None: ...
    async def delete_services(self, keys: Iterable[tuple[str, str]]) -> None: ...
    async def reset(self) -> None: ...
    async def close(self) -> None: ...
    async def prune_jobs(self, older_than_days: float, limit: int) -> int: ...
    async def prune_call_log(self, older_than_days: float, limit: int) -> int: ...
    async def summarize_jobs(self) -> list[dict[str, Any]]: ...
    async def insert_calls(self, rows: list[CallRow]) -> int: ...
    async def query_calls(
        self, flt: CallFilter, limit: int, before: tuple[float, int] | None
    ) -> list[dict[str, Any]]: ...
    async def summarize_calls(
        self, flt: CallFilter, group_by: tuple[str, ...]
    ) -> dict[str, Any]: ...


class DatabaseUnavailable(RuntimeError):
    """A request needed the database and it did not answer in time."""


def _ts(epoch: float) -> datetime:
    return datetime.fromtimestamp(epoch, tz=timezone.utc)


def _where(flt: CallFilter) -> tuple[str, list[Any]]:
    clauses, params = ["true"], []
    if flt.since is not None:
        clauses.append("at >= %s")
        params.append(_ts(flt.since))
    if flt.until is not None:
        clauses.append("at < %s")
        params.append(_ts(flt.until))
    for column in ("target", "tool", "caller", "ok"):
        value = getattr(flt, column)
        if value is not None:
            clauses.append(f"{column} = %s")
            params.append(value)
    return " AND ".join(clauses), params


def _wrong_password(exc: Exception) -> bool:
    """Was a connection refused because the password was wrong (SQLSTATE 28P01)?"""
    if getattr(exc, "sqlstate", None) == "28P01":
        return True
    return "password authentication failed" in str(exc)


class _Lane:
    """One connection for request handlers, serialised, reopened after any failure."""

    def __init__(self, connect, timeout_s: float):
        self._connect = connect
        self._timeout_s = timeout_s
        self._conn: Any = None
        self._lock = asyncio.Lock()

    async def run(self, fn):
        async with self._lock:
            try:
                async with asyncio.timeout(self._timeout_s):
                    if self._conn is None or self._conn.closed:
                        self._conn = await self._connect()
                    return await fn(self._conn)
            except asyncio.CancelledError:
                await self.close()
                raise
            except Exception as exc:  # noqa: BLE001 - any failure means: reconnect next time
                await self.close()
                raise DatabaseUnavailable(type(exc).__name__) from exc

    async def close(self) -> None:
        conn, self._conn = self._conn, None
        if conn is not None:
            try:
                await conn.close()
            except Exception:  # noqa: BLE001
                pass


class PostgresDatabase:
    def __init__(
        self,
        *,
        host: str,
        port: int,
        user: str,
        password: str,
        dbname: str,
        migrations_dir: str | Path,
        connect_timeout_s: int = 5,
        statement_timeout_ms: int = 10_000,
        previous_password: str | None = None,
    ):
        """`previous_password` is set only while the superuser password is being rotated
        (TECTUM_DB_PASSWORD_PREVIOUS): if the database still has that one, core logs in
        with it once and sets `password` in its place."""
        self._kwargs: dict[str, Any] = {
            "host": host,
            "port": port,
            "user": user,
            "password": password,
            "dbname": dbname,
            "connect_timeout": connect_timeout_s,
            "application_name": "tectum-core",
            "options": f"-c statement_timeout={statement_timeout_ms}",
        }
        self._previous = previous_password or None
        self.password_changed = False      # this process moved the superuser to the new password
        self._migrations_dir = Path(migrations_dir)
        self._conn: Any = None
        self._write = _Lane(self._open, timeout_s=12.0)
        self._read = _Lane(self._open, timeout_s=12.0)

    async def _open(self) -> Any:
        import psycopg

        try:
            return await psycopg.AsyncConnection.connect(autocommit=True, **self._kwargs)
        except psycopg.OperationalError as exc:
            if not (self._previous and _wrong_password(exc)):
                raise
        await self._change_password()
        return await psycopg.AsyncConnection.connect(autocommit=True, **self._kwargs)

    async def _change_password(self) -> None:
        """The database still has the previous superuser password: log in with it and set
        the current one. Sent as a SCRAM-SHA-256 verifier, so the password itself never
        reaches the server or its logs."""
        import psycopg
        from psycopg import sql

        old = {**self._kwargs, "password": self._previous}
        async with await psycopg.AsyncConnection.connect(autocommit=True, **old) as conn:
            user = self._kwargs["user"]
            verifier = conn.pgconn.encrypt_password(
                self._kwargs["password"].encode(), user.encode(), b"scram-sha-256"
            ).decode()
            await conn.execute(sql.SQL("ALTER ROLE {} PASSWORD {}").format(
                sql.Identifier(user), sql.Literal(verifier)))
        self.password_changed = True
        log.warning(
            "database superuser password changed to TECTUM_DB_PASSWORD; finish the rotation: "
            "./tectum secrets finish-db, then restart core",
            extra={"user": self._kwargs["user"]},
        )

    async def ensure_connected(self) -> None:
        import psycopg

        if self._conn is not None and not self._conn.closed:
            if self._conn.info.transaction_status == psycopg.pq.TransactionStatus.IDLE:
                return
            await self.close()
        self._conn = await self._open()

    async def migrate(self) -> list[str]:
        return await apply_migrations(self._conn, "core", self._migrations_dir, bootstrap=True)

    async def provision(self, modules: Mapping[str, str]) -> None:
        """Create or update role + schema `tectum_<module>` for each module.

        Idempotent; one transaction under an advisory lock, so concurrent boots are
        safe. The password travels as a SCRAM-SHA-256 verifier computed here, so the
        secret itself never reaches the server or its logs.
        """
        from psycopg import sql

        if not modules:
            return
        conn = self._conn
        async with conn.transaction():
            await conn.execute("SELECT pg_advisory_xact_lock(%s)", (_PROVISION_LOCK,))
            for name in sorted(modules):
                role = db_name_for(name)
                ident = sql.Identifier(role)
                verifier = conn.pgconn.encrypt_password(
                    modules[name].encode(), role.encode(), b"scram-sha-256"
                ).decode()
                cur = await conn.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (role,))
                verb = "ALTER" if await cur.fetchone() else "CREATE"
                await conn.execute(
                    sql.SQL(verb + " ROLE {} " + _ROLE_ATTRS + " PASSWORD {}").format(
                        ident, sql.Literal(verifier)
                    )
                )
                for step in _PROVISION_STEPS:
                    await conn.execute(sql.SQL(step).format(role=ident))

    async def load_services(self) -> list[ServiceRecord]:
        cur = await self._conn.execute(
            "SELECT name, instance, url, version, capabilities, manifest, health,"
            " extract(epoch FROM first_seen), extract(epoch FROM last_seen)"
            " FROM core.services"
        )
        return [
            ServiceRecord(
                name=r[0],
                instance=r[1],
                url=r[2],
                version=r[3],
                capabilities=list(r[4]),
                manifest=r[5],
                health=r[6],
                first_seen=float(r[7]),
                last_seen=float(r[8]),
            )
            for r in await cur.fetchall()
        ]

    async def save_services(self, records: Iterable[ServiceRecord]) -> None:
        records = list(records)
        if not records:
            return
        async with self._conn.transaction():
            for r in records:
                await self._conn.execute(
                    "INSERT INTO core.services"
                    " (name, instance, url, version, capabilities, manifest, health,"
                    "  first_seen, last_seen)"
                    " VALUES (%s, %s, %s, %s, %s, %s::jsonb, %s::jsonb, %s, %s)"
                    " ON CONFLICT (name, instance) DO UPDATE SET"
                    "  url = EXCLUDED.url, version = EXCLUDED.version,"
                    "  capabilities = EXCLUDED.capabilities, manifest = EXCLUDED.manifest,"
                    "  health = EXCLUDED.health, last_seen = EXCLUDED.last_seen",
                    (
                        r.name,
                        r.instance,
                        r.url,
                        r.version,
                        r.capabilities,
                        json.dumps(r.manifest),
                        json.dumps(r.health),
                        _ts(r.first_seen),
                        _ts(r.last_seen),
                    ),
                )

    async def delete_services(self, keys: Iterable[tuple[str, str]]) -> None:
        for name, instance in keys:
            await self._conn.execute(
                "DELETE FROM core.services WHERE name = %s AND instance = %s", (name, instance)
            )

    # -- pruning (keeper) -----------------------------------------------------------

    async def prune_jobs(self, older_than_days: float, limit: int) -> int:
        """Delete finished jobs older than the retention. A child is kept while its
        parent is unfinished (the parent may still need its result); children of a
        deleted parent go with it (ON DELETE CASCADE)."""
        cur = await self._conn.execute(
            "DELETE FROM core.jobs WHERE id IN ("
            " SELECT j.id FROM core.jobs j"
            " WHERE j.state IN ('done', 'failed', 'dead')"
            " AND j.finished_at < now() - make_interval(secs => %s)"
            " AND NOT EXISTS (SELECT 1 FROM core.jobs p WHERE p.id = j.parent_id"
            "                 AND p.state NOT IN ('done', 'failed', 'dead'))"
            " ORDER BY j.finished_at LIMIT %s)",
            (older_than_days * 86400.0, limit),
        )
        return cur.rowcount

    async def summarize_jobs(self) -> list[dict[str, Any]]:
        """How many jobs there are of each kind, capability and state."""
        async def work(conn: Any) -> list[dict[str, Any]]:
            cur = await conn.execute(
                "SELECT kind, capability, state, count(*) FROM core.jobs"
                " GROUP BY kind, capability, state ORDER BY kind, capability, state"
            )
            return [{"kind": r[0], "capability": r[1], "state": r[2], "count": r[3]}
                    for r in await cur.fetchall()]

        return await self._read.run(work)

    async def prune_call_log(self, older_than_days: float, limit: int) -> int:
        cur = await self._conn.execute(
            "DELETE FROM core.call_log WHERE id IN ("
            " SELECT id FROM core.call_log WHERE at < now() - make_interval(secs => %s)"
            " ORDER BY at LIMIT %s)",
            (older_than_days * 86400.0, limit),
        )
        return cur.rowcount

    # -- call log (request path) ------------------------------------------------------

    async def insert_calls(self, rows: list[CallRow]) -> int:
        """Insert a batch in one transaction. Returns how many were new."""

        async def work(conn: Any) -> int:
            inserted = 0
            async with conn.transaction():
                for r in rows:
                    cur = await conn.execute(
                        "INSERT INTO core.call_log (event_id, at, caller, target, tool, ok,"
                        " latency_ms, error_kind, bytes_in, bytes_out)"
                        " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"
                        " ON CONFLICT (event_id) DO NOTHING",
                        (r.event_id, _ts(r.at), r.caller, r.target, r.tool, r.ok,
                         r.latency_ms, r.error_kind, r.bytes_in, r.bytes_out),
                    )
                    inserted += cur.rowcount
            return inserted

        return await self._write.run(work)

    async def query_calls(
        self, flt: CallFilter, limit: int, before: tuple[float, int] | None
    ) -> list[dict[str, Any]]:
        where, params = _where(flt)
        if before is not None:
            where += " AND (at, id) < (%s, %s)"
            params += [_ts(before[0]), before[1]]

        async def work(conn: Any) -> list[dict[str, Any]]:
            cur = await conn.execute(
                "SELECT id, event_id, extract(epoch FROM at)::float8, caller, target, tool, ok,"
                " latency_ms, error_kind, bytes_in, bytes_out FROM core.call_log"
                f" WHERE {where} ORDER BY at DESC, id DESC LIMIT %s",
                [*params, limit],
            )
            return [entry_dict(r[0], CallRow(*r[1:])) for r in await cur.fetchall()]

        return await self._read.run(work)

    async def summarize_calls(self, flt: CallFilter, group_by: tuple[str, ...]) -> dict[str, Any]:
        where, params = _where(flt)
        columns = ", ".join(group_by)  # validated against GROUP_COLUMNS by the caller
        aggregates = (
            "count(*), count(*) FILTER (WHERE NOT ok), avg(latency_ms)::float8, max(latency_ms),"
            " percentile_cont(0.5) WITHIN GROUP (ORDER BY latency_ms)::float8,"
            " percentile_cont(0.95) WITHIN GROUP (ORDER BY latency_ms)::float8,"
            " percentile_cont(0.99) WITHIN GROUP (ORDER BY latency_ms)::float8"
        )

        def shape(values: Any) -> dict[str, Any]:
            calls, errors, avg, peak, p50, p95, p99 = values
            return {
                "calls": calls,
                "errors": errors,
                "error_rate": round(errors / calls, 4) if calls else 0.0,
                "latency_ms": {
                    "avg": None if avg is None else round(avg, 1),
                    "max": peak,
                    "p50": None if p50 is None else round(p50, 1),
                    "p95": None if p95 is None else round(p95, 1),
                    "p99": None if p99 is None else round(p99, 1),
                },
            }

        async def work(conn: Any) -> dict[str, Any]:
            cur = await conn.execute(
                f"SELECT {aggregates} FROM core.call_log WHERE {where}", params
            )
            total = shape(await cur.fetchone())
            cur = await conn.execute(
                f"SELECT {columns}, {aggregates} FROM core.call_log WHERE {where}"
                f" GROUP BY {columns} ORDER BY count(*) DESC, {columns} LIMIT %s",
                [*params, MAX_GROUPS + 1],
            )
            rows = await cur.fetchall()
            groups = [
                {**dict(zip(group_by, r[: len(group_by)])), **shape(r[len(group_by):])}
                for r in rows[:MAX_GROUPS]
            ]
            return {"total": total, "groups": groups, "truncated": len(rows) > MAX_GROUPS}

        return await self._read.run(work)

    async def reset(self) -> None:
        """Drop the keeper's connection after a failure; the request lanes look after themselves."""
        conn, self._conn = self._conn, None
        if conn is not None:
            try:
                await conn.close()
            except Exception:  # noqa: BLE001 - already broken; nothing to do
                pass

    async def close(self) -> None:
        await self.reset()
        await self._write.close()
        await self._read.close()
