"""Default contributors and the model picker: every model found is listed, none is
selected just for being found."""

import logging

import pytest

from tectum_reason import planner
from tectum_reason.config import Lineup, ReasonConfig
from tectum_reason.directory import ModelDirectory
from tectum_reason.llm import ModelInfo
from tectum_reason.testing import model

KW = dict(overhead=1.2, unknown_gb=8.0)


def lineup(**models):
    return Lineup.from_sections({"endpoints": [{"name": "local", "url": "http://m.test"}], **models}, {})


# What a real host looks like: small and large models, several of one family, an
# embedding model, and Ollama listing the same name twice.
HOST = [
    model("qwen3.5:9b", 6.6, "qwen35"), model("gemma4:12b", 8.0, "gemma4"),
    model("gemma4:31b", 19.9, "gemma4"), model("gemma4:26b", 18.6, "gemma4"),
    model("flash-onyx:12b", 7.6, "gemma4"), model("olmo-3.1:latest", 19.5, "olmo3"),
    model("olmo-3.1:latest", 19.5, "olmo3"), model("nemotron3:33b", 26.3, "nemotron"),
    model("deepseek-r1:70b", 42.5, "qwen2"), model("qwen3.8:27b", 17.7, "qwen38"),
    ModelInfo(name="nomic-embed-text:latest", endpoint="local", kind="ollama", url="http://m.test",
              size_gb=0.3, family="nomic-bert"),
]


def defaults(line, available=HOST, count=3):
    return planner.defaults(available, line, count=count, **KW)


# ── unconfigured: the smallest models that fit one card, different families first ──

def test_unconfigured_defaults_are_the_three_smallest_of_different_families_on_one_card():
    d = defaults(lineup(gpu_card_gb=32, max_model_gb=64))
    # Smallest overall is qwen3.5 (6.6), then flash-onyx (7.6, family gemma4); gemma4:12b
    # (8.0) is gemma4 again, so the third is the smallest of a new family: qwen3.8 (17.7).
    assert d.contributors == ["qwen3.5:9b", "flash-onyx:12b", "qwen3.8:27b"]
    assert d.contributors_source == "auto"
    assert any("qwen3.5:9b" in r and "smallest" in r for r in d.reasons)
    assert any("deepseek-r1:70b" in r and "one 32 GB card" in r for r in d.reasons)


def test_unconfigured_fills_from_the_same_family_when_too_few_families_fit():
    host = [model("a:1b", 1, "a"), model("a:2b", 2, "a"), model("b:3b", 3, "b"), model("a:30b", 30, "a")]
    d = defaults(lineup(gpu_card_gb=12), host)
    assert d.contributors == ["a:1b", "b:3b", "a:2b"]


def test_unconfigured_never_picks_embedding_remote_or_over_cap_models():
    host = [model("e", 0.1, "nomic-bert"), model("r", None, local=False, kind="openai"),
            model("tiny", 2, "t"), model("huge", 20, "h")]
    host[0] = ModelInfo(name="e", endpoint="local", kind="ollama", url="u", size_gb=0.1, family="bert")
    d = defaults(lineup(gpu_card_gb=48, max_model_gb=16), host)
    assert d.contributors == ["tiny"]                  # huge is over the 16 GB cap
    assert any("huge" in r and "max_model_gb" in r for r in d.reasons)


def test_card_size_defaults_to_the_gpu_total():
    assert lineup(gpu_total_gb=40).gpu_card_gb == 40
    assert lineup(gpu_total_gb=40, gpu_card_gb=32).gpu_card_gb == 32
    assert lineup(gpu_card_gb="junk").gpu_card_gb == 24       # falls back to the budget


def test_unconfigured_synthesis_is_the_largest_chosen_contributor_and_configured_wins():
    d = defaults(lineup(gpu_card_gb=32))    # default 16 GB cap: only the three small ones
    assert d.contributors == ["qwen3.5:9b", "flash-onyx:12b", "gemma4:12b"]
    assert d.synthesis == "gemma4:12b" and d.synthesis_source == "auto"
    d = defaults(lineup(gpu_card_gb=32, synthesis="gemma4:31b"))
    assert d.synthesis == "gemma4:31b" and d.synthesis_source == "configured"


def test_nothing_fits_means_no_defaults_and_says_why():
    d = defaults(lineup(gpu_card_gb=4), [model("big", 20, "b")])
    assert d.contributors == [] and d.synthesis == ""
    assert any("big" in r for r in d.reasons)


# ── configured: only those, missing ones reported, never crash ──

def test_configured_contributors_are_the_only_defaults_and_missing_names_are_reported():
    d = defaults(lineup(contributors=["gemma4:12b", "nope:7b", "qwen3.5:9b"], synthesis="gone:1b",
                        gpu_card_gb=32))
    assert d.contributors == ["gemma4:12b", "qwen3.5:9b"] and d.contributors_source == "configured"
    assert d.missing == ["nope:7b", "gone:1b"]
    assert d.synthesis == "gone:1b" and d.synthesis_source == "configured"


def test_configured_prefer_one_card_and_respect_the_count():
    line = lineup(contributors=["deepseek-r1:70b", "gemma4:31b", "qwen3.5:9b", "gemma4:12b"],
                  synthesis="gemma4:12b", gpu_card_gb=32, max_model_gb=64)
    assert defaults(line).contributors == ["gemma4:31b", "qwen3.5:9b", "gemma4:12b"]
    assert defaults(line, count=1).contributors == ["gemma4:31b"]


# ── the picker ──

def test_picker_lists_every_model_once_with_only_the_defaults_selected():
    line = lineup(contributors=["qwen3.5:9b", "gemma4:12b", "nope:7b"], synthesis="gemma4:12b",
                  gpu_card_gb=32, max_model_gb=64, max_contributors=5)
    p = planner.picker(HOST, line, count=3, **KW)
    names = [m["model"] for m in p["models"]]
    assert len(names) == len(set(names))                           # olmo listed once
    assert "nomic-embed-text:latest" not in names                   # cannot answer questions
    assert {m["model"] for m in p["models"] if m["selected"]} == {"qwen3.5:9b", "gemma4:12b"}
    assert names[:2] == ["qwen3.5:9b", "gemma4:12b"]                # selected first, in order
    assert p["selected"] == ["qwen3.5:9b", "gemma4:12b"] and p["synthesis"] == "gemma4:12b"
    missing = [m for m in p["models"] if m["missing"]]
    assert [m["model"] for m in missing] == ["nope:7b"] and missing[0]["selected"] is False
    deepseek = next(m for m in p["models"] if m["model"] == "deepseek-r1:70b")
    assert deepseek["fits_one_gpu"] is False and deepseek["selected"] is False
    assert p["counts"] == [1, 3, 5] and p["count"] == 3
    assert any("2 of 3" in n for n in p["notes"])


def test_picker_counts_follow_max_contributors():
    p = planner.picker(HOST, lineup(max_contributors=3), count=5, **KW)
    assert p["counts"] == [1, 3] and p["count"] == 3


def test_contributor_count_must_be_1_3_or_5():
    assert ReasonConfig().contributor_count == 3
    assert ReasonConfig(contributor_count=5).contributor_count == 5
    with pytest.raises(ValueError):
        ReasonConfig(contributor_count=2)


def test_max_contributors_default_allows_five():
    assert lineup().max_contributors == 5


# ── sequential by default ──

def test_contributors_run_one_at_a_time_by_default_even_when_they_fit_together():
    assert ReasonConfig().contributors_one_at_a_time is True
    p = planner.plan([model("a", 5), model("b", 6)], budget_gb=24, sequential=True, **KW)
    assert p.mode == "sequential" and [[m.name for m in b] for b in p.batches] == [["a"], ["b"]]


# ── the directory: where the endpoint's list is read ──

class FakeClient:
    keep_alive = None
    key_envs = {}

    def __init__(self, found):
        self.found = found

    async def list_models(self, endpoint, timeout_s):
        return list(self.found)

    async def version(self, endpoint, timeout_s):
        return "0.0-fake"


async def test_directory_logs_the_auto_choice_once_and_new_models_are_never_selected(caplog):
    cfg = ReasonConfig(models={"endpoints": [{"name": "local", "url": "http://m.test"}],
                               "gpu_card_gb": 32, "contributors": ["qwen3.5:9b"],
                               "synthesis": "qwen3.5:9b"})
    client = FakeClient(HOST)
    directory = ModelDirectory(None, lambda: cfg, client)
    caplog.set_level(logging.INFO, logger="tectum.reason.directory")
    first = await directory.defaults(force=True)
    assert first.contributors == ["qwen3.5:9b"]
    client.found = HOST + [model("brand-new:3b", 2.0, "new")]          # pulled since
    again = await directory.defaults(force=True)
    assert again.contributors == ["qwen3.5:9b"]                        # listed, not selected
    picker = await directory.picker(force=True)
    new = next(m for m in picker["models"] if m["model"] == "brand-new:3b")
    assert new["selected"] is False
    assert len([r for r in caplog.records if "default contributors" in r.getMessage()]) == 1


async def test_directory_with_nothing_configured_picks_and_logs_why(caplog):
    cfg = ReasonConfig(models={"endpoints": [{"name": "local", "url": "http://m.test"}],
                               "gpu_card_gb": 32})
    directory = ModelDirectory(None, lambda: cfg, FakeClient(HOST))
    caplog.set_level(logging.INFO, logger="tectum.reason.directory")
    d = await directory.defaults(force=True)
    assert d.contributors_source == "auto" and len(d.contributors) == 3
    record = next(r for r in caplog.records if "default contributors" in r.getMessage())
    assert record.contributors == d.contributors and record.source == "auto"
    assert any("smallest" in why for why in record.why)
    assert directory.lineup_problems == []          # an empty list is no longer a problem


# ── the synthesis model in the picker ───────────────────────────────────────────

def test_picker_accepts_a_configured_synthesis_over_the_cap_that_fits_one_card():
    # gemma4:31b is 19.9 GB: over max_model_gb 16, but about 23.9 GB fits one 32 GB card
    p = planner.picker(HOST, lineup(contributors=["qwen3.5:9b", "gemma4:12b"], synthesis="gemma4:31b",
                                    gpu_card_gb=32, max_model_gb=16), count=3, **KW)
    assert p["synthesis"] == "gemma4:31b" and p["synthesis_ok"] is True
    assert p["synthesis_warning"] is None and p["warnings"] == []
    # auto-picked contributors are still capped: nothing over 16 GB is selected
    auto = planner.picker(HOST, lineup(gpu_card_gb=32, max_model_gb=16), count=3, **KW)
    sizes = {r["model"]: r["size_gb"] for r in auto["models"]}
    assert auto["selected"] and all(sizes[m] <= 16 for m in auto["selected"])


def test_picker_warns_when_the_synthesis_will_fall_back_to_the_template():
    p = planner.picker(HOST, lineup(contributors=["qwen3.5:9b"], synthesis="deepseek-r1:70b",
                                    gpu_card_gb=32, max_model_gb=16), count=3, **KW)
    assert p["synthesis_ok"] is False
    assert p["warnings"] == [p["synthesis_warning"]]
    assert p["synthesis_warning"].startswith("WARNING: synthesis model refused: deepseek-r1:70b is 42.5 GB")
    assert "by template" in p["synthesis_warning"]
    gone = planner.picker(HOST, lineup(contributors=["qwen3.5:9b"], synthesis="gone:1b"), count=3, **KW)
    assert gone["synthesis_ok"] is False and "gone:1b is not on any endpoint" in gone["warnings"][0]
