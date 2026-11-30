"""A model wholly in VRAM but spread across both cards while it would fit on one: the
model server's processes, as nvidia-smi lists them per card (mocked), place it; the idle
image service on the card it would fit on is freed first when that is needed; then the
model is unloaded so it can load whole. Never under a granted lease, and not again when
the model server spreads it a second time by itself."""

import pytest

from tectum_arbiter.probes import Card, Proc, Resident, model_arg, parse_show_blobs, place_models
from tectum_arbiter.testing import FakeHost, make_arbiter

SERVER = "/usr/local/lib/ollama/llama-server"
BIG, SMALL = "GPU-bbb", "GPU-aaa"          # card 1 (32 GiB) and card 0 (12 GiB)
BLOB_A, BLOB_B, BLOB_P = "a" * 64, "b" * 64, "c" * 64


@pytest.fixture
def fake():
    f = FakeHost()
    f.resident = {"think:31b": 18.6}                      # all on the cards: /api/ps says size_vram == size
    f.model_procs = [(BIG, 5150, SERVER, 13200), (SMALL, 5150, SERVER, 4500)]   # but across both
    return f


def spread_events(arb):
    """Oldest first (the arbiter keeps its newest action first)."""
    return [a for a in reversed(arb.actions) if a["action"] == "model_gpu_spread"]


def ask(models, gb, purpose="answering a question"):
    return {"purpose": purpose, "models": models, "vram_gb": gb}


async def test_a_model_spread_across_cards_that_fits_on_the_big_one_is_unloaded(fake):
    arb = make_arbiter(fake, split_grace_s=0)
    await arb.host.snapshot()
    arb.snap = await arb.host.snapshot()
    assert arb.snap.placement == {"think:31b": {1: 13.84, 0: 4.72}}
    assert "model_gpu_spread" in arb.degraded()
    await arb.tick()
    assert fake.unloads == ["think:31b"] and fake.frees == 0
    (ev,) = spread_events(arb)
    assert ev["outcome"] == "unloaded" and ev["fits_on_card"] == 1 and ev["fits_on"] == "Fake RTX Large"
    assert ev["cards"] == {"0": 4.72, "1": 13.84} and ev["need_gb"] == 18.56 and ev["comfyui_freed"] is False
    assert "model_gpu_spread" not in arb.degraded()        # gone with the model


async def test_the_idle_image_service_on_the_big_card_is_freed_first_when_it_holds_the_room(fake):
    fake.comfy_held, fake.comfy_after_free = 20.0, 0.4    # idle, holding most of the big card
    fake.extra = [(BIG, 77, "/srv/ComfyUI/.venv/bin/python", 100)]
    arb = make_arbiter(fake, split_grace_s=0)
    await arb.tick()
    assert fake.frees == 1 and fake.unloads == ["think:31b"]
    freed = next(a for a in arb.actions if a["action"] == "comfyui_freed_for_split")
    assert freed["cause"] == "gpu_spread" and freed["dropped"] is True and freed["model"] == "think:31b"
    (ev,) = spread_events(arb)
    assert ev["outcome"] == "unloaded" and ev["comfyui_freed"] is True and ev["fits_on_card"] == 1
    posts = [p for m, p in fake.requests if m == "POST"]
    assert posts.index("/free") < posts.index("/api/generate")


async def test_a_busy_image_service_is_left_alone_and_a_model_with_no_card_to_fit_on_stays(fake):
    fake.comfy_held, fake.comfy_running = 20.0, 1          # working: never freed
    fake.extra = [(BIG, 77, "/srv/ComfyUI/.venv/bin/python", 100)]
    arb = make_arbiter(fake, split_grace_s=0)
    await arb.tick()
    assert fake.frees == 0 and fake.unloads == [] and spread_events(arb) == []
    (sp,) = arb.state()["spreads"]
    assert sp["model"] == "think:31b" and sp["fits_on_card"] is None
    assert "model_gpu_spread" not in arb.degraded()        # spreading is the only way it fits


async def test_never_unloaded_while_a_lease_is_granted(fake):
    arb = make_arbiter(fake, split_grace_s=10)
    status, reply = await arb.request("chat", ask(["small:9b"], 6))
    assert status == 200 and fake.unloads == []           # inside the grace period
    fake.clock += 15
    await arb.tick()
    assert fake.unloads == []
    (ev,) = spread_events(arb)
    assert ev["outcome"] == "deferred" and ev["leases"] == 1
    await arb.tick()
    assert len(spread_events(arb)) == 1                    # said once, not every look
    await arb.release(reply["lease"]["id"], "chat")
    assert fake.unloads == ["think:31b"]
    assert [e["outcome"] for e in spread_events(arb)] == ["deferred", "unloaded"]


async def test_spread_again_after_an_unload_is_reported_not_unloaded_again(fake):
    arb = make_arbiter(fake, split_grace_s=0)
    await arb.tick()
    assert fake.unloads == ["think:31b"]
    # the model server loads it again on the next request, and spreads it again by itself
    fake.resident = {"think:31b": 18.6}
    fake.model_procs = [(BIG, 5151, SERVER, 13200), (SMALL, 5151, SERVER, 4500)]
    fake.clock += 120
    await arb.tick()
    await arb.tick()
    assert fake.unloads == ["think:31b"]
    outcomes = [e["outcome"] for e in spread_events(arb)]
    assert outcomes == ["unloaded", "spread_again"]
    assert spread_events(arb)[-1]["retry_in_s"] == 3480
    # after the retry window, a new spread episode is acted on again
    fake.model_procs, fake.resident = [], {}
    fake.clock += 4000
    await arb.tick()
    fake.resident = {"think:31b": 18.6}
    fake.model_procs = [(BIG, 5152, SERVER, 13200), (SMALL, 5152, SERVER, 4500)]
    await arb.tick()
    assert fake.unloads == ["think:31b", "think:31b"]


@pytest.mark.parametrize("mode", ["report", "off"])
async def test_report_mode_says_so_and_off_ignores_it(fake, mode):
    arb = make_arbiter(fake, split_grace_s=0, spread_guard=mode)
    await arb.tick()
    await arb.tick()
    assert fake.unloads == []
    assert [e["outcome"] for e in spread_events(arb)] == (["reported"] if mode == "report" else [])


async def test_a_small_context_on_the_second_card_is_not_a_spread(fake):
    fake.model_procs = [(BIG, 5150, SERVER, 17500), (SMALL, 5150, SERVER, 600)]   # 0.63 GB: compute buffers
    arb = make_arbiter(fake, split_grace_s=0)
    await arb.tick()
    assert fake.unloads == [] and arb.state()["spreads"] == []


async def test_a_model_partly_in_system_ram_is_the_split_guards_not_this(fake):
    fake.resident, fake.on_gpu = {"think:31b": 21.1}, {"think:31b": 7.5}
    fake.model_procs = [(BIG, 5150, SERVER, 1280), (SMALL, 5150, SERVER, 8252)]
    arb = make_arbiter(fake, split_grace_s=0)
    await arb.tick()
    assert fake.unloads == ["think:31b"] and spread_events(arb) == []
    assert any(a["action"] == "model_split_unloaded" for a in arb.actions)


async def test_two_models_are_told_apart_by_the_weights_each_process_loaded(fake):
    fake.resident = {"think:31b": 18.6, "embed": 0.4}
    fake.model_procs = [(BIG, 5150, SERVER, 13200), (SMALL, 5150, SERVER, 4500), (BIG, 6160, SERVER, 400)]
    fake.cmdlines = {5150: [SERVER, "--model", f"/m/blobs/sha256-{BLOB_A}", "--mmproj", f"/m/blobs/sha256-{BLOB_P}"],
                     6160: [SERVER, "--model", f"/m/blobs/sha256-{BLOB_B}"]}
    fake.show = {"think:31b": f"# Modelfile\nFROM /m/blobs/sha256-{BLOB_A}\nFROM /m/blobs/sha256-{BLOB_P}\n",
                 "embed": f"FROM /m/blobs/sha256-{BLOB_B}\n"}
    arb = make_arbiter(fake, split_grace_s=0)
    await arb.tick()
    assert fake.unloads == ["think:31b"]
    shows = [p for m, p in fake.requests if p == "/api/show"]
    await arb.tick()
    assert len([p for m, p in fake.requests if p == "/api/show"]) == len(shows)   # cached


async def test_two_models_and_no_way_to_tell_their_processes_apart_is_left_alone(fake):
    fake.resident = {"think:31b": 18.6, "embed": 0.4}
    fake.model_procs = [(BIG, 5150, SERVER, 13200), (SMALL, 5150, SERVER, 4500), (BIG, 6160, SERVER, 400)]
    arb = make_arbiter(fake, split_grace_s=0)
    await arb.tick()
    assert fake.unloads == [] and arb.snap.placement == {}


async def test_in_a_container_the_host_agent_names_the_weights(fake):
    fake.container_view = True                              # nvidia-smi: cards, no processes
    fake.resident = {"think:31b": 18.6, "embed": 0.4}
    fake.agent_procs = [(1, 5150, SERVER, 13200, "ollama.service", f"sha256-{BLOB_A}"),
                        (0, 5150, SERVER, 4500, "ollama.service", f"sha256-{BLOB_A}"),
                        (1, 6160, SERVER, 400, "ollama.service", f"sha256-{BLOB_B}")]
    fake.show = {"think:31b": f"FROM /m/blobs/sha256-{BLOB_A}\n", "embed": f"FROM /m/blobs/sha256-{BLOB_B}\n"}
    arb = make_arbiter(fake, split_grace_s=0, host_agent_url="http://host-agent.test:4780")
    snap = await arb.host.snapshot()
    assert snap.placement == {"think:31b": {1: 13.84, 0: 4.72}, "embed": {1: 0.42}}


async def test_a_local_cmdline_of_another_program_is_not_trusted(fake):
    """In a container the same pid can belong to someone else."""
    fake.resident = {"think:31b": 18.6, "embed": 0.4}
    fake.model_procs = [(BIG, 5150, SERVER, 13200), (SMALL, 5150, SERVER, 4500), (BIG, 6160, SERVER, 400)]
    fake.cmdlines = {5150: ["/usr/bin/python3", "--model", f"/m/blobs/sha256-{BLOB_A}"]}
    fake.show = {"think:31b": f"FROM /m/blobs/sha256-{BLOB_A}\n"}
    arb = make_arbiter(fake, split_grace_s=0)
    assert (await arb.host.snapshot()).placement == {}


async def test_an_unload_the_model_server_defers_is_recorded_as_pending_and_not_repeated(fake):
    fake.busy_models = {"think:31b"}         # streaming an answer: the unload waits for it
    arb = make_arbiter(fake, split_grace_s=0)
    await arb.tick()
    await arb.tick()
    assert fake.unloads == ["think:31b"]     # asked once
    (ev,) = spread_events(arb)
    assert ev["outcome"] == "unload_pending" and "request it is serving" in ev["reason"]
    fake.busy_models = set()                 # the request ends; the server drops it itself
    fake.resident, fake.model_procs = {}, []
    await arb.tick()
    assert "model_gpu_spread" not in arb.degraded()


# ── the parsers ──────────────────────────────────────────────────────────────────────

def test_model_arg_reads_the_weights_blob():
    assert model_arg([SERVER, "--model", f"/x/blobs/sha256-{BLOB_A}", "--port", "1"]) == BLOB_A
    assert model_arg([SERVER, f"--model=/x/blobs/sha256-{BLOB_B}"]) == BLOB_B
    assert model_arg([SERVER, "-m", f"sha256:{BLOB_A}"]) == BLOB_A
    assert model_arg([SERVER, "--model"]) is None and model_arg([SERVER, "--model", "/x/plain.gguf"]) is None


def test_parse_show_blobs_takes_from_lines_only():
    text = f"# FROM sha256-{BLOB_B} in a comment\nFROM /x/sha256-{BLOB_A}\nPARAMETER num_ctx 65536\nfrom /x/sha256-{BLOB_P}\n"
    assert parse_show_blobs({"modelfile": text}) == {BLOB_A, BLOB_P}
    assert parse_show_blobs({}) == set() and parse_show_blobs("x") == set()


def test_place_models_sums_a_process_per_card_and_ignores_other_programs():
    resident = [Resident("think:31b", 18.6, None, 18.6)]
    procs = [Proc(1, 5, SERVER, 10.0), Proc(1, 5, SERVER, 3.0), Proc(0, 5, SERVER, 4.5),
             Proc(1, 9, "/usr/bin/chrome", 0.5), Proc(None, 5, SERVER, 1.0)]
    assert place_models(resident, procs, {}) == {"think:31b": {1: 13.0, 0: 4.5}}
    assert place_models([], procs, {}) == {}
    assert Card(0, "u", "n", 1.0, 0.0).index == 0
