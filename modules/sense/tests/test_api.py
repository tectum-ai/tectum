"""Intake to storage to query, over UDP, HTTP and MCP, against the throwaway Postgres."""

import asyncio
import socket
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import psycopg
import pytest

from tectum_sense import store
from tectum_sense.api import create_app
from tectum_sense.config import Env
from tectum_sense.testing import BASE_ENV, MODULE_SECRET, test_token as make_token

MIGRATIONS = str(Path(__file__).resolve().parent.parent / "migrations")
ENVIRON = {**BASE_ENV, "TECTUM_SENSE__VENDOR_PARSERS": '["unifi"]',
           "TECTUM_SENSE__BATCH_WAIT_MS": "20"}

LINES = [
    b"<34>1 %(now)s gw1 sshd 4242 - - Failed password for root from 203.0.113.9 port 4022",
    b"<38>1 %(now)s gw1 ids - - - [EVT_IPS_IpsAlert] ET MALWARE beacon 198.51.100.9 -> 203.0.113.3",
    b"<13>1 %(now)s ap-attic hostapd 812 - - wlan0: STA associated",
    b"<12>1 %(now)s fw1 kernel - - - IN=eth0 SRC=198.51.100.20 DST=203.0.113.5 DROP",
    b"<30>1 %(now)s store1 cron - - - backup job finished",
    b"<11>1 %(now)s store1 smartd - - - disk sdb reports failing sectors",
]


class Harness:
    def __init__(self, app, client):
        self.app, self.client = app, client
        self.auth = {"Authorization": f"Bearer {make_token()}"}
        self.intake, self.service = app.state.intake, app.state.service

    async def send_udp(self, lines):
        now = datetime.now(timezone.utc).isoformat().encode()
        port = self.intake.listening[1]
        sender = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        for line in lines:
            sender.sendto(line.replace(b"%(now)s", now), ("127.0.0.1", port))
        sender.close()
        expected = self.intake.stats.received + len(lines)
        for _ in range(300):
            if self.intake.stats.received >= expected:
                break
            await asyncio.sleep(0.01)
        assert await self.intake.drain(5)

    async def rpc(self, name, args):
        resp = await self.client.post("/mcp", headers=self.auth, json={
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": name, "arguments": args}})
        return resp.json()["result"]


@pytest.fixture
async def api(sense_pool):
    # A real UDP socket on a free port of the loopback interface.
    env = Env(migrations_dir=MIGRATIONS, syslog_host="127.0.0.1", syslog_port=0, workers=2,
              queue_max=500)
    app = create_app(env, environ=ENVIRON, pool=sense_pool, background=False, heartbeat=False,
                     listen=False)
    async with app.router.lifespan_context(app):
        await app.state.intake.stop()
        await app.state.intake.start("127.0.0.1", 0)
        await app.state.tectum.db.migrate_once()
        await app.state.service.check_db()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url="http://sense.test") as client:
            yield Harness(app, client)


async def test_contract_endpoints_and_auth(api):
    health = await api.client.get("/health")
    assert health.status_code == 200 and health.json()["ok"] is True and health.json()["degraded"] == []
    assert health.json()["intake"]["listening"] is True and health.json()["intake"]["queue_max"] == 500
    manifest = (await api.client.get("/manifest")).json()
    assert manifest["name"] == "sense" and manifest["schema"] == "tectum_sense"
    for method, path in (("POST", "/events"), ("GET", "/events"), ("GET", "/events/alerts"),
                         ("GET", "/events/stats"), ("GET", "/events/1"), ("POST", "/mcp")):
        for headers in ({}, {"Authorization": "Bearer " + make_token(aud="fetch")},
                        {"Authorization": "Bearer " + make_token(secret="other-secret-" + "x" * 30)},
                        {"Authorization": "Bearer " + MODULE_SECRET}):
            resp = await api.client.request(method, path, headers=headers, json={"message": "m"})
            assert resp.status_code == 401, (path, headers)


async def test_syslog_datagrams_are_parsed_stored_and_queryable(api):
    await api.send_udp(LINES)
    got = (await api.client.get("/events", headers=api.auth)).json()
    assert got["count"] == 6 and got["next_before_id"] is None
    by_host = {}
    for event in got["events"]:
        by_host.setdefault(event["host"], []).append(event)
    ssh = next(e for e in by_host["gw1"] if e["app"] == "sshd")
    assert (ssh["severity"], ssh["subsystem"], ssh["src_addr"], ssh["origin"]) == (
        "critical", "auth", "203.0.113.9", "syslog")
    assert ssh["source_addr"].startswith("127.0.0.1:") and "raw" not in ssh
    assert ssh["message"] == "Failed password for root from 203.0.113.9 port 4022"
    ids = next(e for e in by_host["gw1"] if e["app"] == "ids")
    assert (ids["event_key"], ids["subsystem"], ids["severity"]) == ("EVT_IPS_IpsAlert", "ids", "medium")
    fw = by_host["fw1"][0]
    assert (fw["subsystem"], fw["src_addr"], fw["dst_addr"], fw["severity"]) == (
        "firewall", "198.51.100.20", "203.0.113.5", "medium")

    async def ids_of(**params):
        resp = await api.client.get("/events", headers=api.auth, params=params)
        assert resp.status_code == 200, resp.text
        return sorted(e["message"][:12] for e in resp.json()["events"])

    assert await ids_of(host="store1") == ["backup job f", "disk sdb rep"]
    assert await ids_of(subsystem="wireless") == ["wlan0: STA a"]
    assert await ids_of(severity="high") == ["disk sdb rep"]
    assert await ids_of(min_severity="high") == ["Failed passw", "disk sdb rep"]
    assert await ids_of(q="password root") == ["Failed passw"]
    assert await ids_of(q="failing", host="store1", min_severity="medium") == ["disk sdb rep"]
    assert await ids_of(q="nothingmatches") == [] and len(await ids_of(minutes=5)) == 6
    future = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
    past = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    assert await ids_of(since=future) == [] and len(await ids_of(since=past, until=future)) == 6

    page1 = (await api.client.get("/events", headers=api.auth, params={"limit": 4})).json()
    page2 = (await api.client.get("/events", headers=api.auth,
                                  params={"limit": 4, "before_id": page1["next_before_id"]})).json()
    assert page1["count"] == 4 and page2["count"] == 2 and page2["next_before_id"] is None
    assert not {e["id"] for e in page1["events"]} & {e["id"] for e in page2["events"]}

    one = (await api.client.get(f"/events/{ssh['id']}", headers=api.auth)).json()
    assert one["raw"].startswith("<34>1 ") and one["facility"] == 4 and one["severity_num"] == 2
    assert (await api.client.get("/events/999999", headers=api.auth)).status_code == 404
    for bad in ({"severity": "loud"}, {"limit": 0}, {"minutes": -1}, {"since": "yesterday"}):
        assert (await api.client.get("/events", headers=api.auth, params=bad)).status_code == 422


async def test_stats_and_recent_alerts(api):
    await api.send_udp(LINES)
    stats = (await api.client.get("/events/stats", headers=api.auth)).json()
    assert stats["total"] == 6
    assert stats["by_severity"] == {"critical": 1, "high": 1, "medium": 2, "low": 1, "info": 1}
    assert stats["by_subsystem"] == {"system": 2, "auth": 1, "firewall": 1, "ids": 1, "wireless": 1}
    assert stats["top_hosts"][:2] == [{"host": "gw1", "events": 2}, {"host": "store1", "events": 2}]
    assert stats["intake"]["received"] == 6 and stats["intake"]["stored"] == 6
    assert stats["first_event"] and stats["last_event"]
    nas = (await api.client.get("/events/stats", headers=api.auth, params={"host": "store1"})).json()
    assert nas["total"] == 2 and nas["by_severity"]["high"] == 1
    alerts = (await api.client.get("/events/alerts", headers=api.auth)).json()
    assert sorted(e["severity"] for e in alerts["events"]) == ["critical", "high"]
    wider = (await api.client.get("/events/alerts", headers=api.auth,
                                  params={"min_severity": "medium"})).json()
    assert wider["count"] == 4
    metrics = (await api.client.get("/metrics")).text
    assert "tectum_sense_received_total 6.0" in metrics and "tectum_sense_stored_total 6.0" in metrics
    assert 'tectum_sense_events_total{severity="critical",subsystem="auth"} 1.0' in metrics
    assert "tectum_sense_queue_max 500.0" in metrics and 'tectum_sense_dropped_total{reason="queue_full"} 0.0' in metrics


async def test_http_intake_single_and_batch(api):
    one = await api.client.post("/events", headers=api.auth, json={
        "message": "UPS on battery\x00 power", "host": "ups1", "severity": "high",
        "subsystem": "power", "key": "UPS_ONBATT", "time": "2026-11-14T10:00:00Z"})
    assert one.status_code == 201 and one.json() == {"stored": 1}
    batch = await api.client.post("/events", headers=api.auth, json={"events": [
        {"message": "door opened", "host": "sensor3", "subsystem": "access"},
        {"message": "connection from 198.51.100.4 to 203.0.113.8 refused", "app": "sshd"}]})
    assert batch.json() == {"stored": 2}
    events = (await api.client.get("/events", headers=api.auth)).json()["events"]
    ups = next(e for e in events if e["host"] == "ups1")
    assert (ups["origin"], ups["source_addr"], ups["severity"], ups["subsystem"], ups["event_key"]) == (
        "http", "module:tests", "high", "power", "UPS_ONBATT")
    assert ups["message"] == "UPS on battery power" and ups["event_time"].startswith("2026-11-14T10:00:00")
    ssh = next(e for e in events if e["app"] == "sshd")
    assert (ssh["subsystem"], ssh["src_addr"], ssh["dst_addr"]) == ("auth", "198.51.100.4", "203.0.113.8")
    for bad in ({}, {"message": ""}, {"message": "m", "severity": "loud"},
                {"message": "m", "subsystem": "Has Spaces"}, {"events": []},
                {"events": [{"message": "m"}] * 501}):
        assert (await api.client.post("/events", headers=api.auth, json=bad)).status_code == 422
    assert (await api.client.post("/events", headers=api.auth, content=b"x" * 2_200_000)).status_code == 413


async def test_mcp_tools(api):
    await api.send_udp(LINES)
    listed = (await api.client.post("/mcp", headers=api.auth, json={
        "jsonrpc": "2.0", "id": 1, "method": "tools/list"})).json()["result"]["tools"]
    assert sorted(t["name"] for t in listed) == ["sense_recent", "sense_search", "sense_stats"]
    assert all("untrusted" in t["description"] for t in listed if t["name"] != "sense_stats")
    recent = (await api.rpc("sense_recent", {}))["structuredContent"]
    assert sorted(e["severity"] for e in recent["events"]) == ["critical", "high"]
    assert (await api.rpc("sense_recent", {"min_severity": "medium", "limit": 2}))["structuredContent"]["count"] == 2
    found = (await api.rpc("sense_search", {"q": "backup", "host": "store1"}))["structuredContent"]
    assert [e["message"] for e in found["events"]] == ["backup job finished"]
    assert (await api.rpc("sense_search", {"subsystem": "ids", "minutes": 10}))["structuredContent"]["count"] == 1
    stats = (await api.rpc("sense_stats", {"minutes": 60}))["structuredContent"]
    assert stats["total"] == 6 and stats["by_subsystem"]["firewall"] == 1 and stats["intake"]["stored"] == 6
    for name, args in (("sense_search", {"severity": "loud"}), ("sense_recent", {"minutes": -5}),
                       ("sense_search", {"surprise": 1}), ("sense_stats", {"minutes": "soon"})):
        assert (await api.rpc(name, args))["isError"] is True, (name, args)


async def test_retention_deletes_old_events_in_batches(api, sense_pool):
    await api.send_udp(LINES)
    async with sense_pool.connection() as conn:
        await conn.execute("UPDATE tectum_sense.events SET received_at = now() - interval '40 days' "
                           "WHERE host = 'store1'")
    assert await store.expire(sense_pool, 30, batch=1) == 1      # bounded batch
    assert await api.service.upkeep() == 1
    assert (await api.client.get("/events", headers=api.auth, params={"host": "store1"})).json()["count"] == 0
    assert (await api.client.get("/events", headers=api.auth)).json()["count"] == 4
    assert await store.expire(sense_pool, 0) == 0                # 0 = keep everything


async def test_role_is_limited_to_its_schema(sense_pool):
    async with sense_pool.connection() as conn:
        for forbidden in ("SELECT * FROM core.services", "DELETE FROM core.jobs",
                          "CREATE TABLE core.x (i int)"):
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                await conn.execute(forbidden)
        cur = await conn.execute("SELECT filename FROM core.migrations WHERE module = 'sense'")
        assert [r[0] for r in await cur.fetchall()] == ["001_sense.sql"]


async def test_burst_larger_than_the_queue_sheds_and_every_datagram_is_accounted_for(sense_pool):
    env = Env(migrations_dir=MIGRATIONS, workers=2, queue_max=200)
    app = create_app(env, environ=ENVIRON, pool=sense_pool, background=False, heartbeat=False,
                     listen=False)
    async with app.router.lifespan_context(app):
        await app.state.tectum.db.migrate_once()
        intake = app.state.intake
        for i in range(20_000):                       # far faster than the database can take
            intake.offer(b"<13>1 - burst app - - - event %d" % i, "198.51.100.7")
        assert intake.queue.qsize() <= 200
        assert await intake.drain(30)
        stats = intake.stats
        assert stats.received == 20_000 and stats.dropped["queue_full"] > 0
        assert stats.stored + stats.dropped["queue_full"] == 20_000
        async with sense_pool.connection() as conn:
            cur = await conn.execute("SELECT count(*) FROM tectum_sense.events")
            assert (await cur.fetchone())[0] == stats.stored
        body = app.state.service.health_body()
        assert "shedding" in body["degraded"]   # overload is reported, not hidden


async def test_starts_with_database_down_keeps_listening_and_sheds():
    environ = {**ENVIRON, "DATABASE_HOST": "127.0.0.1", "DATABASE_PORT": "1"}
    env = Env(migrations_dir=MIGRATIONS, syslog_host="127.0.0.1", syslog_port=0, workers=1, queue_max=50)
    app = create_app(env, environ=environ, background=False, heartbeat=False, listen=False)
    async with app.router.lifespan_context(app):
        intake = app.state.intake
        assert await app.state.service.check_db() is False
        for i in range(300):
            intake.offer(b"<13>1 - h app - - - m %d" % i, "198.51.100.7")
        await asyncio.sleep(0.2)
        assert intake.stats.stored == 0 and intake.queue.qsize() <= 50
        assert intake.stats.dropped["queue_full"] >= 300 - 50 - 200
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://s") as c:
            health = await c.get("/health")
            assert health.status_code == 503 and "db" in health.json()["degraded"]
            down = await c.get("/events", headers={"Authorization": f"Bearer {make_token()}"})
            assert down.status_code == 503 and down.headers["retry-after"] == "5"
