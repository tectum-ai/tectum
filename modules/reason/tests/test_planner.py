from tectum_reason import planner
from tectum_reason.config import Lineup
from tectum_reason.testing import model

KW = dict(overhead=1.2, unknown_gb=8.0)


def names(batches):
    return [[m.name for m in b] for b in batches]


def test_everything_fits_runs_in_one_parallel_batch():
    p = planner.plan([model("a", 5), model("b", 6), model("c", 4)], budget_gb=24, **KW)
    assert names(p.batches) == [["b", "a", "c"]] and p.skipped == []
    plan = p.to_dict()
    assert plan["batches"][0]["vram_gb"] == 18.0  # (5 + 6 + 4) * 1.2
    assert plan["mode"] == "parallel" and plan["exclusive"] is False
    assert plan["batches"][0]["unload_after"] is False
    assert plan["sequence"] == ["load b + a + c when asked, answer together"]


def test_a_plan_that_does_not_fit_one_batch_runs_one_model_at_a_time_and_says_so():
    # 12 + 10.8 + 9.6 + 2.4 = 34.8 GB does not fit 24: no second batch is packed, each
    # model is loaded alone, answers, and is unloaded before the next (rule D).
    p = planner.plan([model("a", 10), model("b", 9), model("c", 8), model("d", 2)],
                     budget_gb=24, **KW)
    assert names(p.batches) == [["a"], ["b"], ["c"], ["d"]] and p.mode == "sequential"
    plan = p.to_dict()
    assert plan["mode"] == "sequential" and all(b["unload_after"] for b in plan["batches"])
    assert all(b["vram_gb"] <= 24 for b in plan["batches"])
    assert plan["sequence"] == ["load a when asked, answer, unload", "load b when asked, answer, unload",
                                "load c when asked, answer, unload", "load d when asked, answer, unload"]
    assert plan["exclusive"] is False       # every one of them fits Tectum's share on its own
    assert planner.plan([], budget_gb=24, **KW).batches == []


def test_a_model_over_budget_is_skipped_unless_it_is_an_allowed_large_model():
    lineup = [model("huge", 40), model("small", 5)]
    p = planner.plan(lineup, budget_gb=24, **KW)
    assert names(p.batches) == [["small"]] and p.mode == "parallel" and not p.exclusive
    assert p.skipped[0][0] == "huge" and "over the 24 GB budget" in p.skipped[0][1]
    # allowed on purpose (rule B): it runs, alone, and the run needs the whole host
    allowed = planner.plan(lineup, budget_gb=24, large_ok=lambda name: name == "huge", **KW)
    assert names(allowed.batches) == [["huge"], ["small"]] and allowed.skipped == []
    assert allowed.mode == "sequential" and allowed.exclusive is True
    assert allowed.to_dict()["exclusive"] is True
    assert planner.plan(lineup, budget_gb=24, allow_over_budget=True, **KW).exclusive is True


def test_unknown_size_is_assumed_and_remote_models_cost_no_vram():
    remote = model("gpt-x", None, local=False, kind="openai")
    unknown = model("mystery", None)
    p = planner.plan([model("a", 15), unknown, remote], budget_gb=24, **KW)
    assert p.needs == {"a": 18.0, "mystery": 9.6, "gpt-x": 0.0}
    assert names(p.batches) == [["a"], ["mystery"], ["gpt-x"]] and p.mode == "sequential"
    assert names(planner.plan([model("a", 10), unknown, remote], budget_gb=24, **KW).batches) == [
        ["a", "mystery", "gpt-x"]]          # 12 + 9.6 + 0 fits: together


AVAILABLE = [model("qwen:9b", 6.6, "qwen"), model("qwen:27b", 17, "qwen"),
             model("gemma:12b", 8, "gemma"), model("deep:70b", 42, "llama"),
             model("olmo:latest", 4, "olmo"), model("nomic-embed-text:latest", 0.3, "nomic-bert")]


def choose(**kw):
    args = dict(contributors=["qwen:9b", "gemma:12b"], synthesis="gemma:12b", max_model_gb=16)
    args.update(kw)
    return planner.choose(AVAILABLE, **args)


def test_choose_adds_nothing_to_what_it_is_given():
    # choose only resolves names; the defaults (planner.defaults) are decided before it.
    none = choose(contributors=[], synthesis="")
    assert none.contributors == [] and none.synthesis is None
    assert "models.contributors is empty" in none.error and "one GPU card" in none.error
    no_synth = choose(synthesis="")
    assert no_synth.contributors == [] and "models.synthesis is empty" in no_synth.error
    # a named synthesis model that is not installed is not replaced by another one
    missing = choose(synthesis="gone:1b")
    assert missing.error is None and missing.synthesis is None
    assert [m.name for m in missing.contributors] == ["qwen:9b", "gemma:12b"]
    assert missing.notes == [missing.synthesis_warning]
    assert missing.synthesis_warning.startswith("WARNING: synthesis model refused: gone:1b is not "
                                                "on any endpoint")
    assert "by template" in missing.synthesis_warning
    assert planner.choose([], contributors=["a"], synthesis="a", max_model_gb=16).contributors == []


def test_configured_names_are_used_and_missing_ones_reported():
    c = choose(contributors=["qwen:9b", "local/gemma:12b", "olmo", "nope:1b", "qwen:9b"], synthesis="olmo")
    assert [m.name for m in c.contributors] == ["qwen:9b", "gemma:12b", "olmo:latest"]
    assert c.synthesis.name == "olmo:latest" and c.error is None and c.refused == []
    assert c.notes == ["configured contributor nope:1b is not on any endpoint"]


def test_a_named_model_over_the_size_cap_is_refused_unless_its_entry_allows_it():
    # Rule 2: 17 GB and 42 GB are over the default cap of 16.
    c = choose(contributors=["qwen:9b", "qwen:27b", "deep:70b"], synthesis="qwen:27b")
    assert [m.name for m in c.contributors] == ["qwen:9b"] and c.synthesis is None
    assert [m for m, _ in c.refused] == ["qwen:27b", "deep:70b", "qwen:27b"]
    assert "qwen:27b is 17 GB, over models.max_model_gb (16)" in c.refused[0][1]
    assert "allow_large: true" in c.refused[0][1]
    allowed = choose(contributors=["qwen:9b", "qwen:27b", "deep:70b"], synthesis="qwen:27b",
                     allow_large=lambda name: name == "qwen:27b")
    assert [m.name for m in allowed.contributors] == ["qwen:9b", "qwen:27b"]
    assert allowed.synthesis.name == "qwen:27b" and [m for m, _ in allowed.refused] == ["deep:70b"]
    assert [m.name for m in choose(contributors=["deep:70b"], max_model_gb=64).contributors] == ["deep:70b"]
    # a model served elsewhere has no size of ours to cap; an unknown size is not refused
    remote = model("gpt-x", None, local=False, kind="openai")
    mixed = planner.choose([remote, model("mystery", None)], contributors=["gpt-x", "mystery"],
                           synthesis="gpt-x", max_model_gb=1)
    assert [m.name for m in mixed.contributors] == ["gpt-x", "mystery"] and mixed.refused == []


def test_suggest_proposes_a_lineup_within_cap_and_budget_and_is_only_advice():
    s = planner.suggest(AVAILABLE, max_contributors=3, budget_gb=24, max_model_gb=16, **KW)
    # one per family, largest within the cap; never an embedding model; qwen:27b (17 GB) is over the cap
    assert s["contributors"] == ["gemma:12b", "qwen:9b", "olmo:latest"]
    assert s["synthesis"] == "gemma:12b" and s["embed"] == "nomic-embed-text:latest"
    assert "suggestion only" in s["note"].lower()
    roomy = planner.suggest(AVAILABLE, max_contributors=4, budget_gb=24, max_model_gb=20, **KW)
    assert roomy["contributors"] == ["qwen:27b", "gemma:12b", "olmo:latest", "qwen:9b"]
    assert planner.suggest([], max_contributors=3, budget_gb=24, max_model_gb=16, **KW)["contributors"] == []


def test_lineup_entries_limits_and_problems():
    lineup = Lineup.from_sections({
        "vram_budget_gb": 20, "gpu_total_gb": 48, "max_model_gb": 12, "keep_alive": "90s",
        "contributors": ["a", {"model": "big:70b", "allow_large": True}, {"model": "c"}, "a", 7, {}],
        "synthesis": {"model": "s:30b", "allow_large": True},
        "endpoints": [{"name": "local", "url": "http://gpu:11434"},
                      {"name": "second", "url": "http://gpu2:11434", "gpu_total_gb": 12}],
        "embed": {"endpoint": "local", "model": "e", "allow_large": True}}, {})
    assert lineup.contributors == ("a", "big:70b", "c") and lineup.synthesis == "s:30b"
    assert lineup.allow_large == {"big:70b", "s:30b", "e"}
    assert lineup.may_be_large("big:70b") and lineup.may_be_large("e:latest") and not lineup.may_be_large("a")
    assert (lineup.vram_budget_gb, lineup.gpu_total_gb, lineup.max_model_gb, lineup.keep_alive) == (20, 48, 12, "90s")
    assert lineup.max_contributors == 5 and lineup.exclusive_allowed is True   # defaults
    assert Lineup.from_sections({"max_contributors": 5}, {}).max_contributors == 5
    assert Lineup.from_sections({"max_contributors": 99}, {}).max_contributors == 8
    # reason's own client profile: its cap, not the default one, and its own say on the whole host
    own = Lineup.from_sections({"max_model_gb": 16, "clients": {
        "reason": {"max_model_gb": 40, "exclusive_allowed": False},
        "trade": {"max_model_gb": 64, "allow_large": True}}}, {})
    assert own.max_model_gb == 40 and own.exclusive_allowed is False and not own.may_be_large("x")
    blanket = Lineup.from_sections({"clients": {"reason": {"allow_large": True}}}, {})
    assert blanket.may_be_large("anything:70b") and blanket.max_model_gb == 16
    assert lineup.gpu_total_for("local") == 48 and lineup.gpu_total_for("second") == 12
    assert lineup.problems() == []
    # defaults: cap 16, keep_alive 2m, and a host assumed no larger than Tectum's own share
    bare = Lineup.from_sections({"vram_budget_gb": 20}, {})
    assert (bare.max_model_gb, bare.keep_alive, bare.gpu_total_gb) == (16, "2m", 20)
    # no contributors or synthesis named is not a problem (defaults are chosen); no endpoint is
    assert bare.problems() == ["models.endpoints is empty: no model endpoint configured"]
    assert Lineup.from_sections({"endpoints": [{"url": "http://m"}]}, {}).problems() == []
    # keep_alive may not be turned into "forever"
    assert Lineup.from_sections({"keep_alive": -1}, {}).keep_alive == "2m"
    assert Lineup.from_sections({"keep_alive": "forever"}, {}).keep_alive == "2m"
    assert Lineup.from_sections({"keep_alive": 45}, {}).keep_alive == 45


def test_lineup_from_shared_section_and_overrides():
    shared = {"vram_budget_gb": 48, "contributors": ["a"], "synthesis": "s",
              "endpoints": [{"name": "local", "kind": "ollama", "url": "http://gpu:11434/"},
                            {"name": "bad", "kind": "weird", "url": "http://x"}],
              "embed": {"endpoint": {"name": "local", "kind": "ollama", "url": "http://gpu:11434"},
                        "model": "nomic-embed-text"}}
    lineup = Lineup.from_sections(shared, {})
    assert lineup.vram_budget_gb == 48 and lineup.contributors == ("a",) and lineup.synthesis == "s"
    assert [e["name"] for e in lineup.endpoints] == ["local"] and lineup.endpoints[0]["url"] == "http://gpu:11434"
    assert lineup.embed_endpoint["url"] == "http://gpu:11434" and lineup.embed_model == "nomic-embed-text"
    over = Lineup.from_sections(shared, {"vram_budget_gb": 12, "contributors": [],
                                         "embed": {"endpoint": "local", "model": "other"}})
    assert over.vram_budget_gb == 12 and over.contributors == () and over.embed_model == "other"
    assert over.embed_endpoint["name"] == "local"  # a name is resolved against the endpoints
    empty = Lineup.from_sections(None, {})
    assert empty.endpoints == () and empty.embed_endpoint is None and empty.vram_budget_gb == 24


# ── the synthesis model and the size cap ────────────────────────────────────────

BIG = [model("small-a:8b", 5, "a"), model("small-b:9b", 6, "b"), model("writer:31b", 19.87, "w"),
       model("huge:70b", 42, "h")]


def test_a_configured_synthesis_over_the_cap_is_used_when_it_fits_one_card():
    # 19.87 GB is over max_model_gb 16, but needs about 23.8 GB: it fits one 32 GB card.
    c = planner.choose(BIG, contributors=["small-a:8b", "small-b:9b"], synthesis="writer:31b",
                       max_model_gb=16, card_gb=32, **KW)
    assert c.synthesis.name == "writer:31b" and c.synthesis_warning is None and c.refused == []
    # the same model as a contributor is still held to the cap
    c = planner.choose(BIG, contributors=["small-a:8b", "writer:31b"], synthesis="small-a:8b",
                       max_model_gb=16, card_gb=32, **KW)
    assert [m.name for m in c.contributors] == ["small-a:8b"]
    assert c.refused[0][0] == "writer:31b" and "over models.max_model_gb (16)" in c.refused[0][1]


def test_a_synthesis_that_does_not_fit_one_card_falls_back_loudly():
    c = planner.choose(BIG, contributors=["small-a:8b"], synthesis="huge:70b",
                       max_model_gb=16, card_gb=32, **KW)
    assert c.synthesis is None and c.error is None and c.contributors
    w = c.synthesis_warning
    assert w.startswith("WARNING: synthesis model refused: huge:70b is 42 GB")
    assert "more than one 32 GB card" in w and "by template" in w and w in c.notes
    # without a card size the cap applies as before
    c = planner.choose(BIG, contributors=["small-a:8b"], synthesis="writer:31b", max_model_gb=16, **KW)
    assert c.synthesis is None and "no card size is known" in c.synthesis_warning
    # allow_large on the synthesis entry still lets anything through
    c = planner.choose(BIG, contributors=["small-a:8b"], synthesis="huge:70b", max_model_gb=16,
                       card_gb=32, allow_large=lambda n: n == "huge:70b", **KW)
    assert c.synthesis.name == "huge:70b" and c.synthesis_warning is None
