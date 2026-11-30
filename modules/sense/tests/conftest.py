"""Fixtures. Tests that need Postgres are marked `db`: `make test` skips them and
`make test-db` runs them against a throwaway database, provisioned by core's own
code exactly as in production (role tectum_sense, password = the module secret)."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path

import pytest

from tectum_common.db import make_pool
from tectum_sense.testing import DB_ENV, DB_HOST, MODULE_SECRET, REPO, superuser_kwargs

MIGRATIONS = Path(__file__).resolve().parent.parent / "migrations"


@pytest.hookimpl(tryfirst=True)
def pytest_collection_modifyitems(items):
    for item in items:
        if "sense_pool" in getattr(item, "fixturenames", ()):
            item.add_marker(pytest.mark.db)


async def _provision() -> None:
    import psycopg
    from tectum_common.db import ModuleDatabase
    from tectum_core.db import PostgresDatabase

    kw = superuser_kwargs()
    core = PostgresDatabase(host=kw["host"], port=kw["port"], user=kw["user"],
                            password=kw["password"], dbname=kw["dbname"],
                            migrations_dir=REPO / "core" / "db")
    deadline = time.monotonic() + 90
    while True:  # the server may still be starting
        try:
            await core.ensure_connected()
            await core.migrate()
            break
        except psycopg.OperationalError:
            await core.close()
            if time.monotonic() > deadline:
                raise
            await asyncio.sleep(1)
    await core.provision({"sense": MODULE_SECRET})
    await core.close()
    module_db = ModuleDatabase("sense", MODULE_SECRET, migrations_dir=MIGRATIONS, environ=DB_ENV)
    assert await module_db.migrate_once(), "sense migrations did not apply as the module role"


@pytest.fixture(scope="session")
def _sense_provisioned() -> bool:
    if not DB_HOST:
        pytest.skip("TECTUM_TEST_DB_HOST is not set (use make test-db)")
    asyncio.run(_provision())
    return True


@pytest.fixture
async def sense_pool(_sense_provisioned):
    """A pool logged in as the module's own role, on an empty events table."""
    from tectum_common.db import ModuleDatabase

    pool = make_pool(ModuleDatabase("sense", MODULE_SECRET, environ=DB_ENV).connect_kwargs(),
                     name="tectum-sense-test",
                     max_size=8)
    await pool.open(wait=True, timeout=10)
    async with pool.connection() as conn:
        await conn.execute("TRUNCATE tectum_sense.events RESTART IDENTITY")
    try:
        yield pool
    finally:
        await pool.close()
