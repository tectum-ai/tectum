"""The bounded intake: what it holds, what it sheds, and that the numbers always add up."""

import asyncio

import pytest
from tectum_common import MissingSetting

from tectum_sense.config import load_env
from tectum_sense.intake import Intake
from tectum_sense.manifest import build_manifest
from tectum_sense.testing import make_config

LINE = b"<13>Nov 14 11:58:01 host app: message number %d"


class Sink:
    def __init__(self):
        self.events, self.gate, self.fail = [], asyncio.Event(), False
        self.gate.set()
        self.max_batch = 0

    async def __call__(self, events):
        await self.gate.wait()
        if self.fail:
            raise ConnectionError("database is down")
        self.max_batch = max(self.max_batch, len(events))
        self.events.extend(events)


async def test_everything_received_is_stored_in_batches_when_there_is_room():
    sink = Sink()
    intake = Intake(make_config(TECTUM_SENSE__BATCH_SIZE="50"), sink, workers=3, queue_max=1000)
    await intake.start()
    assert all(intake.offer(LINE % i, "198.51.100.7", 514) for i in range(600))
    assert await intake.drain(5)
    assert intake.stats.as_dict() == {"received": 600, "stored": 600, "parse_errors": 0,
                                      "dropped": {}, "sink_failures": 0}
    assert len(sink.events) == 600 and 1 < sink.max_batch <= 50
    assert {e.message for e in sink.events} == {f"message number {i}" for i in range(600)}
    assert sink.events[0].source_addr == "198.51.100.7:514" and not intake.shedding()
    await intake.stop()


async def test_a_full_queue_sheds_deterministically_and_memory_stays_bounded():
    sink = Sink()
    sink.gate.clear()                      # storage stalls: nothing can leave
    intake = Intake(make_config(TECTUM_SENSE__BATCH_SIZE="10", TECTUM_SENSE__BATCH_WAIT_MS="0"),
                    sink, workers=2, queue_max=100)
    await intake.start()
    accepted = 0
    for i in range(5000):
        accepted += intake.offer(LINE % i, "198.51.100.7")
        if i % 50 == 0:
            await asyncio.sleep(0)         # let the workers take their one batch each
    held = intake.queue.qsize()
    # Never more than the queue plus one batch per worker, however much arrives.
    assert held == 100 and accepted <= 100 + 2 * 10
    assert intake.stats.dropped["queue_full"] == 5000 - accepted and intake.shedding()
    assert intake.stats.received == 5000 and intake.stats.stored == 0
    sink.gate.set()                        # storage comes back: what was held is stored, in order
    assert await intake.drain(5)
    assert intake.stats.stored == accepted == len(sink.events)
    assert intake.stats.received == intake.stats.stored + sum(intake.stats.dropped.values())
    assert sink.events[0].message == "message number 0"   # the oldest were kept, the newest shed
    await intake.stop()


async def test_storage_failure_keeps_one_batch_per_worker_and_recovers():
    sink = Sink()
    sink.fail = True
    intake = Intake(make_config(TECTUM_SENSE__BATCH_SIZE="5", TECTUM_SENSE__BATCH_WAIT_MS="0"),
                    sink, workers=1, queue_max=20)
    await intake.start()
    for i in range(200):
        intake.offer(LINE % i, "198.51.100.7")
        await asyncio.sleep(0)
    await asyncio.sleep(0.05)
    assert intake.stats.sink_failures >= 1 and intake.stats.stored == 0
    dropped = intake.stats.dropped["queue_full"]
    kept = 200 - dropped
    # The queue (20) plus the single batch (at most 5) the one worker is holding on to.
    assert intake.queue.qsize() == 20 and 21 <= kept <= 25
    sink.fail = False
    assert await intake.drain(10)
    assert intake.stats.stored == kept == len(sink.events)
    await intake.stop()


async def test_sources_can_be_restricted_and_empty_datagrams_are_dropped():
    sink = Sink()
    cfg = make_config(TECTUM_SENSE__ALLOWED_SOURCES='["198.51.100.0/24", "2001:db8::/32", "bogus"]')
    intake = Intake(cfg, sink, workers=1, queue_max=100)
    await intake.start()
    assert intake.offer(LINE % 1, "198.51.100.7") and intake.offer(LINE % 2, "2001:db8::5")
    assert intake.offer(LINE % 3, "::ffff:198.51.100.9")           # IPv4 seen through a v6 socket
    assert not intake.offer(LINE % 4, "203.0.113.1") and not intake.offer(LINE % 5, "not-an-ip")
    assert not intake.offer(b"  \n", "198.51.100.7")
    assert await intake.drain(5)
    assert intake.stats.dropped == {"source_not_allowed": 2, "empty": 1} and intake.stats.stored == 3
    await intake.stop()
    closed = Intake(make_config(TECTUM_SENSE__ALLOWED_SOURCES='["bogus"]'), sink, workers=1)
    assert not closed.offer(LINE % 1, "198.51.100.7")  # only invalid entries: closed, not open
    open_ = Intake(make_config(), sink, workers=1)
    assert open_.offer(LINE % 1, "203.0.113.1")


async def test_datagrams_are_truncated_vendor_parsers_apply_and_real_udp_works():
    import socket

    sink = Sink()
    cfg = make_config(TECTUM_SENSE__VENDOR_PARSERS='["unifi", "nope"]')
    intake = Intake(cfg, sink, workers=2, queue_max=100, max_datagram_bytes=512)
    await intake.start("127.0.0.1", 0)                 # a real socket on a free port
    port = intake.listening[1]
    sender = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sender.sendto(b"<38>Nov 14 11:59:00 gw ids: [EVT_IPS_IpsAlert] ET MALWARE x", ("127.0.0.1", port))
    sender.sendto(b"<13>1 2026-11-14T11:59:30Z h app - - - " + b"x" * 4000, ("127.0.0.1", port))
    sender.close()
    for _ in range(100):
        if intake.stats.received == 2:
            break
        await asyncio.sleep(0.01)
    assert await intake.drain(5) and intake.stats.stored == 2
    by_key = {e.event_key: e for e in sink.events}
    assert by_key["EVT_IPS_IpsAlert"].subsystem == "ids" and by_key["EVT_IPS_IpsAlert"].severity == "medium"
    assert len(by_key[""].raw) <= 512 and by_key[""].source_addr.startswith("127.0.0.1:")
    assert intake.kernel_dropped() in (0, None)  # a number on Linux, None where it cannot be read

    # A burst arriving faster than the loop turns is read in one go, not one per turn.
    sender = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    for i in range(300):
        sender.sendto(LINE % i, ("127.0.0.1", port))
    sender.close()
    await asyncio.sleep(0.05)
    assert intake.stats.received == 302 and await intake.drain(5)
    await intake.stop()
    assert intake.listening is not None and intake._sock is None


def test_boot_settings_and_manifest():
    with pytest.raises(MissingSetting, match="TECTUM_MODULE_SECRET"):
        load_env({})
    secret = {"TECTUM_MODULE_SECRET": "module-sec-s7" * 4}
    env = load_env({**secret, "TECTUM_SENSE_SYSLOG_PORT": "1514", "TECTUM_SENSE_WORKERS": "2",
                    "TECTUM_SENSE_QUEUE_MAX": "500"})
    assert (env.port, env.syslog_port, env.workers, env.queue_max) == (4750, 1514, 2, 500)
    for bad in ({"TECTUM_SENSE_WORKERS": "0"}, {"TECTUM_SENSE_QUEUE_MAX": "0"},
                {"TECTUM_SENSE_SYSLOG_PORT": "70000"}, {"TECTUM_SENSE_WORKERS": "many"},
                {"TECTUM_SENSE__RETENTION_DAYS": "-1"}):
        with pytest.raises(RuntimeError):
            load_env({**secret, **bad})
    manifest = build_manifest().to_dict()
    assert manifest["name"] == "sense" and manifest["port"] == 4750 and manifest["schema"] == "tectum_sense"
    assert manifest["tools"] == ["sense_recent", "sense_search", "sense_stats"]
    assert "retention_days" in manifest["config_schema"]["properties"]
    # the syslog port is not HTTP: it is declared under endpoints so the registry can show it
    assert [(e["name"], e["protocol"], e["port"]) for e in manifest["endpoints"]] == [("syslog", "udp", 5140)]
    assert "published_port" not in manifest["endpoints"][0]
    assert build_manifest(4750, 5140, 1514).to_dict()["endpoints"][0]["published_port"] == 1514
    assert build_manifest(4750, 0).to_dict()["endpoints"] == []
    assert load_env({**secret, "TECTUM_SENSE_SYSLOG_PUBLISHED_PORT": "1514"}).syslog_published == 1514
