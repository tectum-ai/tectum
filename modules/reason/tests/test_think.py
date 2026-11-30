"""Ollama's ``think`` field: off by default for every chat call of a run (a small
reasoning model left to think spent its whole budget on it and gave no synthesis),
on per model or per site when asked, and never an error on a model or server that
does not know it. Also: every answer, failed or not, says how long it took."""

import asyncio

import httpx
import pytest

from tectum_reason.config import Lineup, ReasonConfig
from tectum_reason.llm import ModelClient, ModelError, ModelInfo
from tectum_reason.quorum import Quorum
from tectum_reason.testing import ENDPOINT, FakeModelServer, model

FACTS = "The bridge opened in 1932. It carries eight lanes of traffic."


def lineup(**models):
    return Lineup.from_sections({"endpoints": [ENDPOINT], "embed": {"endpoint": "local",
                                                                    "model": "fake-embed"},
                                 **models}, {})


async def run(server, the_lineup=None, synthesis="m1"):
    client = ModelClient(transport=server.transport)
    try:
        return await Quorum(client, ReasonConfig(), the_lineup or lineup()).run(
            "When did the bridge open?", "", [model(n) for n in server.answers],
            model(synthesis) if synthesis else None)
    finally:
        await client.aclose()


async def test_every_chat_call_of_a_run_says_think_false_by_default():
    server = FakeModelServer({"m1": FACTS, "m2": FACTS.replace("1932", "1937")})
    result = await run(server)
    assert result.synthesis_method == "model"
    roles = {role for role, _, _ in server.thinks}
    assert roles == {"contributor", "claims", "judge", "synthesis"}
    assert {think for _, _, think in server.thinks} == {False}


def test_think_comes_from_the_site_default_and_a_model_entry_overrides_it():
    plain = lineup()
    assert plain.think is False and plain.think_for("anything") is False
    mixed = lineup(think=True, contributors=["a:8b", {"model": "qwen3.5:9b", "think": False},
                                             {"model": "gpt-oss:20b", "think": "high"}],
                   synthesis={"model": "deep:14b", "think": False})
    assert mixed.think_for("a:8b") is True                       # the site default
    assert mixed.think_for("qwen3.5:9b") is False                # its entry
    assert mixed.think_for("gpt-oss:20b") == "high"              # a level, passed as given
    assert mixed.think_for("deep:14b") is False                  # the synthesis entry
    assert lineup(contributors=[{"model": "x", "think": True}]).think_for("x:latest") is True
    # A value Ollama would not take is ignored: the default applies, nothing fails.
    odd = lineup(think="sometimes", contributors=[{"model": "x", "think": 3}])
    assert odd.think is False and odd.think_for("x") is False
    # reason.models overrides the shared section, like every other key
    over = Lineup.from_sections({"endpoints": [ENDPOINT], "think": True}, {"think": False})
    assert over.think is False


async def test_a_model_entry_with_think_true_thinks_and_its_reasoning_is_kept_apart():
    server = FakeModelServer({"m1": FACTS, "m2": FACTS})
    server.thinking["m2"] = "recalling the opening date"
    result = await run(server, lineup(contributors=["m1", {"model": "m2", "think": True}]))
    sent = {(role, name): think for role, name, think in server.thinks}
    assert sent[("contributor", "m1")] is False and sent[("contributor", "m2")] is True
    m2 = next(a for a in result.answers if a.model == "m2")
    assert m2.content == FACTS and m2.thinking == "recalling the opening date"


async def test_a_model_or_server_that_rejects_think_is_asked_again_without_it_once():
    server = FakeModelServer({"llama": FACTS, "m1": FACTS})
    server.no_think.add("llama")
    client = ModelClient(transport=server.transport)
    quorum = Quorum(client, ReasonConfig(), lineup())
    llama = model("llama")
    first = await quorum.run("q", "", [llama, model("m1")], model("m1"))
    assert all(a.ok for a in first.answers)
    llama_calls = [think for role, name, think in server.thinks if name == "llama"]
    assert llama_calls == [False, "absent"]                     # rejected, then asked plainly
    server.thinks.clear()
    await quorum.run("q", "", [llama], model("m1"))
    assert [t for _, n, t in server.thinks if n == "llama"] == ["absent"]   # not sent again
    await client.aclose()


async def test_a_400_that_is_not_about_think_is_not_retried():
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(400, json={"error": "invalid format"})

    client = ModelClient(transport=httpx.MockTransport(handler))
    with pytest.raises(ModelError, match="HTTP 400"):
        await client.chat(model("m"), [{"role": "user", "content": "x"}], timeout_s=5, think=False)
    assert len(calls) == 1
    await client.aclose()


async def test_an_answer_that_is_only_reasoning_says_so():
    server = FakeModelServer({"qwen": ""})
    server.thinking["qwen"] = "a very long chain of thought"
    client = ModelClient(transport=server.transport)
    with pytest.raises(ModelError, match="only its reasoning"):
        await client.chat(model("qwen"), [{"role": "user", "content": "x"}], timeout_s=5, think=True)
    await client.aclose()


async def test_an_openai_compatible_endpoint_is_never_sent_think():
    bodies = []

    def handler(request):
        bodies.append(request.read())
        return httpx.Response(200, json={"choices": [{"message": {"content": "hello"}}]})

    client = ModelClient(transport=httpx.MockTransport(handler))
    remote = ModelInfo("gpt-x", "cloud", "openai", "https://api.test", None, local=False)
    quorum = Quorum(client, ReasonConfig(), lineup(think=True))
    assert quorum._think(remote) is None
    await client.chat(remote, [{"role": "user", "content": "x"}], timeout_s=5,
                      think=quorum._think(remote))
    assert b"think" not in bodies[0]
    await client.aclose()


async def test_every_answer_records_how_long_it_took_even_a_failed_one():
    async def slow_then_fail(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(0.05)
        return httpx.Response(500)

    client = ModelClient(transport=httpx.MockTransport(slow_then_fail))
    answer = await Quorum(client, ReasonConfig(), lineup())._ask(model("m"), [], 0)
    assert not answer.ok and answer.endpoint == "local" and answer.duration_ms >= 40
    await client.aclose()

    server = FakeModelServer({"m1": FACTS})
    result = await run(server)
    assert result.answers[0].ok and result.answers[0].duration_ms is not None
    assert result.answers[0].endpoint == "local"
