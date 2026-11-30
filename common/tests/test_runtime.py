"""Portless workers and boot-time migrations."""

import asyncio
import contextlib
import os

import httpx
from fastapi.testclient import TestClient

from tectum_common import Manifest, create_module_app, run_worker
from tectum_common.db import ModuleDatabase

SECRET = "demo-module-secret-for-unit-tests"


def dead_core() -> httpx.AsyncClient:
    def handler(request):
        raise httpx.ConnectError("down", request=request)

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


async def test_worker_runs_without_http_and_advertises_no_url(tmp_path):
    manifest = Manifest(name="fetch", version="0.1.0", port=4730)
    async with run_worker(
        manifest, secret=SECRET, http_client=dead_core(),
        environ={"TECTUM_HEARTBEAT_FILE": str(tmp_path / "hb")},
        instance="fetch-worker-1", configure_logging=False, heartbeat_interval_s=3600,
    ) as rt:
        assert rt.advertise_url is None and rt.instance == "fetch-worker-1"
        assert rt.heartbeater is not None
        health = await rt.health()
        assert health["ok"] is True and health["degraded"] == ["core"]
    assert rt._tasks == []


def test_advertise_url_defaults_and_overrides():
    m = Manifest(name="fetch", version="0.1.0", port=4730)
    kw = dict(secret=SECRET, configure_logging=False)
    assert create_module_app(m, environ={}, **kw).state.tectum.advertise_url == "http://fetch:4730"
    env = {"TECTUM_ADVERTISE_URL": "http://elsewhere:9"}
    assert create_module_app(m, environ=env, **kw).state.tectum.advertise_url == "http://elsewhere:9"
    portless = Manifest(name="fetch", version="0.1.0", port=None)
    assert create_module_app(portless, environ={}, **kw).state.tectum.advertise_url is None


class FakeConn:
    def __init__(self, log):
        self.log = log
        self.recorded = set()

    @contextlib.asynccontextmanager
    async def transaction(self):
        yield

    async def execute(self, sql, params=None):
        class Cur:
            async def fetchone(self_inner):
                return None

        self.log.append(sql)
        return Cur()

    async def close(self):
        self.log.append("close")


def test_module_database_connects_as_its_own_role(tmp_path):
    db = ModuleDatabase("fetch", SECRET, migrations_dir=tmp_path,
                        environ={"DATABASE_HOST": "pg", "DATABASE_PORT": "6543"})
    kw = db.connect_kwargs()
    assert kw["user"] == "tectum_fetch" and kw["password"] == SECRET
    assert (kw["host"], kw["port"], kw["dbname"]) == ("pg", 6543, "tectum")
    assert db.schema == "tectum_fetch" and kw["connect_timeout"] > 0


async def test_migrations_retry_until_the_database_is_there(tmp_path):
    (tmp_path / "001_init.sql").write_text("CREATE TABLE things();")
    log, state, slept = [], {"up": False}, []

    async def connector():
        if not state["up"]:
            raise ConnectionRefusedError("no database yet")
        return FakeConn(log)

    db = ModuleDatabase("fetch", SECRET, migrations_dir=tmp_path, environ={}, connector=connector)
    assert await db.migrate_once() is False and db.migrated is False

    async def sleep(delay):
        slept.append(delay)
        if len(slept) == 4:
            state["up"] = True

    await db.run_until_migrated(sleep=sleep)
    assert db.migrated and db.applied == ["001_init.sql"]
    assert all(d <= 60 for d in slept) and len(slept) == 4
    assert "CREATE TABLE things();" in log and log[-1] == "close"
    # the module's runner must not try to create core.migrations
    assert not any("CREATE TABLE IF NOT EXISTS core.migrations" in s for s in log)


def test_module_with_migrations_starts_with_db_down_and_reports_it(tmp_path):
    (tmp_path / "001_init.sql").write_text("SELECT 1;")
    app = create_module_app(
        Manifest(name="fetch", version="0.1.0", port=4730), secret=SECRET,
        migrations_dir=tmp_path, http_client=dead_core(), configure_logging=False,
        environ={"DATABASE_HOST": "127.0.0.1", "DATABASE_PORT": "1"},
    )
    with TestClient(app) as client:
        resp = client.get("/health")
        assert resp.status_code == 200
        assert resp.json()["ok"] is True and resp.json()["degraded"] == ["core", "db"]


# -- heartbeat file: the healthcheck of a worker with no port -------------------------


async def test_worker_keeps_a_heartbeat_file_fresh_even_with_core_down(tmp_path, monkeypatch):
    from tectum_common import healthcheck, runtime

    monkeypatch.setattr(runtime, "HEARTBEAT_FILE_INTERVAL_S", 0.01)
    hb = tmp_path / "hb"
    manifest = Manifest(name="fetch", version="0.1.0", port=None)
    assert healthcheck.main(["--file", str(hb)]) == 1          # not started yet
    async with run_worker(
        manifest, secret=SECRET, http_client=dead_core(), environ={},
        heartbeat_file=hb, configure_logging=False, heartbeat_interval_s=3600,
    ) as rt:
        assert hb.exists()                                      # written at start
        assert (await rt.health())["degraded"] == ["core"]      # degraded, still healthy
        assert healthcheck.main(["--file", str(hb)]) == 0
        os.utime(hb, (1, 1))                                    # pretend it went stale
        assert healthcheck.main(["--file", str(hb)]) == 1
        await asyncio.sleep(0.1)                                # the loop refreshes it
        assert healthcheck.main(["--file", str(hb)]) == 0


async def test_heartbeat_file_goes_stale_when_the_worker_is_not_ok(tmp_path, monkeypatch):
    from tectum_common import healthcheck, runtime

    monkeypatch.setattr(runtime, "HEARTBEAT_FILE_INTERVAL_S", 0.01)
    hb = tmp_path / "hb"
    state = {"ok": True}
    async with run_worker(
        Manifest(name="fetch", version="0.1.0", port=None), secret=SECRET,
        health=lambda: {"ok": state["ok"], "degraded": []}, http_client=dead_core(),
        environ={}, heartbeat_file=hb, configure_logging=False, heartbeat_interval_s=3600,
    ):
        state["ok"] = False
        os.utime(hb, (1, 1))
        await asyncio.sleep(0.1)
        assert healthcheck.main(["--file", str(hb), "--max-age", "30"]) == 1
        state["ok"] = True
        await asyncio.sleep(0.1)
        assert healthcheck.main(["--file", str(hb), "--max-age", "30"]) == 0


async def test_unwritable_heartbeat_file_does_not_stop_the_worker(tmp_path):
    async with run_worker(
        Manifest(name="fetch", version="0.1.0", port=None), secret=SECRET,
        http_client=dead_core(), environ={}, heartbeat_file=tmp_path / "no" / "such" / "dir" / "hb",
        configure_logging=False, heartbeat_interval_s=3600,
    ) as rt:
        assert (await rt.health())["ok"] is True


def test_healthcheck_command(tmp_path, monkeypatch):
    from tectum_common import healthcheck

    hb = tmp_path / "hb"
    hb.write_text("x")
    assert healthcheck.file_is_fresh(str(hb), 45) is True
    assert healthcheck.file_is_fresh(str(hb), 45, now=hb.stat().st_mtime + 46) is False
    assert healthcheck.file_is_fresh(str(tmp_path / "missing"), 45) is False
    monkeypatch.setenv("TECTUM_HEARTBEAT_FILE", str(hb))
    assert healthcheck.main([]) == 0
    assert healthcheck.main(["--url", "http://127.0.0.1:1/health"]) == 1   # nothing listening


def test_pool_helpers_are_importable_without_touching_the_driver_until_used():
    import tectum_common.db as db

    assert callable(db.make_pool) and callable(db.ping)
    errors = db.DB_ERRORS                      # resolved lazily
    assert OSError in errors and len(errors) == 3
    pool = db.make_pool({"host": "127.0.0.1", "port": 1, "dbname": "x"}, name="unit", max_size=2)
    assert pool.closed and pool.name == "unit" and pool.max_size == 2
    assert pool.kwargs["autocommit"] is True and "statement_timeout" in pool.kwargs["options"]


async def test_a_module_says_so_when_core_cannot_serve_its_config():
    """core answers 503 when tectum.yaml is unreadable. A module then runs on its defaults:
    it must say so under degraded (the gateway once ran with no targets and said nothing)."""
    import json as _json

    from tectum_common import ModuleRuntime

    state = {"config": 503}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/token":
            return httpx.Response(200, json={"token": "t", "expires_at": 10**10, "ttl_s": 300})
        if request.url.path == "/config/fetch":
            if state["config"] == 503:
                return httpx.Response(503, json={"detail": "config unavailable: permission_denied"})
            return httpx.Response(200, json={"name": "fetch", "config": {"workers": 9}, "present": True})
        return httpx.Response(404)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    rt = ModuleRuntime(Manifest(name="fetch", version="0.1.0", port=4730), secret=SECRET,
                       http_client=client, heartbeat=False, environ={}, configure_logging=False,
                       config_defaults={"workers": 2})
    await rt.start()
    try:
        assert await rt.config.refresh(client, rt.core_url, "t") is False
        health = await rt.health()
        assert "config" in health["degraded"] and rt.config.get("workers") == 2
        assert health["config_problem"] == "core answered 503: config unavailable: permission_denied"
        state["config"] = 200                           # the file is readable again
        assert await rt.config.refresh(client, rt.core_url, "t") is True
        health = await rt.health()
        assert "config" not in health["degraded"] and "config_problem" not in health
        assert rt.config.get("workers") == 9
        assert _json.dumps(health)                       # still a plain JSON body
    finally:
        await rt.stop()
        await client.aclose()
