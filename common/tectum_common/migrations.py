"""Idempotent migrations runner (contract section 6).

Numbered SQL files (`001_name.sql`, `002_name.sql`, ...) are applied in order, each
in its own transaction together with its row in core.migrations, so a file is
either fully applied and recorded or not at all. A transaction-scoped advisory
lock serialises concurrent runners (several replicas booting at once).

Takes any psycopg 3 AsyncConnection; this package does not depend on psycopg.
"""

from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import Any

log = logging.getLogger("tectum.migrations")

FILE_RE = re.compile(r"^(\d{3,})_[a-z0-9_]+\.sql$")
_LOCK_KEY = 4700001  # arbitrary, shared by every Tectum runner (contract section 6)

_BOOTSTRAP = """
CREATE SCHEMA IF NOT EXISTS core;
CREATE TABLE IF NOT EXISTS core.migrations (
    module      text        NOT NULL,
    filename    text        NOT NULL,
    applied_at  timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (module, filename)
);
"""


class MigrationError(RuntimeError):
    pass


def discover(directory: str | Path) -> list[Path]:
    """Migration files in apply order. Rejects duplicate numbers; ignores other files."""
    root = Path(directory)
    if not root.is_dir():
        return []
    found: dict[int, Path] = {}
    for path in root.iterdir():
        match = FILE_RE.match(path.name)
        if not match or not path.is_file():
            continue
        number = int(match.group(1))
        if number in found:
            raise MigrationError(
                f"duplicate migration number {number}: {found[number].name} and {path.name}"
            )
        found[number] = path
    return [found[n] for n in sorted(found)]


async def apply_migrations(
    conn: Any, module: str, directory: str | Path, *, bootstrap: bool = False
) -> list[str]:
    """Apply pending migrations for `module`. Returns the filenames applied now.

    Safe to call on every boot and from several processes at once. `bootstrap`
    creates core.migrations if it is missing; only core, which owns it, sets that.
    A module's role may only read and insert rows there.
    """
    files = discover(directory)
    if bootstrap:
        async with conn.transaction():
            await conn.execute("SELECT pg_advisory_xact_lock(%s)", (_LOCK_KEY,))
            await conn.execute(_BOOTSTRAP)
    applied: list[str] = []
    for path in files:
        sql = path.read_text(encoding="utf-8")
        async with conn.transaction():
            await conn.execute("SELECT pg_advisory_xact_lock(%s)", (_LOCK_KEY,))
            cur = await conn.execute(
                "SELECT 1 FROM core.migrations WHERE module = %s AND filename = %s",
                (module, path.name),
            )
            if await cur.fetchone() is not None:
                continue
            if sql.strip():
                await conn.execute(sql)
            await conn.execute(
                "INSERT INTO core.migrations (module, filename) VALUES (%s, %s)",
                (module, path.name),
            )
        applied.append(path.name)
        log.info("migration applied", extra={"migration_module": module, "file": path.name})
    return applied
