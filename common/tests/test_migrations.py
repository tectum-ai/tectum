"""The runner's logic against a fake connection. Real Postgres is exercised by compose."""

import contextlib

import pytest

from tectum_common.migrations import MigrationError, apply_migrations, discover


class FakeCursor:
    def __init__(self, row):
        self._row = row

    async def fetchone(self):
        return self._row


class FakeConn:
    """Mimics the slice of psycopg.AsyncConnection the runner uses, with rollback."""

    def __init__(self, fail_on=None):
        self.recorded = set()
        self.executed = []
        self.fail_on = fail_on
        self.locks = 0
        self.bootstrapped = 0

    @contextlib.asynccontextmanager
    async def transaction(self):
        snapshot = (set(self.recorded), list(self.executed))
        try:
            yield
        except BaseException:
            self.recorded, self.executed = snapshot
            raise

    async def execute(self, sql, params=None):
        if "pg_advisory_xact_lock" in sql:
            self.locks += 1
        elif sql.startswith("SELECT 1 FROM core.migrations"):
            return FakeCursor((1,) if tuple(params) in self.recorded else None)
        elif sql.startswith("INSERT INTO core.migrations"):
            self.recorded.add(tuple(params))
        elif "CREATE TABLE IF NOT EXISTS core.migrations" in sql:
            self.bootstrapped += 1
        else:
            if self.fail_on and self.fail_on in sql:
                raise RuntimeError("syntax error")
            self.executed.append(sql)
        return FakeCursor(None)


@pytest.fixture
def mig(tmp_path):
    (tmp_path / "002_second.sql").write_text("CREATE TABLE b();")
    (tmp_path / "001_first.sql").write_text("CREATE TABLE a();")
    (tmp_path / "010_tenth.sql").write_text("CREATE TABLE c();")
    (tmp_path / "README.md").write_text("not a migration")
    (tmp_path / "3_bad_name.sql").write_text("SELECT 1;")
    return tmp_path


def test_discover_orders_numerically_and_ignores_other_files(mig):
    assert [p.name for p in discover(mig)] == ["001_first.sql", "002_second.sql", "010_tenth.sql"]
    assert discover(mig / "missing") == []


def test_duplicate_numbers_are_refused(mig):
    (mig / "002_other.sql").write_text("SELECT 1;")
    with pytest.raises(MigrationError, match="duplicate"):
        discover(mig)


async def test_applies_in_order_once(mig):
    conn = FakeConn()
    first = await apply_migrations(conn, "demo", mig)
    assert first == ["001_first.sql", "002_second.sql", "010_tenth.sql"]
    assert conn.executed == ["CREATE TABLE a();", "CREATE TABLE b();", "CREATE TABLE c();"]
    assert await apply_migrations(conn, "demo", mig) == []
    assert len(conn.executed) == 3
    assert conn.locks >= 3  # every transaction takes the advisory lock
    assert conn.bootstrapped == 0  # a module never tries to create core.migrations


async def test_only_core_bootstraps_the_migrations_table(mig):
    conn = FakeConn()
    await apply_migrations(conn, "core", mig, bootstrap=True)
    assert conn.bootstrapped == 1


async def test_only_new_files_run_later_and_modules_are_separate(mig):
    conn = FakeConn()
    await apply_migrations(conn, "demo", mig)
    (mig / "011_more.sql").write_text("CREATE TABLE d();")
    assert await apply_migrations(conn, "demo", mig) == ["011_more.sql"]
    assert len(await apply_migrations(conn, "other", mig)) == 4


async def test_failed_file_is_not_recorded_and_stops_the_run(mig):
    conn = FakeConn(fail_on="TABLE b")
    with pytest.raises(RuntimeError):
        await apply_migrations(conn, "demo", mig)
    assert conn.recorded == {("demo", "001_first.sql")}
    conn.fail_on = None
    assert await apply_migrations(conn, "demo", mig) == ["002_second.sql", "010_tenth.sql"]
