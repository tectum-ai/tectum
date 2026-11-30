import json

import httpx
import pytest

from tectum_fetch.intent import IntentOptimizer, classify_rules, extract_keywords

from tectum_fetch.testing import make_config, with_tags


@pytest.mark.parametrize(
    "query,intent",
    [
        ("what is 2+2", "direct"),
        ("12 * (4 + 3)", "direct"),
        ("convert 100 F to Celsius", "direct"),
        ("how do you spell necessary", "direct"),
        ("speed of light in a vacuum", "direct"),
        ("latest news on the port strike", "news"),
        ("who is the prime minister of Canada", "news"),
        ("current price of copper", "news"),
        ("how does a heat pump work", "reference"),
        ("history of the Hanseatic League", "reference"),
        ("why is the sky blue", "reference"),
        ("Traceback (most recent call last):\n  File \"a.py\", line 3\nValueError: bad", "logs"),
        ("2026-01-03 10:22:01 host ERROR disk full", "logs"),
        ("scan the subnet for open ports", "network"),
    ],
)
def test_rule_classifier(query, intent):
    assert classify_rules(query)[0] == intent


def test_keywords_drop_stopwords_and_duplicates():
    assert extract_keywords("What is the history of the Roman roads and roman bridges?") == [
        "history", "Roman", "roads", "bridges"]


async def test_no_model_configured_uses_rules_without_any_network():
    def explode(request):  # would fail the test if anything were sent
        raise AssertionError("no request expected")

    opt = IntentOptimizer(make_config(), transport=httpx.MockTransport(explode))
    packet = await opt.classify("how does a heat pump work", "quick")
    assert (packet.classifier, packet.intent, packet.depth) == ("rules", "reference", "quick")
    assert packet.time_limit_seconds == 30
    assert packet.target_sources == ["wiki", "web"]
    assert packet.expanded_queries[0] == "how does a heat pump work"
    assert opt.model_state == "disabled"


MODEL_ON = {"TECTUM_FETCH__INTENT_MODEL__MODEL": "small",
            "TECTUM_FETCH__INTENT_MODEL__ENDPOINT":
                '{"name": "local", "kind": "ollama", "url": "http://model.test:11434"}'}


async def test_model_answer_is_used_and_clamped():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/chat"
        body = json.loads(request.content)
        assert body["stream"] is False and "port strike" in body["messages"][1]["content"]
        assert body["keep_alive"] == "2m"        # the default: the model leaves soon after
        answer = {"intent": "news", "depth": "deep", "notes": "current event",
                  "expanded_queries": ["port strike talks", 7, "x" * 500] + ["q%d" % i for i in range(9)],
                  "keywords": ["port", "strike", {"bad": 1}]}
        return httpx.Response(200, json={"message": {"content": "```json\n" + json.dumps(answer) + "\n```"}})

    opt = IntentOptimizer(make_config(**MODEL_ON), transport=httpx.MockTransport(with_tags(handler)))
    packet = await opt.classify("port strike")
    assert (packet.classifier, packet.intent, packet.depth) == ("model", "news", "deep")
    assert packet.original_query == "port strike" and packet.expanded_queries[0] == "port strike"
    assert len(packet.expanded_queries) == 5 and all(len(q) <= 200 for q in packet.expanded_queries)
    assert packet.keywords == ["port", "strike"]
    assert packet.memory_ttl_days == 1 and packet.needs_quorum is True


@pytest.mark.parametrize("failure", ["down", "timeout", "http500", "garbage", "bad_intent"])
async def test_unreachable_or_bad_model_falls_back_to_rules_with_cooldown(failure):
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if failure == "down":
            raise httpx.ConnectError("refused")
        if failure == "timeout":
            raise httpx.ReadTimeout("slow")
        if failure == "http500":
            return httpx.Response(500)
        if failure == "garbage":
            return httpx.Response(200, json={"message": {"content": "I think it is news!"}})
        return httpx.Response(200, json={"message": {"content": '{"intent": "poetry"}'}})

    now = [100.0]
    transport = httpx.MockTransport(handler if failure in ("down", "timeout") else with_tags(handler))
    opt = IntentOptimizer(make_config(**MODEL_ON), transport=transport, clock=lambda: now[0])
    packet = await opt.classify("latest news on the port strike")
    assert (packet.classifier, packet.intent) == ("rules", "news")
    assert opt.model_state == "unreachable"
    await opt.classify("another question")
    assert calls == 1, "model must not be retried during the cooldown"
    now[0] += 61
    await opt.classify("a third question")
    assert calls == 2


async def test_openai_kind_uses_chat_completions_and_optional_key():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["path"] = request.url.path
        seen["auth"] = request.headers.get("authorization")
        return httpx.Response(200, json={"choices": [{"message": {"content": '{"intent":"reference"}'}}]})

    cfg = make_config(**{**MODEL_ON, "TECTUM_FETCH__INTENT_MODEL__ENDPOINT":
                         '{"name": "big", "kind": "openai", "url": "http://model.test:11434"}'})
    opt = IntentOptimizer(cfg, transport=httpx.MockTransport(handler), api_key="k")
    packet = await opt.classify("how do tides work")
    assert packet.classifier == "model" and seen == {"path": "/v1/chat/completions", "auth": "Bearer k"}


# ── a shared model host: named model only, size cap, keep_alive ──────────────────────────


def chat_ok(seen):
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return httpx.Response(200, json={"message": {"content": '{"intent": "news"}'}})
    return handler


async def test_intent_model_over_the_size_cap_is_refused_and_rules_are_used():
    seen, tags = [], []
    transport = httpx.MockTransport(with_tags(chat_ok(seen), {"small": 30.0}, tags))
    opt = IntentOptimizer(make_config(**MODEL_ON), transport=transport)
    packet = await opt.classify("how does a heat pump work")
    assert (packet.classifier, packet.intent) == ("rules", "reference")
    assert opt.model_state == "refused" and seen == []          # the model was never asked
    assert "small is 30 GB, over models.max_model_gb (16)" in opt.model_refused
    await opt.classify("another question")
    assert len(tags) == 1 and seen == []                        # the size is remembered

    # allow_large on fetch.intent_model lets the named model through
    seen = []
    opt = IntentOptimizer(make_config(**MODEL_ON, TECTUM_FETCH__INTENT_MODEL__ALLOW_LARGE="true"),
                          transport=httpx.MockTransport(with_tags(chat_ok(seen), {"small": 30.0})))
    assert (await opt.classify("port strike")).classifier == "model" and opt.model_state == "ok"

    # the cap comes with the endpoint core resolved
    endpoint = {"name": "local", "kind": "ollama", "url": "http://model.test:11434", "max_model_gb": 2}
    cfg = make_config(**{**MODEL_ON, "TECTUM_FETCH__INTENT_MODEL__ENDPOINT": json.dumps(endpoint)})
    opt = IntentOptimizer(cfg, transport=httpx.MockTransport(with_tags(chat_ok([]), {"small": 5.0})))
    assert (await opt.classify("port strike")).classifier == "rules"
    assert "over models.max_model_gb (2)" in opt.model_refused


async def test_only_the_named_intent_model_is_asked_with_keep_alive_from_the_models_section():
    seen = []
    endpoint = {"name": "local", "kind": "ollama", "url": "http://model.test:11434", "keep_alive": "45s"}
    cfg = make_config(**{**MODEL_ON, "TECTUM_FETCH__INTENT_MODEL__ENDPOINT": json.dumps(endpoint)})
    # Larger models are installed beside the named one; none of them is touched.
    transport = httpx.MockTransport(with_tags(chat_ok(seen), {"small": 3.0, "huge:70b": 42.0}))
    opt = IntentOptimizer(cfg, transport=transport)
    assert (await opt.classify("port strike")).classifier == "model"
    assert [(b["model"], b["keep_alive"]) for b in seen] == [("small", "45s")]
    # no model named: the rules classify, and nothing is sent at all
    unnamed = IntentOptimizer(make_config(**{**MODEL_ON, "TECTUM_FETCH__INTENT_MODEL__MODEL": ""}),
                              transport=transport)
    assert (await unnamed.classify("port strike")).classifier == "rules" and len(seen) == 1


# ── the model host is in use: classify by rules, and keep the reason ─────────────────────


class FakeKeeper:
    def __init__(self, turn):
        self.turn, self.asked = turn, []

    async def ensure(self, model, vram_gb):
        self.asked.append((model, vram_gb))
        return self.turn


async def test_when_the_host_is_busy_the_rules_classify_and_no_model_is_loaded():
    from tectum_common.arbiter import Busy

    seen = []
    busy = Busy(holder="reason", purpose="answering a question with a, b", eta_s=90, position=2)
    keeper = FakeKeeper(busy)
    opt = IntentOptimizer(make_config(**MODEL_ON), keeper=keeper,
                          transport=httpx.MockTransport(with_tags(chat_ok(seen), {"small": 3.0})))
    packet = await opt.classify("how does a heat pump work")
    assert (packet.classifier, packet.intent) == ("rules", "reference") and seen == []
    assert opt.model_state == "busy" and opt.model_busy is busy and keeper.asked == [("small", 3.6)]
    keeper.turn = True
    assert (await opt.classify("port strike")).classifier == "model" and opt.model_state == "ok"


async def test_without_an_arbiter_api_ps_decides_whether_the_intent_model_may_load():
    seen, resident = [], {"models": [{"name": "theirs:70b", "size_vram": 42_000_000_000}]}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/ps":
            return httpx.Response(200, json=resident)
        return chat_ok(seen)(request)

    endpoint = {"name": "local", "kind": "ollama", "url": "http://model.test:11434", "gpu_total_gb": 44}
    cfg = make_config(**{**MODEL_ON, "TECTUM_FETCH__INTENT_MODEL__ENDPOINT": json.dumps(endpoint)})
    opt = IntentOptimizer(cfg, transport=httpx.MockTransport(with_tags(handler, {"small": 3.0})))
    assert (await opt.classify("port strike")).classifier == "rules" and seen == []   # 42 + 3.6 > 44
    assert opt.model_state == "busy" and "theirs:70b" in opt.model_busy.purpose
    resident["models"] = []
    assert (await opt.classify("port strike")).classifier == "model" and len(seen) == 1
