"""The shared-host rules every module follows, against mocked /api/tags and /api/ps replies."""

import httpx

from tectum_common import modelguard as guard

TAGS = {"models": [{"name": "qwen:9b", "size": 6_600_000_000}, {"name": "deep:70b", "size": 42_000_000_000},
                   {"name": "olmo:latest", "size": 4_000_000_000}, {"name": "nosize:1b"}, "junk"]}


def test_sizes_from_api_tags_and_the_cap():
    assert guard.model_size_gb(TAGS, "qwen:9b") == 6.6
    assert guard.model_size_gb(TAGS, "olmo") == 4.0           # a bare name finds :latest
    assert guard.model_size_gb(TAGS, "nosize:1b") is None and guard.model_size_gb(TAGS, "absent") is None
    assert guard.model_size_gb("nope", "x") is None
    assert guard.size_refusal("qwen:9b", 6.6, 16, False) is None
    assert guard.size_refusal("edge", 16.0, 16, False) is None
    why = guard.size_refusal("deep:70b", 42.0, 16, False)
    assert why == ("deep:70b is 42 GB, over models.max_model_gb (16); "
                   "set allow_large: true on its entry to use it")
    assert guard.size_refusal("deep:70b", 42.0, 16, True) is None
    assert guard.size_refusal("unknown", None, 16, False) is None


def test_resident_models_from_api_ps():
    ps = {"models": [{"name": "a", "size": 9e9, "size_vram": 8e9}, {"name": "b:latest", "size": 5e9},
                     {"name": "cpu-only", "size_vram": 0, "size": 0}, {"size": 1}, 7]}
    held = guard.resident_models(ps)
    assert held == {"a": 8.0, "b:latest": 5.0, "cpu-only": 0.0}
    assert guard.is_resident("b", held) and guard.is_resident("a", held) and not guard.is_resident("c", held)
    assert guard.resident_models({}) == {} and guard.resident_models(None) == {}


def test_keep_alive_and_cap_values_are_validated_with_safe_defaults():
    assert guard.DEFAULT_KEEP_ALIVE == "2m" and guard.DEFAULT_MAX_MODEL_GB == 16
    for good, want in (("2m", "2m"), ("90S", "90s"), ("1h", "1h"), (30, 30), ("45", 45), (0, 0)):
        assert guard.keep_alive_value(good) == want
    for bad in (-1, "-1", "forever", None, True, "", [], "5 minutes"):
        assert guard.keep_alive_value(bad) == "2m", bad      # never "keep forever"
    assert guard.max_model_gb_value(24) == 24 and guard.max_model_gb_value("8") == 8
    assert guard.max_model_gb_value(None) == 16 and guard.max_model_gb_value(0) == 16
    assert guard.endpoint_policy({"url": "u"}) == (16, "2m")
    assert guard.endpoint_policy({"max_model_gb": 8, "keep_alive": "30s"}) == (8, "30s")
    assert guard.endpoint_policy("a-name-core-could-not-resolve") == (16, "2m")


async def test_size_gate_asks_api_tags_once_and_only_for_ollama():
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        return httpx.Response(200, json=TAGS)

    now = [0.0]
    gate = guard.SizeGate(clock=lambda: now[0])
    args = dict(kind="ollama", url="http://m.test", max_gb=16, allow_large=False)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        assert await gate.refusal(client, model="qwen:9b", **args) is None
        assert "deep:70b is 42 GB" in await gate.refusal(client, model="deep:70b", **args)
        assert gate.reason is not None
        await gate.refusal(client, model="deep:70b", **args)
        assert calls == ["/api/tags", "/api/tags"]               # one per model, then remembered
        now[0] = 301.0
        await gate.refusal(client, model="deep:70b", **args)
        assert len(calls) == 3                                   # asked again after five minutes
        # allowed explicitly, or served elsewhere: nothing to ask
        assert await gate.refusal(client, model="deep:70b", **{**args, "allow_large": True}) is None
        assert await gate.refusal(client, model="deep:70b", **{**args, "kind": "openai"}) is None
        assert len(calls) == 3
        # not installed: not refused here; asking for it fails by itself and loads nothing
        assert await gate.refusal(client, model="absent", **args) is None


def test_the_size_cap_is_per_client_and_the_default_is_for_clients_without_a_profile():
    models = {"max_model_gb": 16, "clients": {
        "trade": {"max_model_gb": 36, "priority": "normal", "exclusive_allowed": True,
                  "schedule": [{"cron": "35 9 * * 1-5", "tz": "America/New_York", "label": "Trade research"},
                               {"no": "cron"}, "junk"]},
        "bulk": {"allow_large": True, "priority": "background"},
        "odd": {"priority": "urgent", "max_model_gb": "lots"},
        "broken": "yes"}}
    anyone = guard.client_profile(models, "reason")
    assert (anyone.listed, anyone.max_model_gb, anyone.allow_large, anyone.exclusive_allowed) == (False, 16, False, False)
    assert anyone.refusal("think:31b", 20.0) is not None                   # the default cap
    assert anyone.refusal("think:31b", 20.0, entry_allows=True) is None    # its entry says allow_large

    trade = guard.client_profile(models, "trade")
    assert trade.listed and trade.max_model_gb == 36 and trade.exclusive_allowed
    assert trade.refusal("think:31b", 20.0) is None and trade.refusal("json:27b", 17.0) is None
    assert "over models.max_model_gb (36)" in trade.refusal("deep:70b", 42.0)   # held to its own cap
    assert [s["label"] for s in trade.schedule] == ["Trade research"]

    bulk = guard.client_profile(models, "bulk")
    assert bulk.allow_large and bulk.max_model_gb == 16 and bulk.refusal("deep:70b", 42.0) is None
    # priority: a client gets what it asks for, never more than its profile allows
    assert bulk.clamp_priority("interactive") == "background" and bulk.clamp_priority("background") == "background"
    assert trade.clamp_priority("interactive") == "normal" and trade.clamp_priority("background") == "background"
    assert trade.clamp_priority(None) == "normal" and trade.clamp_priority("nonsense") == "normal"
    odd = guard.client_profile(models, "odd")
    assert odd.priority is None and odd.max_model_gb == 16                 # bad values fall back
    assert odd.clamp_priority("interactive") == "interactive"              # no ceiling stated: any
    assert anyone.clamp_priority("interactive") == "interactive" and anyone.clamp_priority(None) == "normal"
    assert guard.client_profile(models, "broken").listed is False
    assert guard.client_profile(None, "x").max_model_gb == 16 and guard.client_profile({"clients": []}, "x").listed is False
