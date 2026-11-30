"""The model pool: priority order, health, cached lists, fallback, fitting, and the
arbiter's endpoint. Mocked servers only."""

import logging

import httpx
import pytest

from tectum_common.modelpool import (HttpProbe, ModelPool, PoolEndpoint, arbiter_endpoints,
                                     managed_by_arbiter, pool_endpoints)


class Servers:
    """Ollama servers by host name: what each has, whether it is up, what was asked."""

    def __init__(self, **models):
        self.models = {host: dict(m) for host, m in models.items()}   # host -> {name: GB}
        self.down: set[str] = set()
        self.no_version: set[str] = set()
        self.asked: list[tuple[str, str]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        host, path = request.url.host, request.url.path
        self.asked.append((host, path))
        if host in self.down or host not in self.models:
            raise httpx.ConnectError(f"{host} is off")
        if path == "/api/version":
            if host in self.no_version:
                return httpx.Response(404)
            return httpx.Response(200, json={"version": "0.40.0"})
        if path == "/api/tags":
            return httpx.Response(200, json={"models": [
                {"name": n, "size": int(gb * 1e9)} for n, gb in self.models[host].items()]})
        return httpx.Response(404)

    def count(self, host, path):
        return self.asked.count((host, path))


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def make_pool(servers, entries, clock=None, **kw):
    pool = ModelPool(probe=HttpProbe(transport=httpx.MockTransport(servers)), clock=clock or Clock(), **kw)
    pool.configure(pool_endpoints(entries))
    return pool


TWO = [{"name": "big", "url": "http://big.test:11434"},
       {"name": "small", "url": "http://small.test:11434", "priority": 10, "gpu_card_gb": 8}]


# ── the configuration ──

def test_entries_are_ordered_by_priority_then_by_the_list_and_bad_ones_are_left_out():
    eps = pool_endpoints([
        {"name": "a", "url": "http://a.test/"},
        {"name": "b", "url": "http://b.test", "priority": 5},
        {"name": "c", "url": "http://c.test", "kind": "something-else"},
        {"name": "d"},
        {"name": "a", "url": "http://elsewhere.test"},          # a name twice: the first wins
        {"name": "e", "url": "http://e.test", "priority": "x", "api_key_env": "lower-case"},
        "not an entry",
    ])
    assert [e.name for e in eps] == ["b", "a", "e"]
    assert eps[1].url == "http://a.test" and eps[2].priority == 0 and eps[2].api_key_env is None


def test_one_endpoint_without_any_new_keys_is_the_whole_pool():
    (only,) = pool_endpoints([{"name": "local", "kind": "ollama", "url": "http://m.test:11434"}])
    assert only == PoolEndpoint("local", "ollama", "http://m.test:11434")
    assert only.as_dict() == {"name": "local", "kind": "ollama", "url": "http://m.test:11434",
                              "priority": 0}


def test_the_arbiters_endpoint_is_the_marked_one_and_none_marked_means_all():
    eps = pool_endpoints(TWO)
    assert arbiter_endpoints(eps) is None
    assert managed_by_arbiter("small", None) is True
    marked = pool_endpoints([{**TWO[0], "arbiter": True}, TWO[1]])
    assert arbiter_endpoints(marked) == {"big"}
    assert managed_by_arbiter("small", arbiter_endpoints(marked)) is False


# ── routing ──

async def test_a_model_goes_to_the_highest_priority_healthy_endpoint_that_has_it():
    servers = Servers(**{"big.test": {"llama3.1:8b": 4.9, "gemma4:31b": 19.0},
                         "small.test": {"llama3.1:8b": 4.9}})
    pool = make_pool(servers, TWO)
    await pool.refresh()
    assert pool.route("llama3.1:8b").endpoint.name == "small"       # priority 10 beats 0
    assert pool.route("gemma4:31b").endpoint.name == "big"          # only big has it
    assert pool.route("nowhere:1b") is None
    assert pool.holders("llama3.1:8b") == ["small", "big"]


async def test_a_name_without_a_tag_finds_latest():
    pool = make_pool(Servers(**{"big.test": {"qwen3:latest": 5}}), TWO[:1])
    await pool.refresh()
    assert pool.route("qwen3").item["name"] == "qwen3:latest"


async def test_when_the_preferred_endpoint_goes_down_the_next_one_is_used_with_one_warning(caplog):
    servers = Servers(**{"big.test": {"llama3.1:8b": 4.9}, "small.test": {"llama3.1:8b": 4.9}})
    clock = Clock()
    pool = make_pool(servers, TWO, clock)
    await pool.refresh()
    assert pool.route("llama3.1:8b").fallback is False

    servers.down.add("small.test")
    clock.now += 60
    caplog.set_level(logging.INFO, logger="tectum.modelpool")
    await pool.refresh()
    for _ in range(3):
        route = pool.route("llama3.1:8b")
    assert route.endpoint.name == "big" and route.preferred.name == "small" and route.fallback
    assert route.skipped[0][0] == "small" and "down" in route.skipped[0][1]
    warnings = [r for r in caplog.records if "fallback endpoint" in r.getMessage()]
    assert len(warnings) == 1 and warnings[0].levelno == logging.WARNING
    assert warnings[0].preferred == "small" and warnings[0].endpoint == "big"
    assert [r for r in caplog.records if r.getMessage() == "model endpoint not answering"]

    servers.down.clear()                                  # back: the model goes home again
    clock.now += 60
    await pool.refresh()
    assert pool.route("llama3.1:8b").endpoint.name == "small"


async def test_a_model_only_the_down_endpoint_had_goes_nowhere():
    servers = Servers(**{"big.test": {}, "small.test": {"granite4.1:8b": 5}})
    clock = Clock()
    pool = make_pool(servers, TWO, clock)
    await pool.refresh()
    servers.down.add("small.test")
    clock.now += 60
    await pool.refresh()
    assert pool.route("granite4.1:8b") is None
    assert pool.models(pool.endpoints[0]) == []           # a down endpoint offers nothing


async def test_a_model_that_does_not_fit_the_preferred_hosts_card_goes_to_one_it_fits():
    servers = Servers(**{"big.test": {"qwen3.5:27b": 17.0, "llama3.1:8b": 4.9},
                         "small.test": {"qwen3.5:27b": 17.0, "llama3.1:8b": 4.9}})
    pool = make_pool(servers, TWO)
    await pool.refresh()
    cards = {"small": 8.0, "big": 32.0}

    def fits(ep, item):
        return item["size"] / 1e9 * 1.2 <= cards[ep.name]

    assert pool.route("qwen3.5:27b", fits).endpoint.name == "big"
    assert pool.route("qwen3.5:27b", fits).skipped == (("small", "does not fit its GPU"),)
    assert pool.route("llama3.1:8b", fits).endpoint.name == "small"
    # fitting nowhere: still the best endpoint that has it (the size cap decides elsewhere)
    assert pool.route("qwen3.5:27b", lambda ep, item: False).endpoint.name == "small"


# ── health and the cache ──

async def test_health_is_api_version_and_lists_are_cached_for_their_ttl():
    servers = Servers(**{"big.test": {"m": 1}})
    clock = Clock()
    pool = make_pool(servers, TWO[:1], clock, health_ttl_s=10, tags_ttl_s=60)
    for _ in range(3):
        await pool.refresh()
    assert servers.count("big.test", "/api/version") == 1 and servers.count("big.test", "/api/tags") == 1
    clock.now += 11
    await pool.refresh()
    assert servers.count("big.test", "/api/version") == 2 and servers.count("big.test", "/api/tags") == 1
    clock.now += 60
    await pool.refresh()
    assert servers.count("big.test", "/api/tags") == 2
    await pool.refresh(force=True)
    assert servers.count("big.test", "/api/tags") == 3
    (row,) = pool.status()
    assert row["healthy"] is True and row["version"] == "0.40.0" and row["models"] == 1


async def test_a_server_without_api_version_is_up_when_it_answers_and_lists():
    servers = Servers(**{"big.test": {"m": 1}})
    servers.no_version.add("big.test")
    pool = make_pool(servers, TWO[:1])
    await pool.refresh()
    assert pool.route("m").endpoint.name == "big"


async def test_status_says_why_a_server_is_down():
    servers = Servers(**{"big.test": {"m": 1}})
    servers.down.add("small.test")
    pool = make_pool(servers, TWO)
    await pool.refresh()
    rows = {r["name"]: r for r in pool.status()}
    assert [r["name"] for r in pool.status()] == ["small", "big"]
    assert rows["small"]["healthy"] is False and "ConnectError" in rows["small"]["error"]
    assert rows["small"]["gpu_card_gb"] == 8 and rows["small"]["priority"] == 10
    assert rows["big"]["healthy"] is True


async def test_reconfiguring_keeps_what_is_known_about_unchanged_endpoints():
    servers = Servers(**{"big.test": {"m": 1}, "small.test": {"m": 1}})
    pool = make_pool(servers, TWO)
    await pool.refresh()
    pool.configure(pool_endpoints(TWO[:1]))
    await pool.refresh()
    assert servers.count("big.test", "/api/tags") == 1
    assert [r["name"] for r in pool.status()] == ["big"]


async def test_an_endpoints_own_key_goes_to_it_and_to_no_other():
    seen = {}

    def handler(request):
        seen[request.url.host] = request.headers.get("authorization")
        return httpx.Response(200, json={"version": "x", "models": []})

    probe = HttpProbe(transport=httpx.MockTransport(handler), environ={"POOL_KEY": "k-1"})
    keyed, plain = pool_endpoints([{"name": "a", "url": "http://a.test", "api_key_env": "POOL_KEY"},
                                   {"name": "b", "url": "http://b.test"}])
    await probe.version(keyed)
    await probe.version(plain)
    assert seen == {"a.test": "Bearer k-1", "b.test": None}


@pytest.mark.parametrize("status,healthy", [(401, True), (404, True), (500, False)])
async def test_an_openai_compatible_server_is_up_when_it_answers_at_all(status, healthy):
    probe = HttpProbe(transport=httpx.MockTransport(lambda r: httpx.Response(status)))
    pool = ModelPool(probe=probe, clock=Clock())
    pool.configure(pool_endpoints([{"name": "o", "kind": "openai", "url": "http://o.test/v1"}]))
    await pool.refresh()
    (row,) = pool.status()
    assert row["healthy"] is healthy                   # it answers: up, whatever it said
    assert row["error"] == ("model list: HTTP %d" % status if healthy else "HTTP 500")
    assert pool.usable(pool.endpoints[0]) is False     # but no model is sent where none is listed
