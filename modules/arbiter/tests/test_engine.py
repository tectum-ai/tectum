"""The lease rules, against a fake host (mocked nvidia-smi, /api/ps, /queue)."""

import pytest

from tectum_arbiter.engine import LeaseError
from tectum_arbiter.testing import FakeHost, make_arbiter

PAUSE = {"stop_command": "svc stop images", "start_command": "svc start images"}


def ask(models, gb, purpose="answering a question", **more):
    return {"purpose": purpose, "models": models, "vram_gb": gb, **more}


def host_changes(fake):
    """Everything the arbiter did to the host: unloads, and commands other than nvidia-smi."""
    return fake.unloads, [c for c in fake.commands if c[0] != "nvidia-smi"]


async def test_a_lease_is_granted_when_it_fits_and_resident_models_cost_nothing(fake):
    arb = make_arbiter(fake)
    status, reply = await arb.request("reason", ask(["small:9b", "mid:12b"], 17.5, run_id=7))
    assert status == 200 and reply["granted"] is True and reply["busy"] is False
    lease = reply["lease"]
    assert lease["models"] == ["small:9b", "mid:12b"] and lease["renew_every_s"] == 15.0
    assert arb.leases[lease["id"]].loaded == ["small:9b", "mid:12b"]      # nothing was resident
    # granted but not loaded yet: its room is spoken for, so 47 GB is not handed out twice
    status, second = await arb.request("fetch", ask(["think:31b"], 24))
    assert status == 200
    status, third = await arb.request("memory", ask(["json:27b"], 20))
    assert status == 202 and third["busy"] is True and third["granted"] is False
    assert third["holder"] == "reason" and third["purpose"] == "answering a question"
    assert third["position"] == 1 and "run_id" not in third and third["lease_id"]
    assert third["message"].startswith("Model host busy: answering a question; back in about 10 min.")
    assert third["message"].endswith("Your request is #1 in line.")
    # a host that is full of this lease's own models is no obstacle to it
    fake.resident = {"small:9b": 20.0, "mid:12b": 26.0}
    arb2 = make_arbiter(fake)
    status, reply = await arb2.request("reason", ask(["small:9b", "mid:12b"], 17.5))
    assert status == 200 and arb2.leases[reply["lease"]["id"]].loaded == []
    assert reply["resident"] == {"small:9b": 20.0, "mid:12b": 26.0}
    assert host_changes(fake) == ([], [])


async def test_interactive_goes_ahead_of_normal_and_background_but_running_work_is_never_killed(fake):
    arb = make_arbiter(fake, comfyui=PAUSE)
    fake.comfy_running, fake.comfy_pending, fake.comfy_held = 1, 2, 30.0     # a job is rendering
    _, background = await arb.request("bulk", ask(["mid:12b"], 30, "nightly re-embedding", priority="background"))
    _, normal = await arb.request("reason", ask(["mid:12b"], 30, "a research run", priority="normal"))
    _, urgent = await arb.request("chat", ask(["mid:12b"], 30, "someone is waiting at a prompt",
                                              priority="interactive"))
    assert [l.holder for l in arb.queue()] == ["chat", "reason", "bulk"]
    assert urgent["position"] == 1 and urgent["busy"] is True
    # even the interactive one waits for the running job, and is told what it is waiting for
    assert urgent["holder"] == "comfyui"
    assert urgent["purpose"] == "image generation (ComfyUI): 1 running, 2 waiting"
    assert urgent["eta_s"] == 360                       # three jobs of about two minutes
    assert "back in about 6 min. Your request is #1 in line." in urgent["message"]
    assert host_changes(fake) == ([], [])               # nothing stopped, nothing interrupted
    # the others are behind it: same obstacle, plus the leases ahead of them
    state = arb.state()
    assert [(q["position"], q["holder"], q["eta_s"]) for q in state["queue"]] == [
        (1, "chat", 360), (2, "reason", 960), (3, "bulk", 1560)]

    # the job finishes and the service empties its queue and its memory: first in line goes
    fake.comfy_running = fake.comfy_pending = 0
    fake.comfy_held = 0.0
    status, reply = await arb.renew(urgent["lease_id"], "chat")
    assert status == 200 and reply["granted"] is True
    assert (await arb.renew(normal["lease_id"], "reason"))[0] == 202      # 30 GB is spoken for
    assert (await arb.renew(background["lease_id"], "bulk"))[1]["position"] == 2


async def test_a_lease_that_stops_renewing_expires_and_so_does_a_place_in_the_queue(fake):
    arb = make_arbiter(fake, lease_ttl_s=45)
    _, first = await arb.request("reason", ask(["think:31b"], 30))
    _, waiting = await arb.request("fetch", ask(["json:27b"], 30))
    assert waiting["busy"] is True
    fake.clock += 30
    await arb.renew(first["lease"]["id"], "reason")       # the holder is alive
    fake.clock += 30                                      # the one in the queue never renewed
    await arb.tick()
    assert len(arb.leases) == 1 and arb.queue() == []
    with pytest.raises(LeaseError) as gone:
        await arb.renew(waiting["lease_id"], "fetch")
    assert gone.value.status == 404
    fake.clock += 50                                      # now the holder goes silent too
    fake.loads(first)
    await arb.tick()
    assert arb.leases == {} and fake.unloads == ["think:31b"]        # what it loaded goes with it
    assert arb.actions[0]["action"] == "models_unloaded" and "not renewed" in arb.actions[0]["reason"]

    # max_s is the longest a lease lasts, however faithfully it is renewed
    _, capped = await arb.request("reason", ask(["small:9b"], 8, max_s=60))
    for _ in range(3):
        fake.clock += 20
        assert (await arb.renew(capped["lease"]["id"], "reason"))[0] == 200
    fake.clock += 20
    with pytest.raises(LeaseError, match="max_s"):
        await arb.renew(capped["lease"]["id"], "reason")
    assert capped["lease"]["id"] not in arb.leases
    # somebody else cannot renew or release a lease that is not theirs
    _, mine = await arb.request("reason", ask(["small:9b"], 8))
    for call in (arb.renew, arb.release):
        with pytest.raises(LeaseError):
            await call(mine["lease"]["id"], "fetch")


async def test_release_unloads_what_the_lease_loaded_and_nothing_else(fake):
    fake.resident = {"embed": 0.3, "someone-elses:27b": 17.0}       # there before any lease
    arb = make_arbiter(fake)
    _, one = await arb.request("reason", ask(["small:9b", "mid:12b", "embed"], 17))
    _, two = await arb.request("fetch", ask(["mid:12b"], 8))
    assert arb.leases[one["lease"]["id"]].loaded == ["small:9b", "mid:12b"]     # embed was resident
    fake.loads(one)
    out = await arb.release(one["lease"]["id"], "reason")
    # small was loaded by this lease: unloaded. mid is still used by the other lease: kept.
    # embed and the other program's model were resident before: never touched.
    assert out == {"released": True, "unloaded": ["small:9b"]} and fake.unloads == ["small:9b"]
    assert set(fake.resident) == {"embed", "someone-elses:27b", "mid:12b"}
    # the last lease that asked for mid goes: now it is unloaded too. The other program's
    # model and the one that was there before any lease are still where they were.
    assert (await arb.release(two["lease"]["id"], "fetch"))["unloaded"] == ["mid:12b"]
    assert fake.unloads == ["small:9b", "mid:12b"] and set(fake.resident) == {"embed", "someone-elses:27b"}


async def test_a_model_an_earlier_lease_left_behind_is_called_that_and_still_only_waited_for(fake):
    arb = make_arbiter(fake, lease_ttl_s=45)
    _, dying = await arb.request("reason", ask(["small:9b"], 8))       # its holder is about to be killed
    fake.loads(dying)
    fake.clock += 30
    _, successor = await arb.request("reason", ask(["small:9b"], 8))   # the same run, picked up again
    assert arb.leases[successor["lease"]["id"]].loaded == []           # it found the model resident
    fake.clock += 30
    await arb.renew(successor["lease"]["id"], "reason")
    await arb.tick()                                                   # the first lease expires
    assert len(arb.leases) == 1 and fake.unloads == []                 # the model is in use: kept
    await arb.release(successor["lease"]["id"], "reason")
    assert fake.unloads == []                                          # not the successor's to unload
    leftover = arb.state()["external"][0]
    assert leftover["purpose"] == "model small:9b, left loaded by an earlier lease"
    del fake.resident["small:9b"]                                      # keep_alive took it
    await arb.tick()
    assert arb.state()["external"] == [] and arb._ours == set()


async def test_another_programs_model_is_waited_for_and_never_unloaded(fake):
    fake.resident, fake.expires = {"someone-elses:70b": 41.0}, {"someone-elses:70b": 240}
    arb = make_arbiter(fake)
    status, reply = await arb.request("reason", ask(["small:9b", "mid:12b"], 17.5))
    assert status == 202 and reply["holder"] == "ollama"
    assert reply["purpose"] == "model someone-elses:70b, loaded by another program"
    assert 230 <= reply["eta_s"] <= 240 and "back in about 4 min" in reply["message"]
    for _ in range(5):
        fake.clock += 10
        assert (await arb.renew(reply["lease_id"], "reason"))[0] == 202
    assert fake.unloads == []                              # waited, not pushed out
    state = arb.state()
    assert state["external"][0]["holder"] == "ollama" and state["external"][0]["vram_gb"] == 41.0
    assert state["resident"][0]["used_by"] is None
    del fake.resident["someone-elses:70b"]                 # it left by itself
    assert (await arb.renew(reply["lease_id"], "reason"))[0] == 200


async def test_the_idle_image_service_is_stopped_for_a_lease_and_started_again_after(fake, tmp_path):
    state_file = tmp_path / "arbiter.json"
    arb = make_arbiter(fake, comfyui=PAUSE, state_file=state_file)
    fake.comfy_held = 30.0                                 # idle, but sitting on 30 GB
    status, reply = await arb.request("reason", ask(["think:31b", "json:27b"], 40, "trade research"))
    assert ["svc", "stop", "images"] in fake.commands      # no job was running: stopped
    assert status == 200 and reply["granted"] is True
    assert reply["note"] == "ComfyUI paused for trade research; restarts when done"
    stopped = arb.actions[0]
    assert stopped["action"] == "comfyui_stopped" and stopped["holder"] == "reason"
    assert stopped["purpose"] == "trade research" and stopped["held_gb"] == 30.0
    assert stopped["freed_gb"] == pytest.approx(30.0, abs=0.1) and stopped["at"]
    assert state_file.exists()                             # remembered across a restart
    state = arb.state()
    assert state["external"][0] == {**state["external"][0], "holder": "comfyui", "paused": True,
                                    "purpose": "ComfyUI paused for trade research; restarts when done"}
    assert state["message"].endswith("ComfyUI paused for trade research; restarts when done.")
    assert state["comfyui"]["paused"] is True and state["comfyui"]["reachable"] is False
    # someone who has to wait now is told about the pause as well
    _, other = await arb.request("fetch", ask(["mid:12b"], 40))
    assert other["busy"] is True and "ComfyUI paused for trade research" in other["message"]
    await arb.release(other["lease_id"], "fetch")

    assert ["svc", "start", "images"] not in fake.commands
    await arb.release(reply["lease"]["id"], "reason")      # the last lease that needed the room
    assert ["svc", "start", "images"] in fake.commands
    # started is not up: it counts once it answers /system_stats, at the next look
    assert arb.actions[0]["action"] == "comfyui_start_requested" and arb.state()["comfyui"]["state"] == "starting"
    fake.clock += 5
    await arb.tick()
    assert arb.paused is None and not state_file.exists()
    assert arb.actions[0]["action"] == "comfyui_started" and arb.actions[0]["paused_for"] == "trade research"
    assert arb.state()["comfyui"]["paused"] is False and fake.comfy_up is True
    assert arb.state()["comfyui"]["state"] == "up"


async def test_a_running_image_job_is_waited_for_then_the_service_is_stopped(fake):
    arb = make_arbiter(fake, comfyui=PAUSE)
    fake.comfy_running, fake.comfy_held = 1, 30.0
    status, reply = await arb.request("reason", ask(["think:31b", "json:27b"], 40))
    assert status == 202 and reply["holder"] == "comfyui" and host_changes(fake) == ([], [])
    fake.clock += 10
    assert (await arb.renew(reply["lease_id"], "reason"))[0] == 202 and host_changes(fake)[1] == []
    fake.comfy_running = 0                                 # the job is done; the memory is still held
    assert (await arb.renew(reply["lease_id"], "reason"))[0] == 200
    assert host_changes(fake)[1] == [["svc", "stop", "images"]]


async def test_without_both_commands_the_image_service_is_never_stopped_and_background_never_asks(fake):
    fake.comfy_held = 30.0
    for comfyui in ({}, {"stop_command": "svc stop images"}):      # none, or a stop without a start
        arb = make_arbiter(fake, comfyui=comfyui)
        status, reply = await arb.request("reason", ask(["think:31b", "json:27b"], 40))
        assert status == 202 and reply["holder"] == "comfyui"
        assert reply["purpose"] == "image generation (ComfyUI): idle, holding 30.0 GB"
        assert reply["eta_s"] is None and reply["message"] == (
            "Model host busy: image generation (ComfyUI): idle, holding 30.0 GB. "
            "Your request is #1 in line.")
    arb = make_arbiter(fake, comfyui=PAUSE)
    status, _ = await arb.request("bulk", ask(["think:31b", "json:27b"], 40, priority="background"))
    assert status == 202 and host_changes(fake) == ([], [])       # background work waits instead


async def test_a_stop_command_that_fails_leaves_the_lease_waiting_and_is_not_hammered(fake):
    arb = make_arbiter(fake, comfyui={"stop_command": "stopper now", "start_command": "svc start images"})
    fake.comfy_held, fake.fail_commands = 30.0, {"stopper"}
    status, reply = await arb.request("reason", ask(["think:31b", "json:27b"], 40))
    assert status == 202 and reply["holder"] == "comfyui" and arb.paused is None
    assert arb.actions[0]["action"] == "comfyui_stop_failed" and arb.actions[0]["reason"] == "exit code 1"
    for _ in range(5):
        fake.clock += 5
        await arb.renew(reply["lease_id"], "reason")
    assert sum(1 for c in fake.commands if c[0] == "stopper") == 1        # once a minute, not once a look
    fake.clock += 60
    await arb.renew(reply["lease_id"], "reason")
    assert sum(1 for c in fake.commands if c[0] == "stopper") == 2
    assert ["svc", "start", "images"] not in fake.commands                # never stopped: nothing to start


async def test_a_service_that_will_not_start_is_retried_with_backoff_and_shown(fake, tmp_path):
    arb = make_arbiter(fake, comfyui={"stop_command": "svc stop images", "start_command": "starter up"},
                       state_file=tmp_path / "s.json")
    fake.comfy_held = 30.0
    fake.fail_commands = {"starter"}
    _, reply = await arb.request("reason", ask(["think:31b", "json:27b"], 40, "a long run"))
    await arb.release(reply["lease"]["id"], "reason")

    def starts():
        return sum(1 for c in fake.commands if c[0] == "starter")

    assert starts() == 1 and arb.paused is not None and arb.start_failures == 1
    assert "comfyui_restart" in arb.degraded()
    assert arb.actions[0]["action"] == "comfyui_start_failed" and arb.actions[0]["retry_in_s"] == 5
    await arb.tick()
    assert starts() == 1                                   # not hammered: 5 s have not passed
    seen = []
    for _ in range(40):
        fake.clock += 5
        await arb.tick()
        seen.append(starts())
    assert seen[0] == 2 and seen[-1] < 12 and seen[-1] >= 5        # 5, 10, 20, 40, 80... seconds apart
    state = arb.state()
    assert state["comfyui"]["paused"] is True and state["comfyui"]["start_failures"] == seen[-1]
    assert "start failed" in state["external"][0]["purpose"] and "retrying" in state["message"]
    # an arbiter that restarts in this state still knows the service is down, and starts it
    fake.fail_commands = set()
    reborn = make_arbiter(fake, comfyui={"stop_command": "svc stop images", "start_command": "starter up"},
                          state_file=tmp_path / "s.json")
    assert reborn.paused is not None
    await reborn.tick()
    assert reborn.actions[0]["action"] == "comfyui_start_requested"
    fake.comfy_up = True                                   # what "starter up" did
    await reborn.tick()
    assert reborn.paused is None and reborn.actions[0]["action"] == "comfyui_started"
    assert not (tmp_path / "s.json").exists()


TRADE = {"max_model_gb": 16, "clients": {
    "trade": {"max_model_gb": 36, "priority": "normal", "exclusive_allowed": True,
              "schedule": [{"cron": "35 9 * * 1-5", "tz": "America/New_York", "label": "Trade research"}]},
    "bulk": {"priority": "background", "allow_large": True}}}


async def test_the_whole_host_is_leased_only_when_nothing_else_holds_what_may_not_be_freed(fake):
    arb = make_arbiter(fake, models=TRADE, comfy=False)
    with pytest.raises(LeaseError) as no:                  # no profile: may not take the host
        await arb.request("reason", ask(["small:9b"], 8, exclusive=True))
    assert no.value.status == 403 and "exclusive_allowed" in no.value.message

    fake.resident, fake.expires = {"someone-elses:9b": 6.0}, {"someone-elses:9b": 90}
    exclusive = ask(["think:31b", "json:27b"], 44, "trade research, think pass", exclusive=True)
    status, waiting = await arb.request("trade", exclusive)
    assert status == 202 and waiting["holder"] == "ollama" and fake.unloads == []   # waited for
    fake.resident = {}
    status, held = await arb.renew(waiting["lease_id"], "trade")
    assert status == 200 and held["lease"]["exclusive"] is True
    # while the host is taken whole, nothing else is granted, however small
    status, small = await arb.request("reason", ask(["embed"], 0.5))
    assert status == 202 and small["holder"] == "trade" and small["purpose"] == "trade research, think pass"
    await arb.release(held["lease"]["id"], "trade")
    assert (await arb.renew(small["lease_id"], "reason"))[0] == 200

    # another lease, or GPU work nobody can name, also stands in the way; a desktop does not
    arb = make_arbiter(fake, models=TRADE, comfy=False, exclusive_tolerance_gb=4)
    fake.extra = [("GPU-aaa", 2210, "Xorg", 400)]
    assert (await arb.request("trade", exclusive))[0] == 200
    arb = make_arbiter(fake, models=TRADE, comfy=False, exclusive_tolerance_gb=4)
    fake.extra = [("GPU-bbb", 555, "render-farm", 9000)]
    status, blocked = await arb.request("trade", exclusive)
    assert status == 202 and "other GPU work holding" in blocked["purpose"] and "render-farm" in blocked["purpose"]


async def test_the_image_service_is_stopped_for_a_whole_host_lease_too(fake):
    arb = make_arbiter(fake, models=TRADE, comfyui=PAUSE)
    fake.comfy_held = 6.0
    status, reply = await arb.request("trade", ask(["think:31b"], 44, "trade research", exclusive=True))
    assert status == 200 and ["svc", "stop", "images"] in fake.commands
    await arb.release(reply["lease"]["id"], "trade")
    assert ["svc", "start", "images"] in fake.commands


async def test_each_client_is_held_to_its_own_cap_priority_and_schedule(fake):
    arb = make_arbiter(fake, models=TRADE)
    # a client with no profile gets the default cap (16 GB): the 20 GB model is refused
    with pytest.raises(LeaseError) as capped:
        await arb.request("reason", ask(["think:31b"], 24))
    assert capped.value.status == 403 and "over models.max_model_gb (16)" in capped.value.message
    # the trading client keeps its 31B and 27B models (its cap is 36), but not a 70B one
    status, reply = await arb.request("trade", ask(["think:31b", "json:27b"], 44, "trade research"))
    assert status == 200
    with pytest.raises(LeaseError) as too_big:
        await arb.request("trade", ask(["deep:70b"], 44))
    assert "over models.max_model_gb (36)" in too_big.value.message
    await arb.release(reply["lease"]["id"], "trade")
    # allow_large in a profile lifts the cap for that client
    assert (await arb.request("bulk", ask(["deep:70b"], 44)))[0] == 200
    # priority: what it asks for, but no higher than its profile says
    assert arb.granted()[0].priority == "background"
    _, t = await arb.request("trade", ask(["small:9b"], 8, priority="interactive"))
    assert next(l for l in arb.leases.values() if l.identity == "trade").priority == "normal"
    # bad requests are refused with a reason
    for bad in ({"models": ["small:9b"]}, ask("small:9b", 8), ask(["small:9b"], "lots"),
                ask(["small:9b"], 8, priority="urgent"), ask(["small:9b"], 9999), ask(["small:9b"], 8, max_s=10**9)):
        with pytest.raises(LeaseError) as err:
            await arb.request("trade", bad)
        assert err.value.status == 422
    # the declared window is shown; it reserves nothing
    shown = arb.state()["schedules"]
    assert len(shown) == 1 and shown[0]["client"] == "trade" and shown[0]["label"] == "Trade research"
    assert shown[0]["message"].startswith("Trade research due at 09:35 E") and shown[0]["in_s"] > 0


async def test_state_has_the_keys_a_status_page_reads(fake):
    arb = make_arbiter(fake, models=TRADE)
    fake.resident, fake.expires = {"someone-elses:9b": 6.0}, {"someone-elses:9b": 100}
    fake.extra = [("GPU-aaa", 2210, "/usr/lib/xorg/Xorg", 300)]
    fake.comfy_running, fake.comfy_held = 1, 4.0
    await arb.tick()
    idle = arb.state()
    assert idle["busy"] is True and idle["message"].startswith("Model host busy: image generation (ComfyUI): 1 running")
    _, held = await arb.request("reason", ask(["small:9b"], 8, "answering a question", run_id=41))
    _, waits = await arb.request("trade", ask(["think:31b", "json:27b"], 44, "trade research", run_id="t-9"))
    fake.loads(held)
    await arb.tick()
    state = arb.state()
    assert set(state) >= {"busy", "message", "cards", "holders", "external", "queue"}
    assert state["busy"] is True and state["message"].startswith("Model host busy: reason: answering a question")
    assert [set(c) for c in state["cards"]] == [{"index", "name", "vram_used_gb", "vram_total_gb", "models",
                                                 "util_pct", "quiet_s"}] * 2
    assert state["cards"][0]["models"] == [] and state["cards"][0]["vram_total_gb"] == 12.88
    assert state["cards"][1]["models"] == ["someone-elses:9b", "small:9b"]      # the card the server runs on
    holder = state["holders"][0]
    assert {k: holder[k] for k in ("holder", "purpose", "card", "vram_gb", "run_id")} == {
        "holder": "reason", "purpose": "answering a question", "card": None, "vram_gb": 8.0, "run_id": 41}
    assert holder["since"].endswith("+00:00")
    assert all(set(e) >= {"holder", "purpose", "card", "vram_gb", "since"} for e in state["external"])
    assert [e["holder"] for e in state["external"]] == ["comfyui", "ollama", "Xorg"]
    assert state["external"][2]["card"] == 0 and state["external"][1]["leaves_in_s"] <= 100
    queued = state["queue"][0]
    assert {k: queued[k] for k in ("position", "holder", "purpose", "run_id")} == {
        "position": 1, "holder": "trade", "purpose": "trade research", "run_id": "t-9"}
    assert "eta_s" in queued and state["degraded"] == []
    used_by = {r["model"]: r["used_by"] for r in state["resident"]}
    assert used_by == {"someone-elses:9b": None, "small:9b": "reason"}

    # nothing going on at all
    quiet = FakeHost()
    calm = make_arbiter(quiet)
    await calm.tick()
    assert calm.state()["busy"] is False and calm.state()["message"] == "Model host free."
    assert calm.state()["holders"] == calm.state()["external"] == calm.state()["queue"] == []


async def test_the_arbiter_works_with_its_probes_missing(fake):
    fake.nvidia = False
    arb = make_arbiter(fake, gpu_total_gb=44)              # the cards cannot be read: told the size
    fake.resident = {"someone-elses:27b": 30.0}
    status, reply = await arb.request("reason", ask(["small:9b", "mid:12b"], 17.5))
    assert status == 202 and reply["holder"] == "ollama" and arb.degraded() == ["nvidia_smi"]
    state = arb.state()
    assert state["cards"] == [{"index": None, "name": "host (cards not readable)", "vram_used_gb": 30.0,
                               "vram_total_gb": 44.0, "models": ["someone-elses:27b"]}]
    # nothing readable at all: the queue is still kept in order, and that is said
    fake.ollama_up = fake.comfy_up = False
    blind = make_arbiter(fake)
    assert (await blind.request("reason", ask(["small:9b"], 8)))[0] == 200
    assert blind.degraded() == ["capacity_unknown", "nvidia_smi", "ollama"]
