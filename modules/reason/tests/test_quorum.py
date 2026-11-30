"""The quorum run against a scripted model endpoint: agreement, split, one outlier,
one model down, and what happens when parts of the analysis are unavailable."""

import httpx
import pytest

from tectum_reason import planner
from tectum_reason.config import Lineup, ReasonConfig
from tectum_reason.llm import ModelClient, ModelError, ModelInfo
from tectum_reason.quorum import Quorum
from tectum_reason.testing import ENDPOINT, FakeModelServer, model

FACTS = "The bridge opened in 1932. It carries eight lanes of traffic."
LINEUP = Lineup(endpoints=(ENDPOINT,), vram_budget_gb=24, embed_endpoint=ENDPOINT,
                embed_model="fake-embed")


async def run(server, *, question="When did the bridge open?", context="", lineup=LINEUP,
              synthesis="m1", sizes=None, **cfg):
    client = ModelClient(transport=server.transport)
    contributors = [model(n, (sizes or {}).get(n, 5.0)) for n in server.answers]
    synth = model(synthesis) if synthesis else None
    result = await Quorum(client, ReasonConfig(**cfg), lineup).run(question, context, contributors, synth)
    await client.aclose()
    return result


def labels(result):
    return sorted((c["label"], tuple(c["models"])) for c in result.claims)


async def test_agreement_gives_consensus_and_low_drift():
    server = FakeModelServer({"m1": FACTS, "m2": FACTS, "m3": "It carries eight lanes of traffic. "
                                                              "The bridge opened in 1932."})
    result = await run(server)
    assert [a.ok for a in result.answers] == [True, True, True]
    assert labels(result) == [("consensus", ("m1", "m2", "m3")), ("consensus", ("m1", "m2", "m3"))]
    assert result.agreement == 1.0 and result.similarity_method == "embedding"
    assert all(d["drift"] < 0.01 and d["solo_claims"] == 0 for d in result.drift)
    assert set(result.similarities) == {("m1", "m2"), ("m1", "m3"), ("m2", "m3")}
    # Every raw answer is kept, and every wording of every claim.
    assert [a.content for a in result.answers][:2] == [FACTS, FACTS] and len(result.mentions) == 6
    # Synthesis was written from the claim table, by the synthesis model, citing the models.
    assert result.synthesis_method == "model" and result.synthesis.startswith("SYNTHESIS FROM TABLE")
    assert "CONSENSUS:" in server.synthesis_prompt and "[m1, m2, m3]" in server.synthesis_prompt
    assert FACTS not in server.synthesis_prompt  # the table, not the raw answers
    assert result.notes == []


async def test_every_contributor_gets_exactly_the_same_prompt_and_context():
    server = FakeModelServer({"m1": FACTS, "m2": FACTS, "m3": FACTS})
    await run(server, context="Fetched: the bridge opened in March 1932. " + "x" * 9000,
              context_chars=100)
    prompts_seen = list(server.contributor_messages.values())
    assert len(prompts_seen) == 3 and prompts_seen[0] == prompts_seen[1] == prompts_seen[2]
    user = prompts_seen[0][1]["content"]
    assert "<reference>" in user and "may be wrong" in user and "x" * 200 not in user  # capped
    assert "answer from your own knowledge" in user  # off-topic context must not silence a model
    assert "When did the bridge open?" in user


async def test_split_is_stored_as_contested_not_averaged_away():
    old, new = "The bridge opened in 1932.", "The bridge opened in 1937."
    server = FakeModelServer({"m1": old, "m2": old, "m3": new, "m4": new})
    result = await run(server)
    assert labels(result) == [("contested", ("m1", "m2")), ("contested", ("m3", "m4"))]
    by_models = {tuple(c["models"]): c for c in result.claims}
    assert by_models[("m1", "m2")]["contradicts"] == [by_models[("m3", "m4")]["cluster"]]
    assert by_models[("m1", "m2")]["claim"] == old and by_models[("m3", "m4")]["claim"] == new
    assert 0 < result.agreement < 1
    assert all(d["contested_claims"] == 1 for d in result.drift)
    # Both sides reach the synthesis prompt, labelled contested, each with its models.
    table = server.synthesis_prompt
    assert "CONTESTED:" in table and "1932" in table and "1937" in table
    assert "[m1, m2]" in table and "[m3, m4]" in table and "CONSENSUS" not in table
    assert "1932" in result.synthesis and "1937" in result.synthesis


async def test_one_outlier_is_solo_and_has_the_highest_drift():
    server = FakeModelServer({"m1": FACTS, "m2": FACTS, "m3": FACTS,
                              "odd": "Bananas are a yellow tropical fruit."})
    result = await run(server)
    assert labels(result) == [("majority", ("m1", "m2", "m3")), ("majority", ("m1", "m2", "m3")),
                              ("solo", ("odd",))]
    drift = {d["model"]: d for d in result.drift}
    assert drift["odd"]["drift"] > 3 * drift["m1"]["drift"] and drift["odd"]["solo_claims"] == 1
    assert drift["odd"]["mean_similarity"] < drift["m1"]["mean_similarity"]
    assert result.similarities[("m1", "odd")] < 0.2 and result.similarities[("m1", "m2")] == 1.0
    assert "SOLO:" in server.synthesis_prompt and "[odd]" in server.synthesis_prompt


async def test_outlier_that_contradicts_the_majority_makes_both_sides_contested():
    server = FakeModelServer({"m1": "The bridge opened in 1932.", "m2": "The bridge opened in 1932.",
                              "m3": "The bridge opened in 1932.", "odd": "The bridge opened in 1957."})
    result = await run(server)
    assert labels(result) == [("contested", ("m1", "m2", "m3")), ("contested", ("odd",))]


async def test_one_model_down_the_others_still_produce_a_result():
    server = FakeModelServer({"m1": FACTS, "down": httpx.ConnectError("refused"), "m3": FACTS})
    result = await run(server)
    failed = next(a for a in result.answers if a.model == "down")
    assert not failed.ok and failed.unreachable and "unreachable" in failed.error
    assert [a.model for a in result.answered] == ["m1", "m3"]
    assert labels(result) == [("consensus", ("m1", "m3")), ("consensus", ("m1", "m3"))]
    assert all(c["answered"] == 2 for c in result.claims)  # consensus of those that answered
    assert [d["model"] for d in result.drift] == ["m1", "m3"]
    assert any("down did not answer" in n for n in result.notes)
    assert not result.endpoint_unreachable


@pytest.mark.parametrize("failure", [httpx.ReadTimeout("slow"), None])
async def test_a_model_that_times_out_or_is_missing_is_recorded_not_fatal(failure):
    server = FakeModelServer({"m1": FACTS, "bad": failure})
    result = await run(server)
    assert [a.ok for a in result.answers] == [True, False] and len(result.answered) == 1
    assert labels(result) == [("solo", ("m1",)), ("solo", ("m1",))]  # one voice is never consensus
    assert result.agreement is None and result.drift[0]["drift"] == 0.0


async def test_whole_endpoint_off_is_reported_as_unreachable_with_no_analysis():
    server = FakeModelServer({"m1": FACTS, "m2": FACTS})
    server.up = False
    result = await run(server)
    assert result.endpoint_unreachable and result.answered == [] and result.claims == []
    assert result.synthesis == "" and len(result.notes) == 2
    refused = FakeModelServer({"m1": None, "m2": None})  # endpoint up, models missing: not "off"
    assert not (await run(refused)).endpoint_unreachable


async def test_no_embedding_model_falls_back_to_lexical_and_says_so():
    server = FakeModelServer({"m1": FACTS, "m2": FACTS}, broken={"embed"})
    result = await run(server)
    assert result.similarity_method == "lexical" and result.agreement == 1.0
    assert sum("shared wording only" in n for n in result.notes) == 1
    assert result.drift[0]["method"] == "lexical" and labels(result)[0][0] == "consensus"
    unconfigured = await run(FakeModelServer({"m1": FACTS, "m2": FACTS}),
                             lineup=Lineup(endpoints=(ENDPOINT,)))
    assert unconfigured.similarity_method == "lexical"
    assert any("no embedding model configured" in n for n in unconfigured.notes)


async def test_claims_judge_and_synthesis_each_degrade_on_their_own():
    answers = {"m1": "The bridge opened in 1932.", "m2": "The bridge opened in 1937."}
    no_claims = await run(FakeModelServer(answers, broken={"claims"}))
    assert len(no_claims.claims) == 2 and any("fell back to sentences" in n for n in no_claims.notes)
    no_judge = await run(FakeModelServer(answers, broken={"judge"}))
    assert [c["label"] for c in no_judge.claims] == ["solo", "solo"]  # by support only
    assert any("contradiction check unavailable" in n for n in no_judge.notes)
    no_synth = await run(FakeModelServer(answers, broken={"synthesis"}))
    assert no_synth.synthesis_method == "template" and no_synth.synthesis_model == ""
    assert "contested, not resolved here" in no_synth.synthesis
    assert "The bridge opened in 1932. [m1]" in no_synth.synthesis
    assert "The bridge opened in 1937. [m2]" in no_synth.synthesis
    assert any("by template" in n for n in no_synth.notes)
    garbage = await run(FakeModelServer(answers, judge=lambda claims: "not json"))  # type: ignore[arg-type,return-value]
    assert [c["label"] for c in garbage.claims] == ["solo", "solo"]


async def test_a_plan_that_fits_runs_together_and_one_that_does_not_runs_one_at_a_time():
    server = FakeModelServer({"big1": FACTS, "small": FACTS, "huge": FACTS})
    # By default contributors run one at a time even when they fit together.
    assert (await run(server, sizes={"big1": 10, "small": 2, "huge": 40})).plan["mode"] == "sequential"
    server = FakeModelServer({"big1": FACTS, "small": FACTS, "huge": FACTS})
    result = await run(server, sizes={"big1": 10, "small": 2, "huge": 40},
                       contributors_one_at_a_time=False)
    plan = result.plan
    # 12 + 2.4 GB fit the 24 GB budget together; huge (48 GB) is over it and not allowed.
    assert plan["mode"] == "parallel" and [b["parallel"] for b in plan["batches"]] == [["big1", "small"]]
    assert plan["skipped"][0]["model"] == "huge" and plan["vram_budget_gb"] == 24
    assert {a.model: a.batch for a in result.answers} == {"big1": 0, "small": 0}
    assert any(n.startswith("huge not run") for n in result.notes)
    contributor_alive = {m: k for (role, m), k in zip(server.calls, server.keep_alives)
                         if role == "contributor"}
    assert contributor_alive == {"big1": "2m", "small": "2m"}       # nothing is unloaded early

    # does not fit one batch: one at a time, each dropped (keep_alive 0) once it has answered
    server = FakeModelServer({"a": FACTS, "b": FACTS, "c": FACTS})
    tight = await run(server, sizes={"a": 10, "b": 10, "c": 10})
    assert tight.plan["mode"] == "sequential"
    assert [b["parallel"] for b in tight.plan["batches"]] == [["a"], ["b"], ["c"]]
    assert all(b["unload_after"] for b in tight.plan["batches"])
    assert sorted(a.batch for a in tight.answers) == [0, 1, 2]
    asked = [(m, k) for (role, m), k in zip(server.calls, server.keep_alives) if role == "contributor"]
    assert asked == [("a", 0), ("b", 0), ("c", 0)]                  # in order, never two at once
    assert tight.plan["sequence"][-1] == "load c when asked, answer, unload"   # the synthesis model is m1

    # when the last contributor is the model the analysis uses next, it is not dropped only to
    # be loaded again a moment later; still never two at once
    server = FakeModelServer({"a": FACTS, "b": FACTS, "c": FACTS})
    kept = await run(server, sizes={"a": 10, "b": 10, "c": 10}, synthesis="c")
    asked = [(m, k) for (role, m), k in zip(server.calls, server.keep_alives) if role == "contributor"]
    assert asked == [("a", 0), ("b", 0), ("c", "2m")]
    assert kept.plan["sequence"] == ["load a when asked, answer, unload", "load b when asked, answer, unload",
                                     "load c when asked, answer, keep for the synthesis"]
    assert [b["unload_after"] for b in kept.plan["batches"]] == [True, True, False]
    # a model that is not last is always dropped, even if the synthesis will want it later
    server = FakeModelServer({"a": FACTS, "b": FACTS, "c": FACTS})
    await run(server, sizes={"a": 10, "b": 10, "c": 10}, synthesis="a")
    assert [(m, k) for (role, m), k in zip(server.calls, server.keep_alives) if role == "contributor"] == [
        ("a", 0), ("b", 0), ("c", 0)]
    # the analysis afterwards loads its model lazily again, with the normal keep_alive
    assert {k for (role, _), k in zip(server.calls, server.keep_alives) if role != "contributor"} == {"2m"}


async def test_reasoning_tags_are_kept_apart_from_the_answer():
    server = FakeModelServer({"m1": "<think>let me recall the date</think>The bridge opened in 1932.",
                              "m2": "The bridge opened in 1932."})
    result = await run(server)
    first = result.answers[0]
    assert first.content == "The bridge opened in 1932." and first.thinking == "let me recall the date"
    assert labels(result) == [("consensus", ("m1", "m2"))]


async def test_model_client_lists_chats_and_embeds_ollama_and_openai():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": "gpt-x"}, {"id": "text-embedding-3"}]})
        if request.url.path == "/v1/chat/completions":
            assert request.headers["authorization"] == "Bearer k"
            return httpx.Response(200, json={"choices": [{"message": {"content": "hello"}}],
                                             "usage": {"prompt_tokens": 3, "completion_tokens": 1}})
        if request.url.path == "/v1/embeddings":
            return httpx.Response(200, json={"data": [{"embedding": [1, 0]}, {"embedding": [0, 1]}]})
        if request.url.path == "/api/tags":
            return httpx.Response(200, json={"models": [
                {"name": "qwen:9b", "size": 6_600_000_000, "details": {"family": "qwen"}},
                {"name": "nomic-embed-text:latest", "size": 300_000_000, "details": {"family": "nomic-bert"}},
                {"name": "nosize"}, {"bogus": 1}]})
        return httpx.Response(500)

    client = ModelClient(transport=httpx.MockTransport(handler), api_key="k")
    openai = {"name": "cloud", "kind": "openai", "url": "https://api.test"}
    listed = await client.list_models(openai)
    assert [(m.name, m.local, m.size_gb, m.is_embedding) for m in listed] == [
        ("gpt-x", False, None, False), ("text-embedding-3", False, None, True)]
    reply = await client.chat(listed[0], [{"role": "user", "content": "hi"}], timeout_s=5)
    assert (reply.content, reply.tokens_in, reply.tokens_out) == ("hello", 3, 1)
    assert await client.embed(openai, "e", ["a", "b"], timeout_s=5) == [[1.0, 0.0], [0.0, 1.0]]
    local = await client.list_models(ENDPOINT)
    assert [(m.name, m.size_gb, m.is_embedding) for m in local] == [
        ("qwen:9b", 6.6, False), ("nomic-embed-text:latest", 0.3, True), ("nosize", None, False)]
    with pytest.raises(ModelError) as err:  # 500 on /api/chat
        await client.chat(local[0], [{"role": "user", "content": "x"}], timeout_s=5)
    assert not err.value.unreachable
    with pytest.raises(ModelError):  # count mismatch
        await client.embed(openai, "e", ["only one"], timeout_s=5)
    await client.aclose()


async def test_model_call_has_a_hard_timeout():
    import asyncio

    async def stall(request):
        await asyncio.sleep(30)

    client = ModelClient(transport=httpx.MockTransport(stall))
    started = asyncio.get_running_loop().time()
    with pytest.raises(ModelError, match="no answer within") as err:
        await client.chat(ModelInfo("m", "local", "ollama", "http://x", 1.0),
                          [{"role": "user", "content": "x"}], timeout_s=0.05)
    assert err.value.unreachable and asyncio.get_running_loop().time() - started < 2
    await client.aclose()


def test_direct_planner_choice_is_exposed_for_the_worker():
    assert planner._find("m1", [model("m1")]).name == "m1"


async def test_an_endpoint_gets_its_own_key_and_no_other_endpoints_key():
    from tectum_reason.config import Lineup

    seen: dict[str, str | None] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen[request.url.host] = request.headers.get("authorization")
        if request.url.path.endswith("/models"):
            return httpx.Response(200, json={"data": [{"id": "agent-model"}]})
        return httpx.Response(200, json={"models": []})

    lineup = Lineup.from_sections({"endpoints": [
        {"name": "local", "kind": "ollama", "url": "http://ollama.test:11434"},
        {"name": "agent", "kind": "openai", "url": "http://agent.test:8000/v1", "api_key_env": "AGENT_API_KEY"},
        {"name": "other", "kind": "openai", "url": "http://other.test/v1", "api_key_env": "UNSET_KEY"},
        {"name": "odd", "kind": "openai", "url": "http://odd.test/v1", "api_key_env": "not a name"},
    ]}, {})
    by_name = {e["name"]: e for e in lineup.endpoints}
    assert by_name["agent"]["api_key_env"] == "AGENT_API_KEY" and "api_key_env" not in by_name["odd"]

    client = ModelClient(transport=httpx.MockTransport(handler), environ={"AGENT_API_KEY": "agent-key"})
    client.key_envs = {e["url"]: e["api_key_env"] for e in lineup.endpoints if e.get("api_key_env")}
    for endpoint in lineup.endpoints:
        await client.list_models(endpoint)
    assert seen == {"ollama.test": None, "agent.test": "Bearer agent-key", "other.test": None, "odd.test": None}

    # the module-wide key still serves endpoints that name none, and only those
    client.api_key = "module-key"
    seen.clear()
    for endpoint in lineup.endpoints:
        await client.list_models(endpoint)
    assert seen["agent.test"] == "Bearer agent-key" and seen["other.test"] is None
    assert seen["ollama.test"] == seen["odd.test"] == "Bearer module-key"
    assert "agent-key" not in repr(client)
