"""Heartbeat, token caching and backoff against a mock core (no sockets)."""

import json

import httpx

from tectum_common import Manifest
from tectum_common.coreclient import BACKOFF_CAP_S, Heartbeater, TokenSource, backoff_delay

MANIFEST = Manifest(name="demo", version="0.0.1", port=4799)
CORE = "http://core.test:4700"


class MockCore:
    def __init__(self):
        self.up = True
        self.reject_token = False
        self.rev = "r1"
        self.token_calls = 0
        self.beats = []
        self.client = httpx.AsyncClient(transport=httpx.MockTransport(self.handle))

    def handle(self, request: httpx.Request) -> httpx.Response:
        if not self.up:
            raise httpx.ConnectError("down", request=request)
        if request.url.path == "/token":
            assert request.headers["authorization"] == "Bearer demo-secret"
            assert json.loads(request.content) == {"aud": "core"}
            self.token_calls += 1
            return httpx.Response(200, json={"token": f"t{self.token_calls}", "expires_at": 2000})
        if request.url.path == "/registry/heartbeat":
            if self.reject_token:
                self.reject_token = False
                return httpx.Response(401, json={"detail": "token expired"})
            self.beats.append((request.headers["authorization"], json.loads(request.content)))
            return httpx.Response(200, json={"ok": True, "config_rev": self.rev})
        return httpx.Response(404)


def make(core: MockCore, **kw):
    tokens = TokenSource(core.client, CORE, "demo-secret", clock=lambda: 1000.0)
    hb = Heartbeater(
        core.client, CORE, tokens, MANIFEST,
        lambda: {"ok": True, "degraded": []},
        instance="demo-1", url="http://demo:4799", **kw,
    )
    return tokens, hb


def test_backoff_grows_and_is_capped_at_60s():
    top = [backoff_delay(n, jitter=lambda: 1.0) for n in range(1, 12)]
    assert top[:6] == [2, 4, 8, 16, 32, 60]
    assert max(top) == BACKOFF_CAP_S == 60
    assert all(backoff_delay(n) <= 60 for n in range(1, 200))
    assert backoff_delay(3, jitter=lambda: 0.0) == 4  # jitter never goes below half


async def test_heartbeat_sends_manifest_and_health():
    core = MockCore()
    _, hb = make(core)
    assert await hb.beat_once() is True
    auth, body = core.beats[0]
    assert auth == "Bearer t1"
    assert body["manifest"] == MANIFEST.to_dict()
    assert body["health"] == {"ok": True, "degraded": []}
    assert body["instance"] == "demo-1" and body["url"] == "http://demo:4799"
    assert hb.core_reachable and hb.next_delay() == 30


async def test_token_is_cached_between_beats():
    core = MockCore()
    _, hb = make(core)
    for _ in range(3):
        await hb.beat_once()
    assert core.token_calls == 1 and len(core.beats) == 3


async def test_core_down_never_raises_and_backs_off_then_recovers():
    core = MockCore()
    core.up = False
    ups = []

    async def on_up():
        ups.append(1)

    _, hb = make(core, on_core_up=on_up)
    delays = []
    for _ in range(12):
        assert await hb.beat_once() is False
        delays.append(hb.next_delay())
    assert not hb.core_reachable and hb.failures == 12
    assert max(delays) <= 60 and delays[-1] >= 30 and delays[0] <= 2
    assert ups == []

    core.up = True
    assert await hb.beat_once() is True
    assert hb.core_reachable and hb.failures == 0 and hb.next_delay() == 30
    assert ups == [1]


async def test_rejected_token_is_dropped_and_refetched():
    core = MockCore()
    _, hb = make(core)
    await hb.beat_once()
    core.reject_token = True
    assert await hb.beat_once() is False
    assert await hb.beat_once() is True
    assert core.token_calls == 2 and core.beats[-1][0] == "Bearer t2"


async def test_config_revision_change_triggers_reread():
    core = MockCore()
    ups = []

    async def on_up():
        ups.append(core.rev)

    _, hb = make(core, on_core_up=on_up)
    await hb.beat_once()
    await hb.beat_once()
    core.rev = "r2"
    await hb.beat_once()
    assert ups == ["r1", "r2"]


async def test_failing_hook_and_failing_health_do_not_escape():
    core = MockCore()

    async def bad_hook():
        raise RuntimeError("hook")

    _, hb = make(core, on_core_up=bad_hook)
    assert await hb.beat_once() is True

    def bad_health():
        raise RuntimeError("health")

    tokens = TokenSource(core.client, CORE, "demo-secret")
    hb2 = Heartbeater(core.client, CORE, tokens, MANIFEST, bad_health, instance="i", url="u")
    assert await hb2.beat_once() is False


async def test_run_loop_keeps_going_through_failures():
    core = MockCore()
    core.up = False
    slept = []

    class Stop(Exception):
        pass

    async def fake_sleep(delay):
        slept.append(delay)
        if len(slept) == 3:
            core.up = True
        if len(slept) == 5:
            raise Stop

    _, hb = make(core, sleep=fake_sleep, watch_s=30.0)
    try:
        await hb.run()
    except Stop:
        pass
    assert len(core.beats) == 2 and slept[-1] == 30 and all(d <= 60 for d in slept)


async def test_a_health_change_is_reported_at_once_not_at_the_next_interval():
    """Cold start: a module's first heartbeat goes out before its database role exists.
    The moment it becomes ready, core hears of it, so nothing waits 30 s for the next beat."""
    core = MockCore()
    health = {"ok": False, "degraded": ["db"]}
    slept = []

    class Stop(Exception):
        pass

    async def fake_sleep(delay):
        slept.append(delay)
        if len(slept) == 3:
            health.update(ok=True, degraded=[])      # role and migrations arrived
        if len(slept) == 40:
            raise Stop

    tokens = TokenSource(core.client, CORE, "demo-secret", clock=lambda: 1000.0)
    hb = Heartbeater(core.client, CORE, tokens, MANIFEST, lambda: dict(health),
                     instance="demo-1", url="http://demo:4799", sleep=fake_sleep)
    try:
        await hb.run()
    except Stop:
        pass
    # first beat: not ready. Three one-second looks later it is: second beat, straight away.
    assert [b[1]["health"]["ok"] for b in core.beats[:2]] == [False, True]
    assert slept[:3] == [1.0, 1.0, 1.0]
    # after that, nothing changes: the regular interval (30 one-second looks), then the third beat
    assert len(core.beats) == 3 and len(slept) == 40


async def test_portless_worker_heartbeats_with_null_url():
    core = MockCore()
    tokens = TokenSource(core.client, CORE, "demo-secret")
    hb = Heartbeater(
        core.client, CORE, tokens, Manifest(name="demo", version="0.0.1", port=None),
        lambda: {"ok": True, "degraded": []}, instance="worker-1", url=None,
    )
    assert await hb.beat_once() is True
    body = core.beats[0][1]
    assert body["url"] is None and body["manifest"]["port"] is None
