"""reason over a pool of model servers: each model runs on the best healthy endpoint
that has it, is fitted against that endpoint's cards, and falls back when that endpoint
is down. A one-endpoint configuration behaves as it always did."""

import logging

import httpx

from tectum_reason import planner
from tectum_reason.config import Lineup, ReasonConfig
from tectum_reason.directory import ModelDirectory
from tectum_reason.llm import ModelClient, ModelInfo

KW = dict(overhead=1.2, unknown_gb=8.0)


class Hosts:
    """Ollama servers by host name, each {model: GB}."""

    def __init__(self, **hosts):
        self.hosts = hosts
        self.down: set[str] = set()

    def __call__(self, request: httpx.Request) -> httpx.Response:
        host = request.url.host
        if host in self.down:
            raise httpx.ConnectError("off")
        if request.url.path == "/api/version":
            return httpx.Response(200, json={"version": "0.40.0"})
        if request.url.path == "/api/tags":
            return httpx.Response(200, json={"models": [
                {"name": n, "size": int(gb * 1e9), "details": {"family": n.split(":")[0]}}
                for n, gb in self.hosts[host].items()]})
        return httpx.Response(404)


class Clock:
    now = 0.0

    def __call__(self):
        return self.now


POOL = {
    "gpu_card_gb": 32, "gpu_total_gb": 32, "max_model_gb": 24,
    "endpoints": [
        {"name": "main", "url": "http://main.test:11434"},
        {"name": "spare", "url": "http://spare.test:11434", "priority": 10,
         "gpu_card_gb": 8, "gpu_total_gb": 8},
    ],
}


def directory(hosts, models=POOL, clock=None, **cfg):
    config = ReasonConfig(models=models, **cfg)
    client = ModelClient(transport=httpx.MockTransport(hosts))
    return ModelDirectory(None, lambda: config, client, clock=clock or Clock())


def both():
    return Hosts(**{"main.test": {"llama3.1:8b": 4.9, "gemma4:31b": 19.9, "qwen3.5:27b": 17.0},
                    "spare.test": {"llama3.1:8b": 4.9, "qwen3.5:9b": 6.6, "qwen3.5:27b": 17.0}})


async def test_the_picker_shows_where_each_model_runs_and_fits_it_on_that_hosts_card():
    d = directory(both())
    picker = await d.picker(force=True)
    rows = {r["model"]: r for r in picker["models"]}
    assert rows["llama3.1:8b"]["endpoint"] == "spare"                 # priority 10 first
    assert rows["llama3.1:8b"]["endpoints"] == ["spare", "main"]
    assert rows["qwen3.5:9b"]["endpoint"] == "spare" and rows["qwen3.5:9b"]["gpu_card_gb"] == 8
    assert rows["qwen3.5:9b"]["fits_one_gpu"] is True                 # 7.9 GB on an 8 GB card
    # 17 GB does not fit spare's 8 GB card: it runs on main, against main's 32 GB card
    assert rows["qwen3.5:27b"]["endpoint"] == "main" and rows["qwen3.5:27b"]["fits_one_gpu"] is True
    assert rows["gemma4:31b"]["endpoint"] == "main" and rows["gemma4:31b"]["gpu_card_gb"] == 32
    assert all(r["fallback_from"] is None for r in picker["models"])
    assert [(e["name"], e["healthy"]) for e in picker["endpoints"]] == [("spare", True), ("main", True)]


async def test_defaults_fit_each_model_against_its_own_endpoint():
    hosts = Hosts(**{"main.test": {}, "spare.test": {"qwen3.5:27b": 17.0, "llama3.1:8b": 4.9}})
    d = directory(hosts)
    found = await d.defaults(force=True)
    assert found.contributors == ["llama3.1:8b"]          # 27b needs 20 GB: not on an 8 GB card
    assert any("more than one 8 GB card" in why for why in found.reasons)


async def test_a_down_preferred_endpoint_sends_its_models_to_the_next_and_says_so(caplog):
    hosts, clock = both(), Clock()
    d = directory(hosts, clock=clock)
    await d.picker(force=True)
    hosts.down.add("spare.test")
    clock.now += 120
    caplog.set_level(logging.WARNING, logger="tectum.modelpool")
    picker = await d.picker(force=True)
    rows = {r["model"]: r for r in picker["models"]}
    assert rows["llama3.1:8b"]["endpoint"] == "main" and rows["llama3.1:8b"]["fallback_from"] == "spare"
    assert "qwen3.5:9b" not in rows                       # only the down endpoint had it
    assert "llama3.1:8b runs on main: spare is down" in picker["notes"]
    assert any(p.startswith("endpoint spare:") for p in picker["problems"])
    # 27b was on main already (it never fitted spare's card): no fallback for it
    assert rows["qwen3.5:27b"]["fallback_from"] is None
    assert {r.model for r in caplog.records if "fallback endpoint" in r.getMessage()} == {"llama3.1:8b"}
    endpoints = {e["name"]: e for e in picker["endpoints"]}
    assert endpoints["spare"]["healthy"] is False and endpoints["main"]["healthy"] is True


async def test_one_endpoint_still_works_unchanged():
    single = {"endpoints": [{"name": "local", "kind": "ollama", "url": "http://main.test:11434"}],
              "gpu_card_gb": 32}
    d = directory(Hosts(**{"main.test": {"llama3.1:8b": 4.9}}), models=single)
    available, problems = await d.available()
    assert [(m.name, m.endpoint) for m in available] == [("llama3.1:8b", "local")] and problems == []
    line = await d.lineup()
    assert line.gpu_card_for("local") == 32 and line.arbiter_endpoints is None


def test_endpoint_cards_and_the_arbiters_endpoint_come_from_the_entries():
    line = Lineup.from_sections({**POOL, "endpoints": [
        {**POOL["endpoints"][0], "arbiter": True}, POOL["endpoints"][1],
        {"name": "rack", "url": "http://rack.test", "gpu_total_gb": 48}]}, {})
    assert [e["name"] for e in line.endpoints] == ["spare", "main", "rack"]   # best first
    assert line.gpu_card_for("spare") == 8 and line.gpu_card_for("main") == 32
    assert line.gpu_card_for("rack") == 48 and line.gpu_card_for(None) == 32
    assert line.arbiter_endpoints == {"main"}


def test_a_named_endpoint_model_still_picks_that_copy():
    routed = ModelInfo(name="llama3.1:8b", endpoint="spare", kind="ollama", url="http://spare.test",
                       size_gb=4.9)
    other = ModelInfo(name="llama3.1:8b", endpoint="main", kind="ollama", url="http://main.test",
                      size_gb=4.9)
    choice = planner.choose([routed, other], contributors=["main/llama3.1:8b", "llama3.1:8b"],
                            synthesis="llama3.1:8b", max_model_gb=24, **KW)
    assert [m.endpoint for m in choice.contributors] == ["main", "spare"]
