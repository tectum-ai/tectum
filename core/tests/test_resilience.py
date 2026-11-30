"""Core keeps working with the database down and catches up when it returns."""

import httpx
from fastapi.testclient import TestClient

from tectum_common import Manifest, create_module_app
from tectum_core.registry import Registry

from .conftest import ADMIN, SECRETS, bearer, manifest


def beat(client, name="fetch"):
    return client.post(
        "/registry/heartbeat",
        json={"manifest": manifest(name), "health": {"ok": True, "degraded": []}},
        headers=bearer(client, name),
    )


async def test_database_down_core_still_serves_then_catches_up(app, db):
    keeper = app.state.keeper
    db.down = True
    with TestClient(app) as client:
        assert await keeper.cycle() is False
        health = client.get("/health")
        assert health.status_code == 200
        assert health.json()["ok"] is True and health.json()["degraded"] == ["db"]

        # tokens, heartbeat, listing and config all work with no database
        assert beat(client).status_code == 200
        listing = client.get("/registry", headers=ADMIN).json()
        assert {s["name"] for s in listing["services"]} == {"core", "fetch"}
        assert listing["persisted"] is False
        assert client.get("/config/fetch", headers=ADMIN).status_code == 200

        for _ in range(5):
            assert await keeper.cycle() is False
        assert db.rows == {} and db.migrate_calls == 0 and db.provisioned == []
        assert keeper.next_delay() <= 60

        db.down = False
        assert await keeper.cycle() is True
        assert db.migrated == {"001_core.sql"} and keeper.applied == ["001_core.sql"]
        assert db.provisioned == [["fetch", "gateway", "memory", "pulse"]]
        assert set(db.rows) == {("core", "core-test"), ("fetch", "fetch")}
        assert client.get("/health").json()["degraded"] == []
        assert client.get("/registry", headers=ADMIN).json()["persisted"] is True


async def test_keeper_backoff_is_capped(app, db):
    keeper = app.state.keeper
    db.down = True
    for _ in range(40):
        await keeper.cycle()
        assert keeper.next_delay() <= 60
    assert keeper.next_delay() >= 30
    assert db.closed == 40  # the broken connection is dropped every time


async def test_migrations_and_roles_once_per_connection_and_writes_are_retried(app, db):
    keeper = app.state.keeper
    with TestClient(app) as client:
        await keeper.cycle()
        await keeper.cycle()
        assert db.migrate_calls == 1 and len(db.provisioned) == 1
        beat(client)
        db.down = True
        await keeper.cycle()
        assert ("fetch", "fetch") not in db.rows
        db.down = False
        await keeper.cycle()
        assert ("fetch", "fetch") in db.rows
        # after an outage (the database may have been wiped) both are redone
        assert db.migrate_calls == 2 and len(db.provisioned) == 2


async def test_registry_survives_a_core_restart(make_core, db):
    first = make_core()
    with TestClient(first) as client:
        beat(client, "memory")
        await first.state.keeper.cycle()

    second = make_core()
    await second.state.keeper.cycle()
    with TestClient(second) as client:
        names = {s["name"] for s in client.get("/registry", headers=ADMIN).json()["services"]}
    assert names == {"core", "memory"}


def test_down_after_three_missed_heartbeats_and_forgotten_later():
    now = [1000.0]
    reg = Registry(heartbeat_interval_s=30, down_after_missed=3, forget_after_s=3600,
                   clock=lambda: now[0])
    rec = reg.heartbeat(Manifest(name="fetch", version="1", port=4730), {"ok": True},
                        instance="a", url="u")
    now[0] += 89
    assert reg.status(rec) == "up"
    now[0] += 2
    assert reg.status(rec) == "down" and reg.list()[0]["status"] == "down"
    assert reg.prune() == []
    now[0] += 3600
    assert reg.prune() == [("fetch", "a")] and reg.list() == []


def _restart_world(forget_replaced_after_s=600):
    now = [1000.0]
    reg = Registry(heartbeat_interval_s=30, down_after_missed=3, forget_after_s=86400,
                   forget_replaced_after_s=forget_replaced_after_s, clock=lambda: now[0])
    fetch = Manifest(name="fetch", version="1", port=4730)

    def beat(instance, url="http://fetch:4730", name="fetch", health=None):
        m = fetch if name == "fetch" else Manifest(name=name, version="1", port=4740)
        return reg.heartbeat(m, health or {"ok": True}, instance=instance, url=url)
    return reg, now, beat


def test_replaced_instances_are_forgotten_after_their_own_age():
    reg, now, beat = _restart_world()
    beat("fetch-old")
    beat("worker-old", url=None)
    beat("memory-gone", url="http://memory:4740", name="memory")   # down, nothing replaced it
    now[0] += 120                                                    # all three are down now
    beat("fetch-new")                                                # the restarted containers
    beat("worker-new", url=None)
    assert reg.replaced(reg._records[("fetch", "fetch-old")])
    assert reg.replaced(reg._records[("fetch", "worker-old")])
    assert not reg.replaced(reg._records[("memory", "memory-gone")])
    assert not reg.replaced(reg._records[("fetch", "fetch-new")])
    assert reg.prune() == []                                         # not old enough yet
    now[0] += 500
    beat("fetch-new")
    beat("worker-new", url=None)
    assert sorted(reg.prune()) == [("fetch", "fetch-old"), ("fetch", "worker-old")]
    left = {(s["instance"], s["status"]) for s in reg.list()}
    assert left == {("fetch-new", "up"), ("worker-new", "up"), ("memory-gone", "down")}


def test_live_instances_are_never_pruned_whatever_the_age():
    reg, now, beat = _restart_world(forget_replaced_after_s=60)
    beat("fetch-a", health={"ok": True, "degraded": ["db"]})            # degraded
    beat("fetch-b")                                                     # up, same address
    beat("fetch-c", health={"ok": False})                               # unhealthy
    for _ in range(200):                                                # keep them beating for days
        now[0] += 25
        beat("fetch-a", health={"ok": True, "degraded": ["db"]})
        beat("fetch-b")
        beat("fetch-c", health={"ok": False})
        assert reg.prune() == []
    assert {s["status"] for s in reg.list()} == {"up", "degraded", "unhealthy"}


def test_an_instance_replaced_at_another_address_or_by_an_older_one_is_not_replaced():
    reg, now, beat = _restart_world()
    beat("fetch-new")
    now[0] += 120
    beat("fetch-old")                       # seen after the other: the other is the stale one
    now[0] += 120
    beat("fetch-old")
    beat("fetch-elsewhere", url="http://fetch-2:4730")
    assert reg.replaced(reg._records[("fetch", "fetch-new")])
    assert not reg.replaced(reg._records[("fetch", "fetch-old")])
    reg2, now2, beat2 = _restart_world()
    beat2("fetch-a")
    now2[0] += 120
    beat2("fetch-b", url="http://fetch-2:4730")   # live, but at another address
    assert not reg2.replaced(reg2._records[("fetch", "fetch-a")])
    now2[0] += 1000
    beat2("fetch-b", url="http://fetch-2:4730")
    assert reg2.prune() == []                       # waits for forget_after_s


async def test_keeper_deletes_pruned_replaced_rows_and_the_age_comes_from_config(make_core, db, config_path):
    config_path.write_text(config_path.read_text().replace(
        "core: {token_ttl_s: 120, token_max_ttl_s: 600}",
        "core: {token_ttl_s: 120, token_max_ttl_s: 600, forget_replaced_after_s: 300}"))
    app = make_core()
    registry, keeper = app.state.registry, app.state.keeper
    assert registry.forget_replaced_after_s == 300
    now = [10_000.0]
    registry._clock = lambda: now[0]
    m = Manifest(name="fetch", version="1", port=4730)
    registry.heartbeat(m, {"ok": True}, instance="fetch-old", url="http://fetch:4730")
    assert await keeper.cycle() is True and ("fetch", "fetch-old") in db.rows
    now[0] += 400
    registry.heartbeat(m, {"ok": True}, instance="fetch-new", url="http://fetch:4730")
    assert await keeper.cycle() is True
    assert ("fetch", "fetch-old") not in db.rows and ("fetch", "fetch-new") in db.rows
    assert [s["instance"] for s in registry.list("fetch")] == ["fetch-new"]


def test_forget_replaced_after_s_defaults_to_a_day(app):
    assert app.state.registry.forget_replaced_after_s == 86400


async def test_module_built_on_tectum_common_registers_with_core_end_to_end(app):
    """A real module app heartbeats into a real core app over an in-process transport."""
    with TestClient(app) as core_client:
        to_core = httpx.AsyncClient(transport=httpx.ASGITransport(app=app))
        module = create_module_app(
            Manifest(name="fetch", version="0.9.0", port=4730, schema="tectum_fetch"),
            secret=SECRETS["fetch"], core_url="http://core", http_client=to_core,
            config_defaults={"workers": 1, "per_host_rps": 1},
            environ={"TECTUM_FETCH__PER_HOST_RPS": "3"},
            instance="fetch-abc", configure_logging=False, heartbeat_interval_s=3600,
        )
        with TestClient(module) as module_client:
            rt = module.state.tectum
            assert await rt.heartbeater.beat_once() is True
            assert module_client.get("/health").json()["degraded"] == []
            # defaults -> core's tectum.yaml section -> env override
            assert rt.config.value["workers"] == 2 and rt.config.value["per_host_rps"] == 3
            # a core-issued token for this module opens its protected routes
            token = core_client.post(
                "/token", json={"aud": "fetch"},
                headers={"Authorization": f"Bearer {SECRETS['pulse']}"},
            ).json()["token"]
            assert rt.auth.authenticate(f"Bearer {token}").sub == "pulse"
            # the module can read shared sections, with endpoints resolved
            models = await rt.core_config("models")
            assert models["embed"]["endpoint"]["url"] == "http://models.test:11434"

        listed = core_client.get("/registry/fetch", headers=ADMIN).json()["services"][0]
        assert listed["instance"] == "fetch-abc" and listed["version"] == "0.9.0"
        assert listed["status"] == "up" and listed["url"] == "http://fetch:4730"
        await to_core.aclose()


# -- pruning ---------------------------------------------------------------------------


async def test_finished_jobs_are_pruned_by_retention_at_most_hourly(make_core, db, config_path):
    app = make_core()
    keeper = app.state.keeper
    now = [0.0]
    keeper._clock = lambda: now[0]
    await keeper.cycle()
    assert db.prune_calls == [("jobs", 14, 5000)]         # default retention; call log off by default
    await keeper.cycle()
    assert len(db.prune_calls) == 1                       # not again this hour
    now[0] += 3601
    await keeper.cycle()
    assert len(db.prune_calls) == 2


async def test_pruner_keeps_going_while_batches_come_back_full(make_core, db):
    keeper = make_core().state.keeper
    keeper._clock = lambda: 0.0
    db.prune_results = [5000, 5000, 12]
    for _ in range(5):
        await keeper.cycle()
    assert len(db.prune_calls) == 3 and keeper.pruned["jobs"] == 10012


async def test_retention_comes_from_tectum_yaml_and_zero_turns_it_off(make_core, db, config_path):
    import os

    config_path.write_text("core: {jobs_retention_days: 0, call_log_retention_days: 30}\n")
    os.utime(config_path, ns=(5, 5))
    keeper = make_core().state.keeper
    await keeper.cycle()
    assert db.prune_calls == [("call_log", 30, 5000)]


async def test_pruning_waits_for_the_database(make_core, db):
    keeper = make_core().state.keeper
    db.down = True
    await keeper.cycle()
    assert db.prune_calls == []
    db.down = False
    await keeper.cycle()
    assert len(db.prune_calls) == 1
