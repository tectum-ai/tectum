"""The read-only probes, against captured-shape output: nvidia-smi CSV, Ollama /api/ps
and /api/tags, a ComfyUI-style /queue and /system_stats."""

from datetime import datetime, timezone

import httpx
import pytest

from tectum_arbiter import schedule
from tectum_arbiter.probes import (Host, ProbeError, parse_apps, parse_gpus, parse_ps, parse_queue,
                                   parse_system_stats, parse_tags)

from tectum_arbiter.testing import COMFY, OLLAMA

GPUS = """0, GPU-aaa, NVIDIA GeForce RTX Small, 12288, 2495, 0
1, GPU-bbb, NVIDIA GeForce RTX Large, 32607, 540, 37
"""
APPS = """GPU-aaa, 2210, /usr/lib/xorg/Xorg, 310
GPU-bbb, 91822, /usr/local/bin/ollama, 9180
GPU-bbb, 77001, python, [N/A]
garbage line
"""


def test_nvidia_smi_cards_and_processes_are_parsed():
    cards = parse_gpus(GPUS)
    assert [(c.index, c.uuid, c.name) for c in cards] == [
        (0, "GPU-aaa", "NVIDIA GeForce RTX Small"), (1, "GPU-bbb", "NVIDIA GeForce RTX Large")]
    assert cards[0].total_gb == 12.88 and cards[0].used_gb == 2.62      # MiB -> GB
    assert cards[1].total_gb == 34.19 and cards[1].used_gb == 0.57
    assert (cards[0].util_pct, cards[1].util_pct) == (0.0, 37.0)
    odd = parse_gpus("2, GPU-ccc, Card, with comma, 8192, 100, [N/A]\n3, GPU-ddd, X, 8192, 1, 250\n")
    assert odd[0].name == "Card, with comma" and odd[0].util_pct is None     # unknown is not idle
    assert odd[1].util_pct is None                                         # nonsense is not idle
    procs = parse_apps(APPS, cards)
    assert [(p.card, p.pid, p.name) for p in procs] == [
        (0, 2210, "/usr/lib/xorg/Xorg"), (1, 91822, "/usr/local/bin/ollama"), (1, 77001, "python")]
    assert procs[1].used_gb == 9.63 and procs[2].used_gb == 0.0         # "[N/A]" reads as nothing
    assert parse_gpus("") == [] and parse_gpus("No devices were found\n") == []
    assert parse_apps("", cards) == []


def test_resident_models_installed_sizes_queue_and_image_memory_are_parsed():
    now = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
    ps = {"models": [
        {"name": "small:9b", "size": 7_000_000_000, "size_vram": 6_500_000_000,
         "expires_at": "2026-01-01T06:02:00.123456789-06:00"},           # nanoseconds, an offset
        {"name": "pinned", "size": 5_000_000_000, "expires_at": "2318-01-01T00:00:00Z"},   # "never"
        {"name": "odd", "size_vram": 0, "size": 0, "expires_at": "soon"}, {"size": 1}, "junk"]}
    resident = parse_ps(ps, now)
    assert [(r.name, r.vram_gb) for r in resident] == [("small:9b", 6.5), ("pinned", 5.0), ("odd", 0.0)]
    assert round(resident[0].expires_in_s) == 120 and resident[1].expires_in_s is None
    assert resident[2].expires_in_s is None and parse_ps({}) == [] and parse_ps(None) == []
    assert parse_tags({"models": [{"name": "a", "size": 4_000_000_000}, {"name": "b"}, 3]}) == {"a": 4.0}
    assert parse_queue({"queue_running": [[1, "id"]], "queue_pending": [[2], [3]]}) == (1, 2)
    assert parse_queue({"queue_running": [], "queue_pending": []}) == (0, 0)
    for bad in ({}, {"queue_running": 1, "queue_pending": []}, "x"):
        with pytest.raises(ProbeError):
            parse_queue(bad)
    stats = {"devices": [{"torch_vram_total": 6_000_000_000}, {"torch_vram_total": 1_500_000_000}, {}]}
    assert parse_system_stats(stats) == 7.5
    assert parse_system_stats({"devices": [{}]}) is None and parse_system_stats({}) is None


async def test_snapshot_reads_everything_and_changes_nothing(fake):
    fake.resident, fake.comfy_running, fake.comfy_pending, fake.comfy_held = {"small:9b": 6.0}, 1, 2, 5.0
    fake.extra = [("GPU-aaa", 2210, "Xorg", 300)]
    async with httpx.AsyncClient(transport=fake.transport) as http:
        snap = await Host(http, ollama_url=OLLAMA, comfy_url=COMFY, runner=fake.run).snapshot()
    assert len(snap.cards) == 2 and snap.degraded == []
    assert [r.name for r in snap.resident] == ["small:9b"] and snap.sizes["deep:70b"] == 42.0
    assert (snap.comfy.reachable, snap.comfy.running, snap.comfy.pending, snap.comfy.held_gb) == (True, 1, 2, 5.0)
    assert {p.name for p in snap.procs} == {"/usr/bin/ollama", "Xorg"}
    # read-only: GETs and nvidia-smi queries, nothing else
    assert {method for method, _ in fake.requests} == {"GET"}
    assert all(c[0] == "nvidia-smi" and c[1].startswith("--query") for c in fake.commands)


async def test_every_probe_is_optional_and_a_missing_one_is_reported_not_fatal(fake):
    fake.nvidia, fake.ollama_up, fake.comfy_up = False, False, False
    async with httpx.AsyncClient(transport=fake.transport) as http:
        snap = await Host(http, ollama_url=OLLAMA, comfy_url=COMFY, runner=fake.run).snapshot()
        assert snap.cards is None and snap.resident is None
        assert snap.degraded == ["nvidia_smi", "ollama"]
        assert snap.comfy.reachable is False             # stopped is a state, not a fault
        bare = await Host(http, ollama_url="", comfy_url="", nvidia_smi="", runner=fake.run).snapshot()
        assert bare.cards is None and bare.comfy is None and bare.degraded == ["ollama"]


def test_schedule_windows_give_the_next_time_in_their_own_zone():
    monday_morning = datetime(2026, 11, 16, 13, 0, tzinfo=timezone.utc)     # 08:00 in New York
    at = schedule.next_time("35 9 * * 1-5", "America/New_York", monday_morning)
    assert (at.hour, at.minute, at.isoweekday()) == (9, 35, 1) and at.utcoffset().total_seconds() == -5 * 3600
    after = schedule.next_time("35 9 * * 1-5", "America/New_York", at)        # strictly after: Tuesday
    assert after.isoweekday() == 2
    friday_evening = datetime(2026, 11, 20, 23, 0, tzinfo=timezone.utc)
    assert schedule.next_time("35 9,15 * * 1-5", "America/New_York", friday_evening).isoweekday() == 1
    assert schedule.next_time("*/15 * * * *", "UTC", monday_morning).minute == 15
    assert schedule.next_time("0 0 * * 7", "UTC", monday_morning).isoweekday() == 7   # 7 is Sunday too
    for bad in ("", "35 9 * *", "61 9 * * *", "x 9 * * *", "0 0 31 2 *"):
        with pytest.raises(schedule.BadSchedule):
            schedule.next_time(bad, "UTC", monday_morning)
    with pytest.raises(schedule.BadSchedule):
        schedule.next_time("0 9 * * *", "Mars/Olympus", monday_morning)

    shown = schedule.upcoming({
        "trade": ({"cron": "35 9 * * 1-5", "tz": "America/New_York", "label": "Trade research"},
                  {"cron": "45 15 * * 1-5", "tz": "America/New_York", "label": "Trade research"}),
        "typo": ({"cron": "soon", "label": "Broken"},)}, monday_morning)
    assert shown[0]["message"] == "Trade research due at 09:35 EST" and shown[0]["in_s"] == 95 * 60
    assert shown[0]["next_at"] == "2026-11-16T14:35:00+00:00" and shown[1]["in_s"] > shown[0]["in_s"]
    assert shown[-1]["client"] == "typo" and "error" in shown[-1] and "next_at" not in shown[-1]



def test_parse_agent_throttled_takes_red_throttled_problems_only():
    from tectum_arbiter.probes import parse_agent_throttled
    body = {"problems": [
        {"id": "throttled:ollama.service", "severity": "red"},
        {"id": "throttled:image-gen@1.service", "severity": "red"},
        {"id": "throttled:comfyui.service", "severity": "amber"},
        {"id": "throttled:", "severity": "red"},
        {"id": "memory", "severity": "red"}, "junk", {"severity": "red"}]}
    assert parse_agent_throttled(body) == ["image_gen_1_throttled", "ollama_throttled"]
    assert parse_agent_throttled(None) == [] and parse_agent_throttled({"problems": "x"}) == []
