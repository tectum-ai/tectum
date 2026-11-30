"""The busy reply and the lease client, against a mocked core registry and a mocked arbiter."""

import json

import httpx
import pytest

from tectum_common.arbiter import (ArbiterClient, Busy, Lease, LeaseKeeper, Refused, busy_body,
                                   busy_message, plain_room_check)

CORE = "http://core.test"
ARBITER = "http://arbiter.test:4770"


class FakeRuntime:
    """What the client needs of a module runtime: a token, an HTTP client, core's address."""

    def __init__(self, handler):
        self.core_url = CORE
        self.http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        self.audiences = []

    async def token_for(self, audience):
        self.audiences.append(audience)
        return f"token-for-{audience}"


class World:
    def __init__(self):
        self.registered = [{"name": "arbiter", "status": "up", "url": ARBITER + "/"}]
        self.core_up = self.arbiter_up = True
        self.reply = (200, {"granted": True, "lease": {"id": "L1", "renew_every_s": 15},
                            "resident": {"m": 5.0}})
        self.calls = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.startswith(CORE):
            if not self.core_up:
                raise httpx.ConnectError("core is away")
            assert request.headers["authorization"] == "Bearer token-for-core"
            if not self.registered:
                return httpx.Response(404, json={"detail": "no such service"})
            return httpx.Response(200, json={"services": self.registered})
        if not self.arbiter_up:
            raise httpx.ConnectError("arbiter is away")
        assert request.headers["authorization"] == "Bearer token-for-arbiter"
        body = json.loads(request.content) if request.content else None
        self.calls.append((request.method, request.url.path, body))
        if request.method == "DELETE":
            return httpx.Response(200, json={"released": True, "unloaded": []})
        return httpx.Response(self.reply[0], json=self.reply[1])


BUSY = (202, {"busy": True, "granted": False, "holder": "comfyui", "purpose": "image generation: 1 running",
              "eta_s": 240, "position": 2, "lease_id": "Q7", "renew_every_s": 10,
              "message": "ignored: the client writes its own"})
ASK = dict(purpose="answering a question", models=["m"], vram_gb=6.04, priority="normal")


def test_the_busy_reply_and_its_one_line_message():
    assert busy_message("image generation (ComfyUI): 1 running", 400, 2) == (
        "Model host busy: image generation (ComfyUI): 1 running; back in about 7 min. "
        "Your request is #2 in line.")
    assert busy_message("a research run.", 20, None) == "Model host busy: a research run; back in about 1 min."
    assert busy_message("", None, None) == "Model host busy: other work."
    body = busy_body(holder="reason", purpose="a research run", eta_s=119.6, position=1, run_id=41)
    assert body == {"busy": True, "holder": "reason", "purpose": "a research run", "eta_s": 120,
                    "position": 1, "run_id": 41,
                    "message": "Model host busy: a research run; back in about 2 min. Your request is #1 in line."}
    assert "run_id" not in busy_body(holder="x", purpose="y", eta_s=None, position=None)
    assert Busy("comfyui", "rendering", 60, 3).body(run_id=5)["run_id"] == 5


async def test_acquire_renew_release_through_the_registry():
    world = World()
    client = ArbiterClient(FakeRuntime(world))
    lease = await client.acquire(**ASK, max_s=300, run_id=9, holder="reason")
    assert isinstance(lease, Lease) and lease.id == "L1" and lease.resident == {"m": 5.0}
    assert world.calls[0] == ("POST", "/lease", {
        "purpose": "answering a question", "models": ["m"], "vram_gb": 6.04, "priority": "normal",
        "max_s": 300, "exclusive": False, "holder": "reason", "run_id": 9})
    assert isinstance(await client.renew("L1"), Lease) and world.calls[-1][:2] == ("POST", "/lease/L1/renew")
    await client.release("L1")
    assert world.calls[-1][:2] == ("DELETE", "/lease/L1")

    world.reply = BUSY
    busy = await client.acquire(**ASK)
    assert isinstance(busy, Busy) and (busy.holder, busy.eta_s, busy.position, busy.lease_id) == ("comfyui", 240, 2, "Q7")
    assert busy.message == ("Model host busy: image generation: 1 running; back in about 4 min. "
                            "Your request is #2 in line.")
    world.reply = (404, {"error": "no such lease"})
    assert await client.renew("Q7") is None                 # expired: ask again
    for status in (403, 422):
        world.reply = (status, {"error": "client reason may not take the whole host"})
        with pytest.raises(Refused, match="may not take the whole host"):
            await client.acquire(**ASK, exclusive=True)


async def test_no_arbiter_means_none_so_the_caller_uses_the_plain_check():
    for change in ("unregistered", "down", "core away", "arbiter away"):
        world = World()
        if change == "unregistered":
            world.registered = []
        elif change == "down":
            world.registered = [{"name": "arbiter", "status": "down", "url": ARBITER}]
        elif change == "core away":
            world.core_up = False
        else:
            world.arbiter_up = False
        client = ArbiterClient(FakeRuntime(world))
        assert await client.acquire(**ASK) is None, change
        assert await client.renew("L1") is None
        await client.release("L1")                          # never raises
    # the answer is remembered for a while, then looked up again
    world, now = World(), [0.0]
    client = ArbiterClient(FakeRuntime(world), clock=lambda: now[0])
    world.registered = []
    assert await client.locate() is None
    world.registered = [{"name": "arbiter", "status": "degraded", "url": ARBITER}]
    assert await client.locate() is None                    # still the remembered answer
    now[0] = 31.0
    assert await client.locate() == ARBITER                 # a degraded arbiter still arbitrates


async def test_lease_keeper_holds_one_lease_for_a_stream_of_small_calls():
    world, now = World(), [0.0]
    client = ArbiterClient(FakeRuntime(world), clock=lambda: now[0])
    keeper = LeaseKeeper(client, purpose="embedding text", priority="interactive", clock=lambda: now[0])
    assert await keeper.ensure("embed", 0.4) is True
    assert await keeper.ensure("embed", 0.4) is True and await keeper.ensure("embed", 0.4) is True
    assert [c[:2] for c in world.calls] == [("POST", "/lease")]              # one lease, reused
    assert world.calls[0][2]["purpose"] == "embedding text" and world.calls[0][2]["priority"] == "interactive"
    now[0] = 16.0                                                          # renew_every_s has passed
    assert await keeper.ensure("embed", 0.4) is True
    assert world.calls[-1][:2] == ("POST", "/lease/L1/renew")
    # busy: the call is skipped, the place in line is kept by renewing it
    world.reply, now[0] = BUSY, 40.0
    turn = await keeper.ensure("embed", 0.4)
    assert isinstance(turn, Busy) and keeper.busy is turn and turn.lease_id == "Q7"
    turn = await keeper.ensure("embed", 0.4)
    assert isinstance(turn, Busy) and world.calls[-1][:2] == ("POST", "/lease/Q7/renew")
    world.reply = (200, {"granted": True, "lease": {"id": "Q7", "renew_every_s": 15}, "resident": {}})
    assert await keeper.ensure("embed", 0.4) is True and keeper.busy is None
    # refused for good: a Busy that says so, and nothing is called
    world.reply = (403, {"error": "embed is 20 GB, over models.max_model_gb (16)"})
    keeper2 = LeaseKeeper(client, purpose="p", clock=lambda: now[0])
    turn = await keeper2.ensure("embed", 24)
    assert isinstance(turn, Busy) and "over models.max_model_gb" in keeper2.refused
    # no arbiter, or no client at all: None, the caller falls back to the plain check
    world.registered, now[0] = [], 100.0
    assert await LeaseKeeper(client, purpose="p", clock=lambda: now[0]).ensure("embed", 0.4) is None
    assert await LeaseKeeper(None, purpose="p").ensure("embed", 0.4) is None


async def test_plain_room_check_reads_api_ps_and_never_forces_a_load():
    resident = {"models": [{"name": "theirs:70b", "size_vram": 41_000_000_000}]}
    seen = []

    def handler(request):
        seen.append(request.url.path)
        return httpx.Response(200, json=resident)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        args = dict(url="http://m.test", model="embed", need_gb=1.0)
        busy = await plain_room_check(http, gpu_total_gb=41.5, **args)       # 41 + 1 > 41.5
        assert isinstance(busy, Busy) and "theirs:70b" in busy.purpose and busy.eta_s is None
        assert await plain_room_check(http, gpu_total_gb=44, **args) is None   # it fits
        resident["models"].append({"name": "embed:latest", "size_vram": 400_000_000})
        assert await plain_room_check(http, gpu_total_gb=41.5, **args) is None  # already resident: free
        assert seen == ["/api/ps"] * 3
        assert await plain_room_check(http, gpu_total_gb=None, **args) is None  # host size unknown: no check
        assert len(seen) == 3
