"""The shared-host rules, against a mocked Ollama (/api/tags, /api/ps): what is resident
counts against the host, resident models are free to use, and nothing is loaded that
would not fit beside the rest."""

import pytest

from tectum_reason.config import Lineup, ReasonConfig
from tectum_reason.llm import ModelClient
from tectum_reason.quorum import Quorum
from tectum_reason.room import HostGate, NoRoom, keep_alive_seconds, shortfall
from tectum_reason.testing import ENDPOINT, FakeModelServer, model

FACTS = "The bridge opened in 1932. It carries eight lanes of traffic."


def lineup(total=24.0, **kw):
    return Lineup(endpoints=(ENDPOINT,), vram_budget_gb=24, gpu_total_gb=total,
                  embed_endpoint=ENDPOINT, embed_model="fake-embed", **kw)


def test_shortfall_counts_everything_resident_and_charges_nothing_for_resident_models():
    a, b = model("a", 5), model("b", 6)
    needs = {"a": 6.0, "b": 7.2}
    assert shortfall([a, b], needs, {}, 24) is None                       # empty host: 13.2 fits
    assert shortfall([a, b], needs, {"image-model": 10.0}, 24) is None    # 10 + 13.2 fits
    why = shortfall([a, b], needs, {"other:70b": 12.0}, 24)               # 12 + 13.2 does not
    assert "12.0 GB resident + 13.2 GB to load (a, b) > gpu_total_gb 24" == why
    # both already resident: free to use, however full the host is
    assert shortfall([a, b], needs, {"a": 6.0, "b:latest": 7.0, "other:70b": 40.0}, 24) is None
    # one resident: only the other must fit beside everything that is there
    assert shortfall([a, b], needs, {"a": 6.0, "other": 10.0}, 24) is None        # 16 + 7.2
    assert "to load (b)" in shortfall([a, b], needs, {"a": 6.0, "other": 11.0}, 24)  # 17 + 7.2
    assert keep_alive_seconds("2m") == 120 and keep_alive_seconds(45) == 45
    assert keep_alive_seconds("90s") == 90 and keep_alive_seconds("1h") == 3600


async def gate_for(server, total=24.0, **kw):
    slept = []

    async def sleep(seconds):
        slept.append(seconds)
        if kw.get("on_sleep"):
            kw["on_sleep"](len(slept))

    client = ModelClient(transport=server.transport)
    return HostGate(client, lineup(total), sleep=sleep), slept


async def test_gate_reads_api_ps_and_refuses_a_load_that_would_evict_another_workload():
    server = FakeModelServer({"a": FACTS, "b": FACTS})
    gate, slept = await gate_for(server)
    batch, needs = [model("a", 5), model("b", 6)], {"a": 6.0, "b": 7.2}
    await gate.admit(batch, needs)                       # nothing resident
    assert server.ps_calls == 1
    server.resident = {"someone-elses:70b": 14.0}
    with pytest.raises(NoRoom) as busy:
        await gate.admit(batch, needs)
    assert "14.0 GB resident + 13.2 GB to load" in busy.value.detail and not busy.value.unreachable
    assert slept == []                                   # a first batch does not wait: the job is deferred
    server.resident = {"someone-elses:70b": 14.0, "a": 6.0, "b": 7.2}
    await gate.admit(batch, needs)                       # ours are resident: free to use
    # a model served elsewhere is not ours to count
    await gate.admit([model("gpt-x", None, local=False, kind="openai")], {"gpt-x": 0.0})


async def test_gate_never_loads_when_it_cannot_read_what_is_resident():
    server = FakeModelServer({"a": FACTS})
    gate, _ = await gate_for(server)
    server.ps_up = False
    with pytest.raises(NoRoom) as blind:
        await gate.admit([model("a", 5)], {"a": 6.0})
    assert "/api/ps could not be read" in blind.value.detail and not blind.value.unreachable
    server.up = False
    with pytest.raises(NoRoom) as off:
        await gate.admit([model("a", 5)], {"a": 6.0}, wait=True)
    assert off.value.unreachable


async def test_a_later_batch_waits_for_the_earlier_models_to_leave_then_gives_up():
    server = FakeModelServer({"a": FACTS})
    server.resident = {"earlier": 20.0}

    def leave_on_third(count):
        if count == 3:
            server.resident = {}

    gate, slept = await gate_for(server, on_sleep=leave_on_third)
    await gate.admit([model("a", 5)], {"a": 6.0}, wait=True)
    assert slept == [5.0, 5.0, 5.0]
    server.resident = {"stays": 20.0}
    gate, slept = await gate_for(server)
    with pytest.raises(NoRoom):
        await gate.admit([model("a", 5)], {"a": 6.0}, wait=True)
    assert sum(slept) == 150.0                           # keep_alive (2m) + 30 s, then deferred


async def test_quorum_asks_the_gate_before_every_step_and_sends_nothing_when_refused():
    server = FakeModelServer({"a": FACTS, "b": FACTS, "c": FACTS}, sizes={"a": 10, "b": 9, "c": 8})
    client = ModelClient(transport=server.transport)
    seen = []

    async def admit(batch, needs, later):
        seen.append(([m.name for m in batch], later, [c for c in server.calls if c[0] == "contributor"]))
        return {"b": 10.8}                               # b was resident before this run asked

    contributors = [model(n, s) for n, s in (("a", 10), ("b", 9), ("c", 8))]
    quorum = Quorum(client, ReasonConfig(), lineup())
    result = await quorum.run("q?", "", contributors, model("a", 10), admit=admit,
                              embed_model=model("fake-embed", 0.3))
    assert len(result.answered) == 3
    # 32.4 GB does not fit 24: one model per step, then the analysis models. Lazy: when the
    # gate is asked about a step, no model of that step or a later one has been called yet.
    assert [(names, later) for names, later, _ in seen] == [
        (["a"], False), (["b"], True), (["c"], True), (["fake-embed", "a"], True)]
    assert [len(called) for _, _, called in seen] == [0, 1, 2, 3]
    asked = {m: k for (role, m), k in zip(server.calls, server.keep_alives) if role == "contributor"}
    # a and c were loaded for this run: dropped after answering. b was already resident
    # (someone else's, or shared): it is not unloaded.
    assert asked == {"a": 0, "b": "2m", "c": 0}

    server.calls.clear()

    async def refuse(batch, needs, later):
        raise NoRoom("full")

    with pytest.raises(NoRoom):
        await quorum.run("q?", "", contributors, model("a", 10), admit=refuse)
    assert server.calls == []                            # no model was asked anything


async def test_a_whole_host_run_waits_for_other_programs_models_and_never_unloads_them():
    server = FakeModelServer({"big": FACTS})
    client = ModelClient(transport=server.transport)
    gate = HostGate(client, lineup(44), own=["big", "fake-embed"])
    big, needs = [model("big", 42)], {"big": 50.4}        # more than the host by the usual estimate
    assert await gate.admit(big, needs, exclusive=True) == {}        # empty host: all of it is the run's
    server.resident = {"fake-embed": 0.3, "big": 41.0}
    assert await gate.admit(big, needs, exclusive=True) == server.resident   # only its own models there
    server.resident = {"someone-elses:27b": 17.0}
    with pytest.raises(NoRoom) as waiting:
        await gate.admit(big, needs, exclusive=True)
    assert "needs the whole host" in waiting.value.detail and "someone-elses:27b" in waiting.value.detail
    assert server.calls == []                             # nothing was asked, so nothing was evicted
    # not exclusive, the same request is judged by room alone (and does not fit)
    server.resident = {}
    with pytest.raises(NoRoom):
        await gate.admit(big, needs)


async def test_every_ollama_request_carries_keep_alive_from_the_lineup():
    server = FakeModelServer({"a": FACTS, "b": FACTS})
    client = ModelClient(transport=server.transport)
    assert client.keep_alive == "2m"                     # the default
    client.keep_alive = "45s"
    # parallel, so no contributor is unloaded (keep_alive 0) between answers
    result = await Quorum(client, ReasonConfig(contributors_one_at_a_time=False), lineup()).run(
        "q?", "", [model("a"), model("b")], model("a"))
    assert result.synthesis_method == "model" and result.similarity_method == "embedding"
    roles = {role for role, _ in server.calls}
    assert roles == {"contributor", "embed", "claims", "judge", "synthesis"}
    assert len(server.keep_alives) == len(server.calls) and set(server.keep_alives) == {"45s"}
