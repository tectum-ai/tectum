"""Against a real Postgres: provisioning, grants, migrations, the job queue.

Not part of `make test`. Run with `make test-db`, which starts a throwaway
database (compose project tectum-smoke), points TECTUM_TEST_DB_HOST at it and
removes it afterwards. The superuser password is read from .env, never printed.
"""

import asyncio
import os
import time
from pathlib import Path

import pytest

pytestmark = pytest.mark.db

psycopg = pytest.importorskip("psycopg")

from tectum_common import jobs  # noqa: E402
from tectum_common.db import ModuleDatabase  # noqa: E402
from tectum_core.db import PostgresDatabase  # noqa: E402

REPO = Path(__file__).resolve().parents[2]
HOST = os.environ.get("TECTUM_TEST_DB_HOST", "")
SECRET_A = "itest-secret-a-" + "a" * 40
SECRET_B = "itest-secret-b-" + "b" * 40
ENV = {"DATABASE_HOST": HOST, "DATABASE_PORT": "5432", "DATABASE_NAME": "tectum"}


def superuser_password() -> str:
    # TECTUM_TEST_ENV_FILE: an .env outside the checkout (scripts/ci.sh uses a temporary one).
    env_file = Path(os.environ.get("TECTUM_TEST_ENV_FILE") or REPO / ".env")
    for line in env_file.read_text().splitlines():
        if line.startswith("TECTUM_DB_PASSWORD="):
            return line.partition("=")[2].strip()
    raise RuntimeError(f"TECTUM_DB_PASSWORD not found in {env_file}")


def core_db() -> PostgresDatabase:
    return PostgresDatabase(
        host=HOST, port=5432, user="tectum", password=superuser_password(),
        dbname="tectum", migrations_dir=REPO / "core" / "db",
    )


async def as_module(name: str, secret: str):
    return await ModuleDatabase(name, secret, environ=ENV).connect()


async def scalar(conn, sql, params=None):
    cur = await conn.execute(sql, params)
    return (await cur.fetchone())[0]


@pytest.fixture
async def core():
    """A migrated, provisioned database. Waits for a freshly started server."""
    if not HOST:
        pytest.skip("TECTUM_TEST_DB_HOST is not set (use make test-db)")
    db = core_db()
    deadline = time.monotonic() + 90
    while True:
        try:
            await db.ensure_connected()
            await db.migrate()
            break
        except psycopg.OperationalError:
            await db.close()
            if time.monotonic() > deadline:
                raise
            await asyncio.sleep(1)
    await db.provision({"itest_a": SECRET_A, "itest_b": SECRET_B})
    yield db
    await db.close()


async def test_core_migrations_are_idempotent(core):
    assert await core.migrate() == []
    files = await (await core._conn.execute(
        "SELECT filename FROM core.migrations WHERE module = 'core' ORDER BY 1")).fetchall()
    assert [f[0] for f in files] == [
        "001_core.sql", "002_services_url_nullable.sql", "003_call_log_and_migrations_rls.sql",
    ]
    # every core file is safe to run again from scratch (the db image's init runs them too)
    await core._conn.execute("DELETE FROM core.migrations WHERE module = 'core'")
    assert len(await core.migrate()) == 3
    nullable = await scalar(core._conn,
        "SELECT is_nullable FROM information_schema.columns"
        " WHERE table_schema='core' AND table_name='services' AND column_name='url'")
    assert nullable == "YES"


async def test_provisioning_is_idempotent_and_safe_when_several_boot_at_once(core):
    others = [core_db() for _ in range(4)]
    for db in others:
        await db.ensure_connected()
    try:
        await asyncio.gather(
            *(db.provision({"itest_a": SECRET_A, "itest_b": SECRET_B, "itest_c": "c" * 48})
              for db in [core, *others])
        )
    finally:
        for db in others:
            await db.close()
    roles = await (await core._conn.execute(
        "SELECT rolname, rolsuper, rolcreaterole, rolcreatedb, rolcanlogin FROM pg_roles"
        " WHERE rolname LIKE 'tectum\\_itest\\_%' ORDER BY 1")).fetchall()
    assert roles == [
        ("tectum_itest_a", False, False, False, True),
        ("tectum_itest_b", False, False, False, True),
        ("tectum_itest_c", False, False, False, True),
    ]
    owners = await (await core._conn.execute(
        "SELECT nspname, pg_get_userbyid(nspowner) FROM pg_namespace"
        " WHERE nspname LIKE 'tectum\\_itest\\_%' ORDER BY 1")).fetchall()
    assert owners == [(r[0], r[0]) for r in roles]


async def test_module_role_has_exactly_the_agreed_rights(core):
    conn = await as_module("itest_a", SECRET_A)
    try:
        assert await scalar(conn, "SELECT current_user") == "tectum_itest_a"
        assert await scalar(conn, "SHOW search_path") == "tectum_itest_a, public"

        # its own schema: full control, and unqualified names land there
        await conn.execute("CREATE TABLE IF NOT EXISTS notes (id int, body text, v vector(3))")
        await conn.execute("INSERT INTO notes VALUES (1, 'x', '[1,2,3]')")
        assert await scalar(conn,
            "SELECT schemaname FROM pg_tables WHERE tablename = 'notes'") == "tectum_itest_a"

        # core.jobs: select, insert, update. Not delete.
        job_id = await scalar(conn,
            "INSERT INTO core.jobs (kind, payload) VALUES ('itest.rights', '{}') RETURNING id")
        await conn.execute("UPDATE core.jobs SET priority = 1 WHERE id = %s", (job_id,))
        assert await scalar(conn, "SELECT priority FROM core.jobs WHERE id = %s", (job_id,)) == 1
        # core.migrations: select, insert. Not update or delete.
        await conn.execute(
            "INSERT INTO core.migrations (module, filename) VALUES ('itest_a', '000_probe.sql')"
            " ON CONFLICT DO NOTHING")
        # row-level security: it sees its own rows only, though core's and b's exist
        assert await scalar(conn, "SELECT count(*) FROM core.migrations") >= 1
        assert await scalar(conn,
            "SELECT count(*) FROM core.migrations WHERE module <> 'itest_a'") == 0
        assert await scalar(core._conn,
            "SELECT count(*) FROM core.migrations WHERE module = 'core'") == 3

        denied = [
            "DELETE FROM core.jobs",
            "TRUNCATE core.jobs",
            "UPDATE core.migrations SET filename = 'x'",
            "DELETE FROM core.migrations",
            "INSERT INTO core.migrations (module, filename) VALUES ('itest_b', '999_forged.sql')",
            "INSERT INTO core.migrations (module, filename) VALUES ('core', '999_forged.sql')",
            "ALTER TABLE core.migrations DISABLE ROW LEVEL SECURITY",
            "DROP POLICY module_own_rows ON core.migrations",
            "SELECT 1 FROM core.services",
            "INSERT INTO core.services (name, instance, version, manifest) VALUES ('a','b','c','{}')",
            "SELECT 1 FROM core.call_log",
            "INSERT INTO core.call_log (caller, target, tool, ok, latency_ms) VALUES ('a','b','c',true,1)",
            "CREATE TABLE core.sneaky (id int)",
            "CREATE TABLE public.sneaky (id int)",
            "CREATE TABLE tectum_itest_b.sneaky (id int)",
            "SELECT 1 FROM tectum_itest_b.private",
            "CREATE SCHEMA elsewhere",
            "CREATE ROLE sneaky",
            "ALTER ROLE tectum_itest_b PASSWORD 'x'",
        ]
        other = await as_module("itest_b", SECRET_B)
        await other.execute("CREATE TABLE IF NOT EXISTS private (id int)")
        await other.close()
        for statement in denied:
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                await conn.execute(statement)
    finally:
        await conn.close()


async def test_password_is_the_module_secret_and_follows_it(core):
    with pytest.raises(psycopg.OperationalError):
        await as_module("itest_a", "not-the-secret")
    with pytest.raises(psycopg.OperationalError):
        await as_module("itest_a", SECRET_B)
    rotated = "rotated-secret-" + "r" * 40
    await core.provision({"itest_a": rotated})
    try:
        await (await as_module("itest_a", rotated)).close()
        with pytest.raises(psycopg.OperationalError):
            await as_module("itest_a", SECRET_A)
    finally:
        await core.provision({"itest_a": SECRET_A})
    stored = await scalar(core._conn,
        "SELECT rolpassword FROM pg_authid WHERE rolname = 'tectum_itest_a'")
    assert stored.startswith("SCRAM-SHA-256$") and SECRET_A not in stored


async def test_module_runs_its_own_migrations_as_its_own_role(core, tmp_path):
    (tmp_path / "001_things.sql").write_text(
        "CREATE TABLE things (id bigint PRIMARY KEY, body text);\n"
        "CREATE INDEX things_body_idx ON things (body);\n")
    (tmp_path / "002_more.sql").write_text("ALTER TABLE things ADD COLUMN extra int;")
    runners = [ModuleDatabase("itest_b", SECRET_B, migrations_dir=tmp_path, environ=ENV)
               for _ in range(5)]
    results = await asyncio.gather(*(r.migrate_once() for r in runners))
    assert all(results)
    applied = sorted(name for r in runners for name in r.applied)
    assert applied == ["001_things.sql", "002_more.sql"]  # each exactly once across 5 runners

    again = ModuleDatabase("itest_b", SECRET_B, migrations_dir=tmp_path, environ=ENV)
    assert await again.migrate_once() is True and again.applied == []
    assert await scalar(core._conn,
        "SELECT count(*) FROM core.migrations WHERE module = 'itest_b'") == 2
    assert await scalar(core._conn,
        "SELECT schemaname FROM pg_tables WHERE tablename = 'things'") == "tectum_itest_b"


async def test_a_failing_migration_leaves_nothing_behind(core, tmp_path):
    (tmp_path / "001_ok.sql").write_text("CREATE TABLE half_a (id int);")
    (tmp_path / "002_broken.sql").write_text("CREATE TABLE half_b (id int); SELECT nope();")
    db = ModuleDatabase("itest_c", "c" * 48, migrations_dir=tmp_path, environ=ENV)
    await core.provision({"itest_c": "c" * 48})
    assert await db.migrate_once() is False
    tables = await (await core._conn.execute(
        "SELECT tablename FROM pg_tables WHERE schemaname = 'tectum_itest_c'")).fetchall()
    assert [t[0] for t in tables] == ["half_a"]
    assert await scalar(core._conn,
        "SELECT count(*) FROM core.migrations WHERE module = 'itest_c'") == 1


# -- job queue, as a module role ---------------------------------------------------


@pytest.fixture
async def conn(core):
    c = await as_module("itest_a", SECRET_A)
    yield c
    await c.close()


def kind(name):
    return f"itest.{name}.{time.monotonic_ns()}"


async def test_claim_order_capability_and_run_after(conn):
    k = kind("order")
    low = await jobs.enqueue(conn, k, {"n": 1})
    high = await jobs.enqueue(conn, k, {"n": 2}, priority=5)
    later = await jobs.enqueue(conn, k, {"n": 3}, priority=9, delay_s=3600)
    gpu = await jobs.enqueue(conn, k, {"n": 4}, priority=9, capability="gpu")

    first = await jobs.claim(conn, "w1", [k])
    assert first.id == high and first.state == "running" and first.attempts == 1
    assert first.payload == {"n": 2} and first.claimed_by == "w1"
    assert (await jobs.claim(conn, "w1", [k])).id == low
    assert await jobs.claim(conn, "w1", [k]) is None            # later: not yet; gpu: not ours
    assert (await jobs.claim(conn, "g1", [k], ["cpu", "gpu"])).id == gpu
    assert (await jobs.get(conn, later)).state == "queued"


async def test_concurrent_workers_never_share_a_job(core):
    k = kind("race")
    conns = [await as_module("itest_a", SECRET_A) for _ in range(6)]
    try:
        ids = {await jobs.enqueue(conns[0], k, {}) for _ in range(30)}

        async def drain(c, name):
            got = []
            while (job := await jobs.claim(c, name, [k])) is not None:
                got.append(job.id)
            return got

        taken = [i for part in await asyncio.gather(
            *(drain(c, f"w{n}") for n, c in enumerate(conns))) for i in part]
        assert sorted(taken) == sorted(ids)
    finally:
        for c in conns:
            await c.close()


async def test_complete_and_permanent_failure(conn):
    k = kind("finish")
    a = await jobs.enqueue(conn, k, {})
    b = await jobs.enqueue(conn, k, {})
    await jobs.claim(conn, "w1", [k])
    await jobs.claim(conn, "w1", [k])
    assert await jobs.complete(conn, a, {"answer": 42}, worker="someone-else") is False
    assert await jobs.complete(conn, a, {"answer": 42}, worker="w1") is True
    assert await jobs.complete(conn, a, {"answer": 43}) is False      # already done
    done = await jobs.get(conn, a)
    assert done.state == "done" and done.result == {"answer": 42}

    assert await jobs.fail(conn, b, "bad input: no url") is True
    failed = await jobs.get(conn, b)
    assert failed.state == "failed" and failed.error == "bad input: no url"
    assert await jobs.retry(conn, b, "again") is None                 # failed is terminal
    assert await jobs.claim(conn, "w1", [k]) is None


async def test_retry_requeues_in_the_future_then_goes_dead(conn):
    k = kind("retry")
    job_id = await jobs.enqueue(conn, k, {}, max_attempts=3)
    await jobs.claim(conn, "w1", [k])
    assert await jobs.retry(conn, job_id, "timeout") == "queued"
    job = await jobs.get(conn, job_id)
    assert job.state == "queued" and job.claimed_by is None and job.error == "timeout"
    wait_s = await scalar(conn,
        "SELECT extract(epoch FROM run_after - now()) FROM core.jobs WHERE id = %s", (job_id,))
    assert 3 < wait_s <= 5                                            # backoff, first step
    assert await jobs.claim(conn, "w1", [k]) is None                  # not before run_after

    assert await jobs.retry(conn, job_id, "x") is None                # not running: no-op
    for attempt in (2, 3):
        await conn.execute("UPDATE core.jobs SET run_after = now() WHERE id = %s", (job_id,))
        claimed = await jobs.claim(conn, "w1", [k])
        assert claimed.id == job_id and claimed.attempts == attempt
        state = await jobs.retry(conn, job_id, "timeout", delay_s=0)
        assert state == ("queued" if attempt < 3 else "dead")
    dead = await jobs.get(conn, job_id)
    assert dead.state == "dead" and dead.attempts == 3
    assert await jobs.claim(conn, "w1", [k]) is None


async def test_parent_stays_running_until_children_finish(conn):
    k, ck = kind("parent"), kind("child")
    parent = await jobs.enqueue(conn, k, {})
    await jobs.claim(conn, "api", [k])
    c1 = await jobs.enqueue(conn, ck, {"n": 1}, parent_id=parent)
    c2 = await jobs.enqueue(conn, ck, {"n": 2}, parent_id=parent, max_attempts=1)

    assert await jobs.children_settled(conn, parent) is False
    assert await jobs.complete(conn, parent, {"early": True}) is False
    assert (await jobs.get(conn, parent)).state == "running"

    await jobs.claim(conn, "w1", [ck])
    await jobs.complete(conn, c1, {"ok": 1})
    assert await jobs.complete(conn, parent, {}) is False             # c2 still queued
    await jobs.claim(conn, "w1", [ck])
    assert await jobs.retry(conn, c2, "boom") == "dead"               # a dead child is finished too

    assert await jobs.children_settled(conn, parent) is True
    assert await jobs.complete(conn, parent, {"children": 2}) is True
    assert (await jobs.get(conn, parent)).state == "done"
    assert (await jobs.get(conn, c1)).parent_id == parent


async def test_reaper_returns_silent_jobs_but_never_a_parent(conn):
    k, ck = kind("reap"), kind("reapchild")
    silent = await jobs.enqueue(conn, k, {})
    last_try = await jobs.enqueue(conn, k, {}, max_attempts=1)
    fresh = await jobs.enqueue(conn, k, {})
    parent = await jobs.enqueue(conn, k, {})
    done_parent = await jobs.enqueue(conn, k, {})
    for _ in range(5):
        await jobs.claim(conn, "gone", [k])
    child = await jobs.enqueue(conn, ck, {}, parent_id=parent)
    finished_child = await jobs.enqueue(conn, ck, {}, parent_id=done_parent)
    await conn.execute("UPDATE core.jobs SET state = 'done' WHERE id = %s", (finished_child,))
    # everything but `fresh` was claimed an hour ago
    await conn.execute(
        "UPDATE core.jobs SET claimed_at = now() - interval '1 hour' WHERE id = ANY(%s)",
        ([silent, last_try, parent, done_parent],))

    reaped = dict(await jobs.reap_stale(conn, 600, kinds=[k]))
    assert reaped == {silent: "queued", last_try: "dead"}
    assert (await jobs.get(conn, fresh)).state == "running"
    # parents are left alone whether their children are still going or all finished
    assert (await jobs.get(conn, parent)).state == "running"
    assert (await jobs.get(conn, done_parent)).state == "running"
    assert (await jobs.get(conn, child)).state == "queued"
    assert (await jobs.claim(conn, "w2", [k])).id == silent           # back on the queue now
    assert await jobs.reap_stale(conn, 600, kinds=[k]) == []


# -- call log and pruning, as core ----------------------------------------------------


async def test_call_log_insert_dedupe_query_and_summary(core):
    import uuid

    from tectum_core.calllog import CallFilter, CallRow

    tag = f"itest-{time.monotonic_ns()}"
    now = time.time()
    ids = [uuid.uuid4() for _ in range(4)]
    rows = [
        CallRow(ids[0], now - 40, "claude", tag, "a", True, 100, None, 10, 20),
        CallRow(ids[1], now - 30, "claude", tag, "a", False, 300, "timeout", None, None),
        CallRow(ids[2], now - 20, "hermes", tag, "b", True, 200, None, None, None),
        CallRow(ids[3], now - 10, "hermes", tag, "a", True, 400, None, None, None),
        CallRow(None, now - 5, "hermes", tag, "a", True, 500, None, None, None),
    ]
    assert await core.insert_calls(rows) == 5
    assert await core.insert_calls(rows[:4]) == 0                 # a resent batch stores nothing new
    flt = CallFilter(target=tag)

    page1 = await core.query_calls(flt, 2, None)
    assert [e["latency_ms"] for e in page1] == [500, 400]
    assert page1[1]["event_id"] == str(ids[3]) and abs(page1[1]["at"] - (now - 10)) < 0.01
    page2 = await core.query_calls(flt, 10, (page1[-1]["at"], page1[-1]["id"]))
    assert [e["latency_ms"] for e in page2] == [200, 300, 100]
    assert page2[1]["error_kind"] == "timeout" and page2[2]["bytes_out"] == 20

    assert len(await core.query_calls(CallFilter(target=tag, caller="claude"), 10, None)) == 2
    assert len(await core.query_calls(CallFilter(target=tag, ok=False), 10, None)) == 1
    assert len(await core.query_calls(CallFilter(target=tag, since=now - 25), 10, None)) == 3
    assert len(await core.query_calls(CallFilter(target=tag, since=now - 35, until=now - 15), 10, None)) == 2

    summary = await core.summarize_calls(flt, ("tool",))
    assert summary["total"]["calls"] == 5 and summary["total"]["errors"] == 1
    assert summary["total"]["error_rate"] == 0.2 and summary["truncated"] is False
    a, b = summary["groups"]
    assert (a["tool"], a["calls"], a["errors"]) == ("a", 4, 1) and (b["tool"], b["calls"]) == ("b", 1)
    assert a["latency_ms"] == {"avg": 325.0, "max": 500, "p50": 350.0, "p95": 485.0, "p99": 497.0}
    by_both = await core.summarize_calls(flt, ("caller", "tool"))
    assert [(g["caller"], g["tool"], g["calls"]) for g in by_both["groups"]] == [
        ("claude", "a", 2), ("hermes", "a", 2), ("hermes", "b", 1)]
    empty = await core.summarize_calls(CallFilter(target="nobody-" + tag), ("target",))
    assert empty["total"]["calls"] == 0 and empty["groups"] == []
    assert empty["total"]["latency_ms"]["p50"] is None


async def test_call_log_lane_reports_unavailable_and_recovers(core):
    from tectum_core.calllog import CallFilter
    from tectum_core.db import DatabaseUnavailable

    assert isinstance(await core.query_calls(CallFilter(), 1, None), list)
    await core._read._conn.close()                                # connection dies under us
    assert isinstance(await core.query_calls(CallFilter(), 1, None), list)   # reopened

    dead = PostgresDatabase(host="127.0.0.1", port=1, user="tectum", password="x",
                            dbname="tectum", migrations_dir=REPO / "core" / "db",
                            connect_timeout_s=1)
    with pytest.raises(DatabaseUnavailable):
        await dead.query_calls(CallFilter(), 1, None)


async def test_pruner_deletes_old_finished_jobs_only(core):
    c = core._conn
    k = kind("prune")

    async def job(state, finished_days_ago=None, parent=None):
        return await scalar(c,
            "INSERT INTO core.jobs (kind, payload, state, finished_at, parent_id)"
            " VALUES (%s, '{}', %s, now() - make_interval(days => %s), %s) RETURNING id",
            (k, state, finished_days_ago, parent))

    old = [await job(s, 30) for s in ("done", "failed", "dead")]
    recent = await job("done", 2)
    queued, running = await job("queued"), await job("running")
    live_parent = await job("running")
    child_of_live = await job("done", 30, live_parent)          # parent may still need it
    old_parent = await job("done", 30)
    child_of_old = await job("done", 1, old_parent)             # goes with its parent

    async def left():
        cur = await c.execute("SELECT id FROM core.jobs WHERE kind = %s", (k,))
        return {r[0] for r in await cur.fetchall()}

    assert await core.prune_jobs(14, 2) == 2                    # bounded batch
    assert await core.prune_jobs(14, 100) == 2
    assert await core.prune_jobs(14, 100) == 0
    assert await left() == {recent, queued, running, live_parent, child_of_live}
    assert child_of_old not in await left() and not (set(old) & await left())


async def test_jobs_summary_groups_the_queue(core):
    c = core._conn
    import uuid

    k = f"summary-{uuid.uuid4().hex[:8]}"
    for state, capability in (("queued", "gpu"), ("queued", "gpu"), ("done", "cpu")):
        await c.execute("INSERT INTO core.jobs (kind, payload, state, capability) VALUES (%s, '{}', %s, %s)",
                        (k, state, capability))
    mine = [row for row in await core.summarize_jobs() if row["kind"] == k]
    assert mine == [{"kind": k, "capability": "cpu", "state": "done", "count": 1},
                    {"kind": k, "capability": "gpu", "state": "queued", "count": 2}]


async def test_call_log_pruner(core):
    from tectum_core.calllog import CallFilter, CallRow

    tag = f"itest-prune-{time.monotonic_ns()}"
    now = time.time()
    await core.insert_calls([
        CallRow(None, now - 40 * 86400, "c", tag, "t", True, 1, None, None, None),
        CallRow(None, now - 86400, "c", tag, "t", True, 1, None, None, None),
    ])
    assert await core.prune_call_log(30, 1000) >= 1
    assert len(await core.query_calls(CallFilter(target=tag), 10, None)) == 1


# -- defer, renew, parents, pool (INT-1) -----------------------------------------------


async def test_defer_spends_no_attempt_and_counts_deferrals(conn):
    k = kind("defer")
    job_id = await jobs.enqueue(conn, k, {"n": 1}, max_attempts=2)
    for expected in (1, 2, 3):
        job = await jobs.claim(conn, "w1", [k])
        assert job.id == job_id and job.attempts == 1            # never more than the first try
        assert job.payload.get("deferrals", 0) == expected - 1
        assert await jobs.defer(conn, job_id, 0, worker="w1", reason="model host is off") == expected
    job = await jobs.get(conn, job_id)
    assert (job.state, job.attempts, job.claimed_by, job.error) == ("queued", 0, None, "model host is off")

    assert await jobs.defer(conn, job_id, 0) is None             # not running: nothing happens
    await jobs.claim(conn, "w1", [k])
    assert await jobs.defer(conn, job_id, 0, worker="someone-else") is None
    assert await jobs.defer(conn, job_id, 3600) == 4             # worker optional
    assert await jobs.claim(conn, "w1", [k]) is None             # not before run_after
    wait_s = await scalar(conn,
        "SELECT extract(epoch FROM run_after - now()) FROM core.jobs WHERE id = %s", (job_id,))
    assert 3590 < wait_s <= 3600

    # after any number of deferrals the job still has its full attempts
    await conn.execute("UPDATE core.jobs SET run_after = now() WHERE id = %s", (job_id,))
    await jobs.claim(conn, "w1", [k])
    assert await jobs.retry(conn, job_id, "real failure", delay_s=0) == "queued"
    await jobs.claim(conn, "w1", [k])
    assert await jobs.retry(conn, job_id, "real failure", delay_s=0) == "dead"

    scalar_payload = await jobs.enqueue(conn, k, "just a string")
    await jobs.claim(conn, "w1", [k])
    assert await jobs.defer(conn, scalar_payload, 0) == 0        # nowhere to count; still deferred
    assert (await jobs.get(conn, scalar_payload)).payload == "just a string"


async def test_renew_keeps_a_job_from_the_reaper_and_tells_a_worker_it_lost_it(conn):
    k = kind("renew")
    kept, lost = await jobs.enqueue(conn, k, {}), await jobs.enqueue(conn, k, {})
    await jobs.claim(conn, "w1", [k])
    await jobs.claim(conn, "w2", [k])
    await conn.execute(
        "UPDATE core.jobs SET claimed_at = now() - interval '1 hour' WHERE id = ANY(%s)", ([kept, lost],))
    assert await jobs.renew(conn, kept, "w1") is True
    assert await jobs.renew(conn, kept, "w2") is False           # not w2's job
    assert dict(await jobs.reap_stale(conn, 600, kinds=[k])) == {lost: "queued"}
    assert await jobs.renew(conn, lost, "w2") is False           # reaped: stop working on it
    assert (await jobs.get(conn, kept)).state == "running"
    await jobs.complete(conn, kept, {}, worker="w1")
    assert await jobs.renew(conn, kept, "w1") is False           # finished


async def test_open_parent_and_lock_settled_parents(core, conn):
    pk, ck = kind("req"), kind("src")
    async with conn.transaction():
        parent = await jobs.open_parent(conn, pk, {"q": "x"}, "api", priority=3)
        c1 = await jobs.enqueue(conn, ck, {}, parent_id=parent)
        c2 = await jobs.enqueue(conn, ck, {}, parent_id=parent, max_attempts=1)
    empty = await jobs.open_parent(conn, pk, {}, "api")
    job = await jobs.get(conn, parent)
    assert (job.state, job.claimed_by, job.priority, job.attempts) == ("running", "api", 3, 1)
    assert await jobs.claim(conn, "w", [pk]) is None             # a parent is never on the queue
    await conn.execute(
        "UPDATE core.jobs SET claimed_at = now() - interval '1 day' WHERE id = %s", (parent,))
    # an open parent with no children has no worker either; reaping it is allowed (it has
    # no children), so a caller that opens one must add children or close it at once.
    await jobs.complete(conn, empty, {})
    assert await jobs.reap_stale(conn, 60, kinds=[pk]) == []     # the real parent is left alone

    async with conn.transaction():
        assert await jobs.lock_settled_parents(conn, pk, job_id=parent) == []   # children pending
    await jobs.claim(conn, "w", [ck])
    await jobs.complete(conn, c1, {"ok": 1})
    await jobs.claim(conn, "w", [ck])
    assert await jobs.retry(conn, c2, "boom") == "dead"
    states = await jobs.child_states(conn, parent)
    assert states == {"done": (1, None), "dead": (1, "boom")}

    other = await as_module("itest_a", SECRET_A)
    try:
        async with conn.transaction():
            assert await jobs.lock_settled_parents(conn, pk, job_id=parent) == [parent]
            # a second closer skips the locked row instead of waiting or double-closing
            async with other.transaction():
                assert await jobs.lock_settled_parents(other, pk, job_id=parent) == []
            assert await jobs.fail(conn, parent, "every source failed", result={"sources": 2})
    finally:
        await other.close()
    closed = await jobs.get(conn, parent)
    assert (closed.state, closed.error, closed.result) == ("failed", "every source failed", {"sources": 2})
    async with conn.transaction():
        assert await jobs.lock_settled_parents(conn, pk, job_id=parent) == []


async def test_pool_helper_connects_as_the_module_and_ping_reports_outages(core):
    from tectum_common.db import DB_ERRORS, make_pool, ping

    good = make_pool(ModuleDatabase("itest_a", SECRET_A, environ=ENV).connect_kwargs(), name="itest")
    await good.open(wait=False)
    try:
        assert await ping(good) is True
        async with good.connection() as c:
            assert await scalar(c, "SELECT current_user") == "tectum_itest_a"
            assert await scalar(c, "SHOW statement_timeout") == "15s"
            assert c.autocommit is True
    finally:
        await good.close()

    bad = make_pool({"host": "127.0.0.1", "port": 1, "dbname": "none", "user": "x",
                     "connect_timeout": 1}, name="itest-bad")
    await bad.open(wait=False)                                    # does not block or raise
    try:
        assert await ping(bad, timeout_s=1.0) is False
        with pytest.raises(DB_ERRORS):
            async with bad.connection(timeout=0.5):
                pass
    finally:
        await bad.close()


async def test_core_moves_the_superuser_to_a_rotated_password_with_the_previous_one(core):
    """./tectum secrets rotate db: the database still has the old superuser password; core,
    given the new one and the previous one, logs in with the previous, sets the new (as a
    SCRAM verifier) and goes on with the new. Done on a superuser made for this test."""
    import uuid

    import psycopg
    from psycopg import sql

    from tectum_core.db import PostgresDatabase

    user = f"tectum_rotation_{uuid.uuid4().hex[:8]}"
    old, new = "old-" + uuid.uuid4().hex * 2, "new-" + uuid.uuid4().hex * 2
    ident = sql.Identifier(user)
    conn = core._conn                                    # the superuser's connection
    await conn.execute(sql.SQL("CREATE ROLE {} SUPERUSER LOGIN PASSWORD {}").format(ident, sql.Literal(old)))
    info = conn.info
    where = {"host": info.host, "port": info.port, "dbname": info.dbname, "user": user}
    try:
        db = PostgresDatabase(**{k: where[k] for k in ("host", "port", "user", "dbname")}, password=new,
                              previous_password=old, migrations_dir=REPO / "core" / "db")
        await db.ensure_connected()
        assert db.password_changed is True
        async with await psycopg.AsyncConnection.connect(**where, password=new) as fresh:
            assert (await (await fresh.execute("SELECT current_user")).fetchone())[0] == user
        with pytest.raises(psycopg.OperationalError):
            await psycopg.AsyncConnection.connect(**where, password=old)
        cur = await conn.execute("SELECT rolpassword LIKE 'SCRAM-SHA-256$%%' FROM pg_authid WHERE rolname = %s", (user,))
        assert (await cur.fetchone())[0] is True              # stored hashed, as sent
        await db.close()

        # already moved: the new password works at once and nothing is changed again
        again = PostgresDatabase(**{k: where[k] for k in ("host", "port", "user", "dbname")}, password=new,
                                 previous_password=old, migrations_dir=REPO / "core" / "db")
        await again.ensure_connected()
        assert again.password_changed is False
        await again.close()

        # neither works: the failure is the usual one, nothing is changed
        wrong = PostgresDatabase(**{k: where[k] for k in ("host", "port", "user", "dbname")}, password="nope-" + old,
                                 previous_password="also-" + old, migrations_dir=REPO / "core" / "db")
        with pytest.raises(psycopg.OperationalError):
            await wrong.ensure_connected()
        assert wrong.password_changed is False
        # without a previous password a wrong one is just refused (no rotation in progress)
        plain = PostgresDatabase(**{k: where[k] for k in ("host", "port", "user", "dbname")}, password=old,
                                 migrations_dir=REPO / "core" / "db")
        with pytest.raises(psycopg.OperationalError):
            await plain.ensure_connected()
    finally:
        await conn.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(ident))
