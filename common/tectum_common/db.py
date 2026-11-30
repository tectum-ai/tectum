"""A module's database access (contract section 6).

The module connects as its own role, `tectum_<module>`, with its module secret
as the password, and applies its own migrations at boot. If the database, or
the role core creates, is not there yet, nothing here raises: the module stays
up, reports `db` as degraded, and retries with capped backoff.

`make_pool(rt.db.connect_kwargs(), name=...)` gives a module a connection pool that
opens without waiting, so a database that is missing at boot does not stop it;
`ping(pool)` is the liveness check for /health.

Needs psycopg 3 and psycopg-pool (`pip install tectum-common[db]`), imported only
when used, so a process that never touches the database need not install them.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from collections.abc import Awaitable, Callable, Mapping
from pathlib import Path
from typing import Any

from .coreclient import backoff_delay
from .manifest import db_name_for
from .migrations import apply_migrations
from .settings import env_int

log = logging.getLogger("tectum.db")


class ModuleDatabase:
    def __init__(
        self,
        module: str,
        secret: str,
        *,
        migrations_dir: str | Path | None = None,
        environ: Mapping[str, str] | None = None,
        connect_timeout_s: int = 5,
        statement_timeout_ms: int = 30_000,
        connector: Callable[[], Awaitable[Any]] | None = None,
    ):
        env = os.environ if environ is None else environ
        self.module = module
        self.role = db_name_for(module)
        self.schema = self.role
        self.migrations_dir = Path(migrations_dir) if migrations_dir is not None else None
        self._kwargs: dict[str, Any] = {
            "host": env.get("DATABASE_HOST") or "db",
            "port": env_int("DATABASE_PORT", 5432, env),
            "dbname": env.get("DATABASE_NAME") or "tectum",
            "user": self.role,
            "password": secret,
            "connect_timeout": connect_timeout_s,
            "application_name": f"tectum-{module}",
            "options": f"-c statement_timeout={statement_timeout_ms}",
        }
        self._connector = connector
        self.migrated = self.migrations_dir is None
        self.applied: list[str] = []
        self.failures = 0

    def connect_kwargs(self) -> dict[str, Any]:
        """Keyword arguments for psycopg (or a pool). Contains the password: do not log."""
        return dict(self._kwargs)

    async def connect(self) -> Any:
        """A new autocommit connection as the module's role. Raises if unavailable."""
        if self._connector is not None:
            return await self._connector()
        import psycopg

        return await psycopg.AsyncConnection.connect(autocommit=True, **self._kwargs)

    async def migrate_once(self) -> bool:
        """Try to apply pending migrations. Returns success; never raises."""
        if self.migrations_dir is None:
            return True
        conn = None
        try:
            conn = await self.connect()
            self.applied = await apply_migrations(conn, self.module, self.migrations_dir)
        except Exception as exc:  # noqa: BLE001 - the database being away must not stop a module
            self.failures += 1
            if self.failures == 1 or self.failures % 20 == 0:
                reason = (str(exc).strip().splitlines() or [""])[0][:300]
                log.warning(
                    "migrations not applied yet",
                    extra={"error": type(exc).__name__, "reason": reason, "failures": self.failures},
                )
            return False
        finally:
            if conn is not None:
                try:
                    await conn.close()
                except Exception:  # noqa: BLE001
                    pass
        self.failures = 0
        self.migrated = True
        log.info("migrations up to date", extra={"applied": self.applied})
        return True

    async def run_until_migrated(
        self, sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep
    ) -> None:
        while not await self.migrate_once():
            await sleep(backoff_delay(self.failures))


# -- pooling -------------------------------------------------------------------------

POOL_OPTIONS = "-c statement_timeout=15000 -c lock_timeout=10000"


def db_errors() -> tuple[type[BaseException], ...]:
    """What "the database is not usable right now" looks like to a caller of the pool."""
    import psycopg
    from psycopg_pool import PoolTimeout

    return (psycopg.Error, PoolTimeout, OSError)


def make_pool(connect_kwargs: Mapping[str, Any], *, name: str, max_size: int = 6,
              options: str = POOL_OPTIONS) -> Any:
    """An AsyncConnectionPool of autocommit connections, created closed.

    Open it with `await pool.open(wait=False)`: it then connects in the background
    and keeps retrying, so a database (or a role core has not created yet) that is
    missing at boot does not stop the process. Every statement runs under a
    statement and lock timeout."""
    from psycopg_pool import AsyncConnectionPool

    kwargs = dict(connect_kwargs)
    kwargs["autocommit"] = True
    kwargs["options"] = options
    quiet_pool_logging()
    return AsyncConnectionPool(
        "", min_size=1, max_size=max_size, open=False, timeout=5.0, reconnect_timeout=30.0,
        kwargs=kwargs, name=name,
    )


async def ping(pool: Any, timeout_s: float = 3.0) -> bool:
    try:
        async with asyncio.timeout(timeout_s):
            async with pool.connection(timeout=timeout_s) as conn:
                await conn.execute("SELECT 1")
        return True
    except (*db_errors(), TimeoutError):
        return False


class _Throttle(logging.Filter):
    """Let one record through per interval. For loggers that repeat during an outage."""

    def __init__(self, interval_s: float) -> None:
        super().__init__()
        self._interval = interval_s
        self._next = 0.0

    def filter(self, record: logging.LogRecord) -> bool:
        now = time.monotonic()
        if now < self._next:
            return False
        self._next = now + self._interval
        return True


_pool_logging_quieted = False


def quiet_pool_logging() -> None:
    """The pool logs every reconnect attempt while the database is down; keep one per 30 s."""
    global _pool_logging_quieted
    if not _pool_logging_quieted:
        logging.getLogger("psycopg.pool").addFilter(_Throttle(30.0))
        _pool_logging_quieted = True


def __getattr__(name: str) -> Any:
    if name == "DB_ERRORS":  # resolved on first use so importing this module needs no driver
        return db_errors()
    raise AttributeError(name)
