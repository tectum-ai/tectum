"""The Hosts page: host agents (deploy/host/) and the arbiter's view of the same host."""

import json

import pytest

from tectum_pulse import hosts
from tectum_pulse.testing import AGENT_STATUS

AGENT = {"TECTUM_PULSE__HOSTS": json.dumps([{"name": "model-host", "url": "http://agent.test:4780",
                                             "arbiter": True}])}


@pytest.fixture
async def admin_hosts(make_browser):
    browser = await make_browser(**AGENT)
    assert (await browser.login()).status_code == 303
    return browser


async def test_without_hosts_the_page_says_how_to_add_one(admin):
    page = await admin.get("/hosts")
    assert page.status_code == 200 and "No host agent is configured" in page.text
    assert "pulse.hosts" in page.text
    assert '<a href="/hosts" aria-current="page">Hosts</a>' in page.text


async def test_red_cards_link_to_the_diagnostics_and_the_page_shows_vram_per_process(admin_hosts):
    page = await admin_hosts.get("/hosts")
    text = page.text
    assert page.status_code == 200
    # red before amber; an unknown severity is dropped, not drawn
    red = text.index('class="problem red" href="/hosts/model-host/unit/ollama.service"')
    amber = text.index('class="problem amber" href="/hosts/model-host/unit/NetworkManager.service"')
    assert red < amber and "ignored: unknown severity" not in text
    assert "Model big:31b runs partly on the CPU" in text and "12.6 of 21.0 GB in system RAM" in text
    assert '<div class="problem red">' in text and "Swap in heavy use" in text      # no unit: not a link
    # VRAM per GPU, per process, with the unit it belongs to
    assert "33.0 of 34.2 GB VRAM in use" in text
    assert "<code>llama-server</code>" in text and "<code>python</code>" in text
    assert '<a href="/hosts/model-host/unit/comfyui.service">comfyui.service</a>' in text
    assert "24.3 GB" in text
    assert "Fake &lt;b&gt;Large&lt;/b&gt;" in text                                   # escaped
    # the split model's row and badge
    assert '<tr class="split">' in text and "split: partly on the CPU" in text
    # network, watchdog, units
    assert "<code>wl0</code> <span class=\"tag\">wireless</span>" in text
    assert "Repairs: dry-run, reboot: off" in text
    assert '<span class="badge failed">failed (failed)</span>' in text                # earlyoom
    assert 'http-equiv="refresh" content="15"' in text
    assert text.count("GB swap") == 1 and 'class="tile"' not in text                 # one set of tiles
    # a host agent is not a module: no token was sent to it
    assert all("authorization" not in r.headers for r in admin_hosts.world.requests if r.url.host == "agent.test")


async def test_the_arbiter_adds_a_failed_image_service_start_and_its_actions(make_browser, world):
    world.add_arbiter({**world.arbiter_state,
                       "comfyui": {"state": "failed", "failure": {
                           "at": "2026-11-15T12:00:00+00:00", "reason": "started, but did not answer GET /system_stats within 120s",
                           "attempts": 2, "retry_at": "2026-11-15T12:00:10+00:00",
                           "journal": ["comfyui[77]: Traceback", "comfyui[77]: <b>CUDA error</b>"]}},
                       "actions": [{"action": "comfyui_start_failed", "at": "2026-11-15T12:00:00+00:00",
                                    "reason": "x", "failures": 2},
                                   {"action": "lease granted", "at": "2026-11-15T11:00:00+00:00"}]})
    admin_hosts = await make_browser(**AGENT)
    assert (await admin_hosts.login()).status_code == 303
    text = (await admin_hosts.get("/hosts")).text
    assert "ComfyUI did not come back after a pause" in text and "(attempt 2)" in text
    assert 'href="/hosts/model-host/unit/comfyui.service"' in text
    assert "<code>comfyui_start_failed</code>" in text and "lease granted" not in text
    # the diagnostics page shows the arbiter's record and its journal at the time
    page = await admin_hosts.get("/hosts/model-host/unit/comfyui.service")
    assert page.status_code == 200
    assert "Failed start" in page.text and "did not answer GET /system_stats within 120s" in page.text
    assert "Journal at the time of the failure" in page.text
    assert "&lt;b&gt;CUDA error&lt;/b&gt;" in page.text and "<b>CUDA error</b>" not in page.text


async def test_unit_diagnostics_show_state_last_restart_errors_and_the_journal(admin_hosts):
    page = await admin_hosts.get("/hosts/model-host/unit/ollama.service")
    text = page.text
    assert page.status_code == 200
    assert "Sun 2026-11-15 11:08:30 UTC" in text and "Restarts by systemd" in text
    assert "9.10 GB" in text and "of at most 16.0 GB" in text
    assert "&lt;script&gt;error&lt;/script&gt;" in text and "<script>error" not in text
    assert "Journal (last 100 lines)" in text and "line 99" in text
    asked = admin_hosts.world.asked("agent.test", "/unit")[-1]
    assert asked.url.params["name"] == "ollama.service" and asked.url.params["n"] == "100"


async def test_unknown_hosts_and_bad_unit_names_are_404_without_asking_anyone(admin_hosts):
    before = len(admin_hosts.world.requests)
    assert (await admin_hosts.get("/hosts/elsewhere/unit/ollama.service")).status_code == 404
    assert (await admin_hosts.get("/hosts/model-host/unit/a%20b")).status_code == 404
    assert not [r for r in admin_hosts.world.requests[before:] if r.url.host == "agent.test"]


async def test_an_agent_that_is_down_or_talks_nonsense_does_not_break_the_page(admin_hosts):
    admin_hosts.world.down.add("agent")
    page = await admin_hosts.get("/hosts")
    assert page.status_code == 200 and "The host agent is unavailable" in page.text
    admin_hosts.world.down.clear()
    admin_hosts.world.agent_status = {"memory": "lots", "gpus": {"cards": [{"processes": "x"}, 7]},
                                      "problems": [None, {"severity": "red"}], "nics": [{"name": 5}],
                                      "units": "none", "ollama": {"models": [{"name": "m", "split": "yes"}]}}
    page = await admin_hosts.get("/hosts")
    assert page.status_code == 200 and "Nothing needs attention" in page.text
    admin_hosts.world.garbage = [1, 2, 3]
    page = await admin_hosts.get("/hosts/model-host/unit/ollama.service")
    assert page.status_code == 200 and "The host agent is unavailable" in page.text


async def test_logged_out_visitors_are_sent_to_login(make_browser):
    browser = await make_browser(TECTUM_LAN="keyed", **AGENT)
    for path in ("/hosts", "/hosts/model-host/unit/ollama.service"):
        assert (await browser.get(path)).status_code == 303


def test_view_merges_arbiter_splits_without_duplicating_the_agents_card():
    arbiter = {"splits": [{"model": "big:31b", "cpu_gb": 12.6, "size_gb": 21.0},
                          {"model": "other:7b", "cpu_gb": 1.0, "size_gb": 4.0}]}
    view = hosts.view("h", AGENT_STATUS, arbiter)
    ids = [p["id"] for p in view["problems"]]
    assert ids.count("split:big:31b") == 1 and "split:other:7b" in ids
    assert view["red"] is True
    assert [p["severity"] for p in view["problems"]] == sorted(
        (p["severity"] for p in view["problems"]), key=hosts.SEVERITIES.index)


def test_the_arbiters_comfyui_releases_are_listed_as_their_own_events():
    state = {"actions": [
        {"action": "model_split_unloaded", "at": "2026-11-20T10:00:02+00:00", "model": "big:31b",
         "comfyui_freed": True},
        {"action": "comfyui_freed_for_split", "at": "2026-11-20T10:00:01+00:00", "model": "big:31b",
         "held_before_gb": 26.6, "held_after_gb": 0.4, "dropped": True},
        {"action": "comfyui_idle_released", "at": "2026-11-20T09:00:00+00:00", "idle_min": 10,
         "held_before_gb": 26.6, "held_after_gb": 0.4},
        {"action": "lease granted", "at": "2026-11-20T08:00:00+00:00"}]}
    shown = hosts.view("model-host", {}, state)["actions"]
    assert [a["action"] for a in shown] == ["model_split_unloaded", "comfyui_freed_for_split",
                                           "comfyui_idle_released"]
    assert "held_before_gb: 26.6" in shown[1]["text"] and "idle_min: 10" in shown[2]["text"]


async def test_the_page_lists_each_model_server_of_the_pool_with_its_health(admin):
    world = admin.world
    world.model_servers = {"main": ["gemma4:31b", "nomic-embed-text"], "spare": ["llama3.1:8b"]}
    world.config["models"] = {"endpoints": [
        {"name": "main", "kind": "ollama", "url": "http://main.test:11434", "arbiter": True},
        {"name": "spare", "kind": "ollama", "url": "http://spare.test:11434", "priority": 10,
         "gpu_card_gb": 8},
        {"name": "gone", "kind": "ollama", "url": "http://gone.test:11434", "priority": -1}]}
    world.down.add("gone")
    text = (await admin.get("/hosts")).text
    pool = text[text.index('id="pool-h"'):text.index("</section>", text.index('id="pool-h"'))]
    # best first: spare (priority 10), main, gone
    assert pool.index("<code>spare</code>") < pool.index("<code>main</code>") < pool.index("<code>gone</code>")
    assert '<code>main</code> <span class="tag">arbiter</span>' in pool
    assert pool.count('class="badge up">answering') == 2 and 'class="badge down">not answering' in pool
    assert "ConnectError" in pool and "0.40.0" in pool and "8 GB" in pool
    asked = [r for r in world.requests if r.url.host in ("main.test", "spare.test")]
    assert asked and all("authorization" not in r.headers for r in asked)
    assert "No host agent is configured" in text            # the rest of the page is unchanged


async def test_without_model_servers_the_page_says_so(admin):
    text = (await admin.get("/hosts")).text
    assert "No model server is configured" in text


def test_endpoints_view_reads_tolerantly():
    rows = hosts.endpoints_view({"endpoints": [{"name": "a", "healthy": True, "models": 3, "priority": "x"},
                                               {"healthy": False}, "junk", {"name": "b", "healthy": None}]})
    assert [(r["name"], r["state"], r["priority"]) for r in rows] == [("a", "up", 0), ("b", "unknown", 0)]
    assert hosts.endpoints_view({"endpoints": "nope"}) == [] and hosts.endpoints_view([]) == []
