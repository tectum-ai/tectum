"""WP-14: freeing the image service before stopping it, health-checked starts, the host
control socket, and the guard against models loaded partly on the CPU."""

import asyncio
import json

import pytest

from tectum_arbiter.testing import FakeHost, make_arbiter

PAUSE = {"stop_command": "svc stop images", "start_command": "svc start images"}


def ask(models, gb, purpose="answering a question", **more):
    return {"purpose": purpose, "models": models, "vram_gb": gb, **more}


def stops(fake):
    return [c for c in fake.commands if c[:2] == ["svc", "stop"]]


@pytest.fixture
def fake():
    return FakeHost()


# ── /free before stop ────────────────────────────────────────────────────────────────

async def test_free_is_tried_first_and_when_it_is_enough_nothing_is_stopped(fake):
    arb = make_arbiter(fake, comfyui=PAUSE)
    fake.comfy_held, fake.comfy_after_free = 26.0, 0.8     # node caches let go on /free
    status, reply = await arb.request("chat", ask(["think:31b"], 21, "a question"))
    assert status == 200 and reply["granted"] is True
    assert fake.frees == 1 and stops(fake) == [] and arb.paused is None
    freed = arb.actions[0]
    assert freed["action"] == "comfyui_freed" and freed["ok"] is True
    assert freed["held_before_gb"] == 26.0 and freed["held_after_gb"] == 0.8
    assert freed["freed_gb"] == pytest.approx(25.2, abs=0.1)


async def test_when_free_is_not_enough_the_service_is_stopped_in_the_same_look(fake):
    arb = make_arbiter(fake, comfyui=PAUSE)
    fake.comfy_held = 30.0                                  # /free changes nothing
    status, _ = await arb.request("chat", ask(["think:31b", "json:27b"], 40))
    assert status == 200 and fake.frees == 1 and stops(fake) == [["svc", "stop", "images"]]
    assert [a["action"] for a in arb.actions][:2] == ["comfyui_stopped", "comfyui_freed"]


async def test_free_is_used_even_where_stopping_is_not_allowed_and_is_not_repeated_every_look(fake):
    arb = make_arbiter(fake, comfyui={})                    # no way to stop configured
    fake.comfy_held = 30.0
    status, reply = await arb.request("chat", ask(["think:31b", "json:27b"], 40))
    assert status == 202 and fake.frees == 1 and stops(fake) == []
    assert reply["purpose"] == "image generation (ComfyUI): idle, holding 30.0 GB"
    for _ in range(5):
        fake.clock += 5
        await arb.renew(reply["lease_id"], "chat")
    assert fake.frees == 1                                  # once a minute at most
    fake.clock += 60
    fake.comfy_after_free = 0.5
    status, _ = await arb.renew(reply["lease_id"], "chat")
    assert fake.frees == 2 and status == 200


async def test_free_is_off_when_configured_off(fake):
    arb = make_arbiter(fake, comfyui={**PAUSE, "free_before_stop": False})
    fake.comfy_held = 30.0
    await arb.request("chat", ask(["think:31b", "json:27b"], 40))
    assert fake.frees == 0 and stops(fake) == [["svc", "stop", "images"]]


async def test_work_waiting_in_the_queue_is_never_freed_or_stopped(fake):
    arb = make_arbiter(fake, comfyui=PAUSE)
    fake.comfy_held, fake.comfy_pending = 30.0, 2           # between jobs: nothing running, two waiting
    status, reply = await arb.request("chat", ask(["think:31b", "json:27b"], 40))
    assert status == 202 and fake.frees == 0 and stops(fake) == []
    assert reply["purpose"] == "image generation (ComfyUI): 0 running, 2 waiting"


async def test_vram_the_card_shows_for_the_process_counts_when_torch_reports_little(fake):
    """The incident: torch said 96 MB while the process held 26 GB of node caches."""
    arb = make_arbiter(fake, comfyui=PAUSE)
    fake.comfy_held = 0.096
    fake.extra = [("GPU-bbb", 2549, "/srv/ComfyUI/.venv/bin/python", 26 * 1024)]
    comfy = (await arb.host.snapshot()).comfy
    assert comfy.torch_gb == pytest.approx(0.1, abs=0.01) and comfy.process_gb == pytest.approx(27.92, abs=0.05)
    assert comfy.held_gb == comfy.process_gb                # the card's figure wins
    status, _ = await arb.request("chat", ask(["think:31b"], 21))
    assert fake.frees == 1                                  # it was recognised as the holder
    freed = next(a for a in arb.actions if a["action"] == "comfyui_freed")
    assert freed["held_before_gb"] == pytest.approx(27.92, abs=0.05)
    # without the process match the 26 GB is "another program": nothing is freed
    fake2 = FakeHost()
    fake2.comfy_held = 0.096
    fake2.extra = [("GPU-bbb", 2549, "/srv/ComfyUI/.venv/bin/python", 26 * 1024)]
    arb2 = make_arbiter(fake2, comfyui={**PAUSE, "process_match": ""})
    status, reply = await arb2.request("chat", ask(["think:31b"], 21))
    assert status == 202 and fake2.frees == 0


# ── health-checked starts ────────────────────────────────────────────────────────────

class FakeControl:
    """Stands in for the host control socket."""

    def __init__(self, fake):
        self.fake = fake
        self.requests = []
        self.start_brings_up = True

    async def __call__(self, request, timeout_s):
        self.requests.append(request)
        action = request["action"]
        if action == "stop":
            self.fake.comfy_up, self.fake.comfy_held = False, 0.0
            return {"ok": True}
        if action == "start":
            if self.start_brings_up:
                self.fake.comfy_up = True
            return {"ok": True}
        if action == "journal":
            return {"ok": True, "lines": [f"line {i}" for i in range(request["n"])]}
        return {"ok": False, "error": "unknown"}


def with_control(fake, **cfg):
    arb = make_arbiter(fake, comfyui={"control_socket": "/run/test/ctl.sock", **cfg})
    control = FakeControl(fake)
    arb.host.control = control
    return arb, control


async def test_the_control_socket_stops_and_starts_the_service_instead_of_commands(fake):
    arb, control = with_control(fake)
    fake.comfy_held = 30.0
    _, reply = await arb.request("chat", ask(["think:31b", "json:27b"], 40))
    assert reply["granted"] and [r["action"] for r in control.requests] == ["stop"]
    assert [c for c in fake.commands if c[0] != "nvidia-smi"] == []
    await arb.release(reply["lease"]["id"], "chat")
    assert [r["action"] for r in control.requests] == ["stop", "start"]
    fake.clock += 5
    await arb.tick()
    assert arb.state()["comfyui"]["state"] == "up"


async def test_a_start_that_does_not_come_up_is_failed_with_the_journal_and_retried(fake):
    arb, control = with_control(fake, start_timeout_s=60, journal_lines=50)
    fake.comfy_held = 30.0
    _, reply = await arb.request("chat", ask(["think:31b", "json:27b"], 40))
    control.start_brings_up = False                         # unit active, but never answers
    await arb.release(reply["lease"]["id"], "chat")
    assert arb.state()["comfyui"]["state"] == "starting"
    for _ in range(11):                                     # 55 s: still within the timeout
        fake.clock += 5
        await arb.tick()
    assert arb.failure is None
    fake.clock += 10
    await arb.tick()
    state = arb.state()["comfyui"]
    assert state["state"] == "failed" and state["failure"]["attempts"] == 1
    assert "did not answer GET /system_stats within 60s" in state["failure"]["reason"]
    assert len(state["failure"]["journal"]) == 50 and state["failure"]["journal"][0] == "line 0"
    assert {"action": "journal", "n": 50} in control.requests
    assert arb.actions[0]["action"] == "comfyui_start_failed" and "comfyui_restart" in arb.degraded()
    # retried after the backoff; this time it comes up and the failure is kept for diagnosis
    control.start_brings_up = True
    for _ in range(4):
        fake.clock += 5
        await arb.tick()
    state = arb.state()["comfyui"]
    assert state["state"] == "up" and state["failure"] is None and state["last_failure"]["attempts"] == 1
    assert arb.actions[0]["action"] == "comfyui_started" and arb.actions[0]["after_failures"] == 1


async def test_an_unhealthy_service_whose_port_answers_is_not_counted_as_started(fake):
    arb = make_arbiter(fake, comfyui={**PAUSE, "start_timeout_s": 30})
    fake.comfy_held = 30.0
    fake.comfy_starts_healthy = False                      # /queue answers, /system_stats does not
    _, reply = await arb.request("chat", ask(["think:31b", "json:27b"], 40))
    await arb.release(reply["lease"]["id"], "chat")
    for _ in range(8):
        fake.clock += 5
        await arb.tick()
    assert arb.state()["comfyui"]["state"] == "failed"     # and stays so while it retries
    assert arb.failure["journal"][0].startswith("(no control socket configured")


async def test_a_control_socket_that_is_not_there_is_a_failed_stop_not_a_crash(fake):
    arb = make_arbiter(fake, comfyui={"control_socket": "/nonexistent/ctl.sock"})
    fake.comfy_held = 30.0
    status, _ = await arb.request("chat", ask(["think:31b", "json:27b"], 40))
    assert status == 202 and arb.actions[0]["action"] == "comfyui_stop_failed"
    assert "control socket" in arb.actions[0]["reason"]


async def test_the_real_control_client_talks_one_json_line(fake, tmp_path):
    path = str(tmp_path / "ctl.sock")
    seen = []

    async def handle(reader, writer):
        seen.append(json.loads(await reader.readline()))
        writer.write(b'{"ok": true, "lines": ["a", "b"]}\n')
        await writer.drain()
        writer.close()
    server = await asyncio.start_unix_server(handle, path=path)
    try:
        arb = make_arbiter(fake, comfyui={"control_socket": path})
        arb.host.control_socket = path
        assert await arb._journal(2) == ["a", "b"]
        assert seen == [{"action": "journal", "n": 2}]
    finally:
        server.close()


# ── models that do not fit ───────────────────────────────────────────────────────────

async def test_a_model_loaded_partly_on_the_cpu_is_unloaded_after_the_grace_and_recorded(fake):
    arb = make_arbiter(fake, split_grace_s=10)
    fake.resident, fake.on_gpu = {"think:31b": 21.0}, {"think:31b": 8.4}     # 60% on the CPU
    await arb.tick()
    assert fake.unloads == [] and "model_split" in arb.degraded()
    assert arb.state()["splits"][0] == {**arb.state()["splits"][0], "model": "think:31b", "cpu_gb": 12.6}
    fake.clock += 10
    await arb.tick()
    assert fake.unloads == ["think:31b"]
    act = arb.actions[0]
    assert act["action"] == "model_split_unloaded" and act["cpu_gb"] == 12.6 and act["gpu_gb"] == 8.4
    assert "model_split" not in arb.degraded()


async def test_after_a_split_unload_a_lease_for_it_is_told_there_is_not_enough_vram(fake):
    arb = make_arbiter(fake, split_grace_s=0)
    fake.extra = [("GPU-bbb", 999, "/opt/other/render", 24 * 1024)]   # something else fills the big card
    fake.resident, fake.on_gpu = {"think:31b": 21.0}, {"think:31b": 8.0}
    await arb.tick()
    assert fake.unloads == ["think:31b"]
    status, reply = await arb.request("chat", ask(["think:31b"], 21))
    assert status == 202 and reply["holder"] == "model host"
    assert reply["purpose"].startswith("not enough free VRAM for think:31b: needs about 21.0 GB")
    assert "loaded partly on the CPU" in reply["purpose"]


async def test_report_mode_only_records_and_off_ignores(fake):
    arb = make_arbiter(fake, split_guard="report", split_grace_s=0)
    fake.resident, fake.on_gpu = {"think:31b": 21.0}, {"think:31b": 8.4}
    await arb.tick()
    await arb.tick()
    assert fake.unloads == [] and [a["action"] for a in arb.actions] == ["model_split"]   # once
    arb = make_arbiter(fake, split_guard="off", split_grace_s=0)
    await arb.tick()
    assert fake.unloads == [] and list(arb.actions) == []


async def test_a_model_wholly_on_the_gpu_is_left_alone(fake):
    arb = make_arbiter(fake, split_grace_s=0)
    fake.resident = {"think:31b": 21.0, "embed": 0.3}
    await arb.tick()
    fake.clock += 60
    await arb.tick()
    assert fake.unloads == [] and arb.state()["splits"] == []
    assert all(r["split"] is False for r in arb.state()["resident"])


async def test_in_a_container_the_host_agent_names_the_image_services_vram(fake):
    """nvidia-smi in a container lists no host processes; the host agent does, with units."""
    fake.container_view = True
    fake.comfy_held = 0.0                                     # torch: nothing
    fake.extra = [("GPU-bbb", 2549, "/srv/x/python", 26 * 1024)]   # on the card (counted in used)
    fake.agent_procs = [(1, 2549, "/srv/x/.venv/bin/python", 26 * 1024, "comfyui.service")]
    arb = make_arbiter(fake, comfyui=PAUSE, host_agent_url="http://host-agent.test:4780")
    comfy = (await arb.host.snapshot()).comfy
    assert comfy.process_gb == pytest.approx(27.92, abs=0.05)      # matched by its unit
    await arb.tick()
    holders = [e["holder"] for e in arb.state()["external"]]
    assert holders.count("comfyui") == 1 and "python" not in holders      # listed once, as itself
    status, _ = await arb.request("chat", ask(["think:31b"], 21))
    assert fake.frees == 1
    # without the agent the same host shows nothing to free
    fake2 = FakeHost()
    fake2.container_view, fake2.extra = True, [("GPU-bbb", 2549, "/srv/x/python", 26 * 1024)]
    arb2 = make_arbiter(fake2, comfyui=PAUSE)
    assert (await arb2.host.snapshot()).comfy.process_gb is None


async def test_a_host_agent_that_does_not_answer_is_degraded_not_fatal(fake):
    arb = make_arbiter(fake, host_agent_url="http://nowhere.test:4780")
    await arb.tick()
    assert "host_agent" in arb.degraded()


async def test_a_model_server_held_at_its_memory_limit_is_degraded(fake):
    """At MemoryHigh with swap used up the model server hangs instead of failing:
    the host agent sees it, and the arbiter's /health says so."""
    fake.agent_problems = [
        {"id": "throttled:ollama.service", "severity": "red", "unit": "ollama.service",
         "title": "ollama.service is held at its memory limit", "detail": "14.0 of MemoryHigh 14.0 GB"},
        {"id": "throttled:comfyui.service", "severity": "amber", "unit": "comfyui.service",
         "title": "comfyui.service is held at its memory limit", "detail": "reclaim is keeping up"},
        {"id": "swap", "severity": "red", "title": "Swap in heavy use"}]
    arb = make_arbiter(fake, host_agent_url="http://host-agent.test:4780")
    await arb.tick()
    assert "ollama_throttled" in arb.degraded()
    assert "comfyui_throttled" not in arb.degraded()            # amber: not yet stuck
    fake.agent_problems = []
    await arb.tick()
    assert "ollama_throttled" not in arb.degraded()             # clears with the next reading
