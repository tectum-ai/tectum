"""The image service is freed or stopped only when its queue is empty AND the GPU it is on
has read 0% utilization for a sustained window (comfyui.idle_gpu_s, default 60 s).
Never mid-generation, never while the GPU is above 0%. Mocked nvidia-smi throughout."""

import pytest

from tectum_arbiter.testing import FakeHost, make_arbiter

PAUSE = {"stop_command": "svc stop images", "start_command": "svc start images"}
BIG = "GPU-bbb"      # the fake's 32 GB card, where the image service's memory is counted
COMFY_PROC = (BIG, 5150, "python3 /opt/ComfyUI/main.py --comfyui", 1)


def ask(models, gb, purpose="answering a question"):
    return {"purpose": purpose, "models": models, "vram_gb": gb}


def stopped(fake):
    return ["svc", "stop", "images"] in fake.commands


@pytest.fixture
def fake():
    f = FakeHost()
    f.comfy_held = 30.0          # idle by its queue, sitting on 30 GB of the 32 GB card
    f.extra = [COMFY_PROC]       # its process, on that card
    return f


async def look(arb, fake, seconds, util=None):
    """Let time pass in poll-sized steps, the cards reading `util` at every look. Every
    lease waiting or held is renewed, as its holder would."""
    if util is not None:
        fake.util[BIG] = util
    for _ in range(int(seconds // 5)):
        fake.clock += 5
        for lease in list(arb.leases.values()):
            lease.renewed = fake.clock
        await arb.tick()


# ── a lease that needs the room the image service holds ──

async def test_a_busy_gpu_with_an_empty_queue_is_waited_for_then_freed_after_the_window(fake):
    fake.util[BIG] = 42
    arb = make_arbiter(fake, comfyui=PAUSE, gpu_quiet_for=None)
    status, reply = await arb.request("reason", ask(["think:31b"], 24, "trade research"))
    assert status == 202 and reply["holder"] == "comfyui"
    assert "queue empty, GPU not idle yet (card 1 is 42% busy)" in reply["purpose"]
    assert reply["eta_s"] == 60
    assert fake.frees == 0 and not stopped(fake)
    lease = reply["lease_id"]

    await look(arb, fake, 60, util=42)                  # a minute of generating: still nothing
    assert fake.frees == 0 and not stopped(fake)

    await look(arb, fake, 55, util=0)                   # quiet, but not for long enough yet
    assert fake.frees == 0 and not stopped(fake)
    assert "idle for 50 of 60 s" in arb.state()["comfyui"]["gpu_not_quiet"]

    await look(arb, fake, 15)                           # past the window: free first, then stop
    assert fake.frees == 1 and stopped(fake)
    assert (await arb.renew(lease, "reason"))[0] == 200


async def test_one_busy_look_inside_the_window_starts_it_again(fake):
    arb = make_arbiter(fake, comfyui=PAUSE, gpu_quiet_for=None)
    await look(arb, fake, 50, util=0)
    await look(arb, fake, 5, util=3)                    # a short burst: someone is generating
    await look(arb, fake, 50, util=0)
    status, _ = await arb.request("reason", ask(["think:31b"], 24))
    assert status == 202 and fake.frees == 0 and not stopped(fake)
    await look(arb, fake, 15)
    assert stopped(fake)


@pytest.mark.parametrize("running,pending", [(1, 0), (0, 2)])
async def test_a_queue_with_work_is_never_freed_even_at_zero_percent(fake, running, pending):
    fake.comfy_running, fake.comfy_pending = running, pending
    arb = make_arbiter(fake, comfyui=PAUSE)             # cards quiet for an hour
    status, reply = await arb.request("reason", ask(["think:31b"], 24))
    await look(arb, fake, 120, util=0)
    assert status == 202 and fake.frees == 0 and not stopped(fake)
    assert "running" in reply["purpose"]


async def test_the_window_is_configurable(fake):
    arb = make_arbiter(fake, comfyui={**PAUSE, "idle_gpu_s": 20}, gpu_quiet_for=None)
    await look(arb, fake, 15, util=0)
    assert (await arb.request("reason", ask(["think:31b"], 24)))[0] == 202 and not stopped(fake)
    await look(arb, fake, 10)
    assert stopped(fake)
    assert arb.state()["comfyui"]["idle_gpu_s"] == 20


@pytest.mark.parametrize("util", ["[N/A]", "[Not Supported]"])
async def test_a_card_that_cannot_say_how_busy_it_is_never_counts_as_idle(fake, util):
    fake.util[BIG] = util
    arb = make_arbiter(fake, comfyui=PAUSE, gpu_quiet_for=None)
    await arb.request("reason", ask(["think:31b"], 24))
    await look(arb, fake, 300)
    assert fake.frees == 0 and not stopped(fake)
    assert arb.state()["comfyui"]["gpu_not_quiet"] == "card 1 does not report its utilization"


async def test_without_nvidia_smi_it_is_never_freed_and_a_lease_needing_no_room_still_goes(fake):
    fake.nvidia = False
    arb = make_arbiter(fake, comfyui=PAUSE, gpu_total_gb=44)
    status, chat = await arb.request("chat", ask(["small:9b"], 7))
    assert status == 200                                  # fits beside it: granted
    await arb.release(chat["lease"]["id"], "chat")
    status, reply = await arb.request("reason", ask(["think:31b"], 24))
    await look(arb, fake, 120)
    assert status == 202 and fake.frees == 0 and not stopped(fake)
    assert "utilization cannot be read" in reply["purpose"]


async def test_only_the_card_the_image_service_is_on_matters(fake):
    # its process is on the big card; the small card is busy with something else
    fake.util = {"GPU-aaa": 97, BIG: 0}
    arb = make_arbiter(fake, comfyui=PAUSE)
    status, _ = await arb.request("reason", ask(["think:31b"], 24))
    assert status == 200 and stopped(fake)
    assert arb.state()["comfyui"]["gpu_quiet"] is True


async def test_when_its_card_cannot_be_told_every_card_must_be_quiet(fake):
    fake.extra = []                                     # no process of its own on any card
    fake.util = {"GPU-aaa": 97, BIG: 0}
    arb = make_arbiter(fake, comfyui=PAUSE)
    status, reply = await arb.request("reason", ask(["think:31b"], 24))
    assert status == 202 and not stopped(fake) and "card 0 is 97% busy" in reply["purpose"]


async def test_state_shows_each_cards_utilization_and_how_long_it_has_been_quiet(fake):
    arb = make_arbiter(fake, gpu_quiet_for=None)
    fake.util = {"GPU-aaa": 12, BIG: 0}
    await look(arb, fake, 30)
    state = arb.state()
    assert [(c["util_pct"], c["quiet_s"]) for c in state["cards"]] == [(12.0, None), (0.0, 25.0)]
    assert state["comfyui"]["gpu_quiet"] is False and state["comfyui"]["idle_gpu_s"] == 60


# ── the split guard, the spread guard and the idle release free it too: same rule ──

async def test_a_split_model_is_unloaded_but_the_image_service_is_not_freed_while_its_gpu_works():
    fake = FakeHost()
    fake.resident, fake.on_gpu = {"think:31b": 20.6}, {"think:31b": 7.0}
    fake.comfy_held, fake.comfy_after_free = 26.6, 0.4
    fake.util[BIG] = 88
    arb = make_arbiter(fake, split_grace_s=0)
    await arb.tick()
    assert fake.unloads == ["think:31b"] and fake.frees == 0
    assert arb.actions[0]["action"] == "model_split_unloaded" and arb.actions[0]["comfyui_freed"] is False


async def test_the_idle_release_waits_for_a_quiet_gpu():
    fake = FakeHost()
    fake.comfy_held = 12.0
    fake.util[BIG] = 5
    arb = make_arbiter(fake, comfyui={"idle_release_gb": 8, "idle_release_min": 1})
    await look(arb, fake, 180)
    assert fake.frees == 0 and arb.idle_since is None
    await look(arb, fake, 60, util=0)                  # quiet for a minute, idle the next minute
    assert fake.frees == 0
    await look(arb, fake, 70)
    assert fake.frees == 1 and arb.actions[0]["action"] == "comfyui_idle_released"


async def test_the_spread_guard_does_not_free_an_image_service_whose_gpu_works():
    fake = FakeHost()
    fake.cards = [("GPU-aaa", "Fake RTX Small", 12 * 1024), (BIG, "Fake RTX Large", 32 * 1024)]
    fake.resident = {"json:27b": 17.0}
    fake.model_procs = [("GPU-aaa", 4242, "/usr/bin/ollama", 6 * 1024), (BIG, 4242, "/usr/bin/ollama", 11 * 1024)]
    fake.comfy_held = 15.0
    fake.util[BIG] = 60
    arb = make_arbiter(fake, split_grace_s=0)
    await arb.tick()
    assert fake.frees == 0
