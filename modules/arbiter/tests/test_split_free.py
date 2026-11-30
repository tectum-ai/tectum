"""A model split onto the CPU because the idle image service sits on its card: the image
service is asked to let go first, then the model is unloaded so it comes back whole.
And the optional release of an image service that has sat idle holding a lot of VRAM."""

import pytest

from tectum_arbiter.testing import FakeHost, make_arbiter

AGENT = "http://host-agent.test:4780"


@pytest.fixture
def fake():
    f = FakeHost()
    f.resident, f.on_gpu = {"think:31b": 20.6}, {"think:31b": 7.0}   # most of it in system RAM
    return f


def names(arb):
    return [a["action"] for a in arb.actions]


async def test_an_idle_image_service_is_freed_before_the_split_model_is_unloaded(fake):
    fake.comfy_held, fake.comfy_after_free = 26.6, 0.4
    arb = make_arbiter(fake, split_grace_s=0)
    await arb.tick()
    assert fake.frees == 1 and fake.unloads == ["think:31b"]
    assert names(arb)[:2] == ["model_split_unloaded", "comfyui_freed_for_split"]
    freed, unloaded = arb.actions[1], arb.actions[0]
    assert freed["model"] == "think:31b" and freed["ok"] is True and freed["dropped"] is True
    assert freed["held_before_gb"] == 26.6 and freed["held_after_gb"] == 0.4
    assert unloaded["comfyui_freed"] is True
    # the freeing comes before the unload on the wire
    posts = [p for m, p in fake.requests if m == "POST"]
    assert posts.index("/free") < posts.index("/api/generate")
    # the next load of the model has room: no "not enough VRAM" for it
    status, _ = await arb.request("chat", {"purpose": "a question", "models": ["think:31b"], "vram_gb": 21})
    assert status == 200


async def test_it_waits_for_the_vram_to_drop_before_unloading(fake):
    fake.comfy_held, fake.comfy_after_free, fake.free_lag_reads = 26.6, 0.4, 3
    arb = make_arbiter(fake, split_grace_s=0)
    await arb.tick()
    assert fake.unloads == ["think:31b"] and 0 < len(fake.sleeps) < 15
    assert arb.actions[1]["held_after_gb"] == 0.4 and arb.actions[1]["dropped"] is True


async def test_vram_that_never_drops_is_waited_for_at_most_free_wait_s_then_unloaded_anyway(fake):
    fake.comfy_held = 26.6                       # /free changes nothing
    arb = make_arbiter(fake, split_grace_s=0, comfyui={"free_wait_s": 6})
    await arb.tick()
    assert fake.frees == 1 and fake.unloads == ["think:31b"]
    assert sum(fake.sleeps) == pytest.approx(6, abs=1)
    assert arb.actions[1]["dropped"] is False and arb.actions[0]["comfyui_freed"] is True


@pytest.mark.parametrize("running,pending", [(1, 0), (0, 1)])
async def test_a_busy_image_service_is_not_freed_the_model_is_unloaded_as_before(fake, running, pending):
    fake.comfy_held, fake.comfy_after_free = 26.6, 0.4
    fake.comfy_running, fake.comfy_pending = running, pending
    arb = make_arbiter(fake, split_grace_s=0)
    await arb.tick()
    assert fake.frees == 0 and fake.unloads == ["think:31b"] and fake.sleeps == []
    assert names(arb) == ["model_split_unloaded"] and arb.actions[0]["comfyui_freed"] is False


async def test_an_image_service_holding_little_is_not_freed(fake):
    fake.comfy_held = 0.2
    arb = make_arbiter(fake, split_grace_s=0)
    await arb.tick()
    assert fake.frees == 0 and fake.unloads == ["think:31b"]


async def test_an_image_service_on_another_card_is_not_freed(fake):
    fake.comfy_held, fake.comfy_after_free = 10.0, 0.4
    fake.agent_procs = [(0, 2549, "/srv/x/python", 10 * 1024, "comfyui.service"),
                        (1, 4242, "/usr/bin/ollama", 7 * 1024, "ollama.service")]
    arb = make_arbiter(fake, split_grace_s=0, host_agent_url=AGENT)
    await arb.tick()
    assert fake.frees == 0 and fake.unloads == ["think:31b"]


async def test_on_the_same_card_by_the_host_agent_it_is_freed(fake):
    fake.comfy_held, fake.comfy_after_free = 26.6, 0.4
    fake.agent_procs = [(1, 2549, "/srv/x/python", 26 * 1024, "comfyui.service"),
                        (1, 4242, "/usr/bin/ollama", 7 * 1024, "ollama.service")]
    arb = make_arbiter(fake, split_grace_s=0, host_agent_url=AGENT)
    await arb.tick()
    assert fake.frees == 1 and fake.unloads == ["think:31b"]


async def test_report_mode_and_free_for_split_off_do_not_free(fake):
    fake.comfy_held, fake.comfy_after_free = 26.6, 0.4
    arb = make_arbiter(fake, split_grace_s=0, split_guard="report")
    await arb.tick()
    assert fake.frees == 0 and fake.unloads == []
    arb = make_arbiter(fake, split_grace_s=0, comfyui={"free_for_split": False})
    await arb.tick()
    assert fake.frees == 0 and fake.unloads == ["think:31b"]


async def test_the_loop_is_broken_a_second_split_after_the_free_is_handled_again(fake):
    """The reported loop: split, unload, split again. With the image service freed the
    model comes back whole; if something splits it again it is handled again, once."""
    fake.comfy_held, fake.comfy_after_free = 26.6, 0.4
    arb = make_arbiter(fake, split_grace_s=0)
    await arb.tick()
    fake.resident = {"think:31b": 20.6}            # reloaded, wholly on the cards
    fake.clock += 30
    await arb.tick()
    await arb.tick()
    assert fake.unloads == ["think:31b"] and arb.state()["splits"] == []


# ── idle release ─────────────────────────────────────────────────────────────────────

@pytest.fixture
def idle():
    f = FakeHost()
    f.comfy_held, f.comfy_after_free = 26.6, 0.4
    return f


async def test_idle_release_is_off_unless_configured(idle):
    arb = make_arbiter(idle)
    for _ in range(5):
        await arb.tick()
        idle.clock += 600
    assert idle.frees == 0


async def test_an_image_service_idle_and_holding_too_much_for_n_minutes_is_released(idle):
    arb = make_arbiter(idle, comfyui={"idle_release_gb": 8})      # default: 10 minutes
    await arb.tick()
    idle.clock += 599
    await arb.tick()
    assert idle.frees == 0
    idle.clock += 1
    await arb.tick()
    assert idle.frees == 1 and names(arb) == ["comfyui_idle_released"]
    act = arb.actions[0]
    assert act["held_before_gb"] == 26.6 and act["held_after_gb"] == 0.4 and act["idle_min"] == 10
    assert act["ok"] is True and arb.state()["comfyui"]["idle_since"] is None


async def test_work_restarts_the_idle_clock(idle):
    arb = make_arbiter(idle, comfyui={"idle_release_gb": 8, "idle_release_min": 5})
    await arb.tick()
    idle.clock += 240
    idle.comfy_running = 1
    await arb.tick()
    idle.comfy_running = 0
    idle.clock += 10
    await arb.tick()                     # idle again from here
    idle.clock += 290
    await arb.tick()
    assert idle.frees == 0
    idle.clock += 10
    await arb.tick()
    assert idle.frees == 1


async def test_holding_no_more_than_the_limit_is_not_released(idle):
    idle.comfy_held = 6.0
    arb = make_arbiter(idle, comfyui={"idle_release_gb": 8})
    await arb.tick()
    idle.clock += 3600
    await arb.tick()
    assert idle.frees == 0


async def test_a_free_that_does_not_help_is_not_repeated_every_look(idle):
    idle.comfy_after_free = None                 # /free changes nothing
    arb = make_arbiter(idle, comfyui={"idle_release_gb": 8, "idle_release_min": 10})
    await arb.tick()
    idle.clock += 600
    await arb.tick()
    for _ in range(10):
        idle.clock += 5
        await arb.tick()
    assert idle.frees == 1
    idle.clock += 600
    await arb.tick()
    assert idle.frees == 2
