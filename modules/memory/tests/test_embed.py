import json

import httpx
import pytest
from tectum_common import MissingSetting

from tectum_memory.config import MemoryConfig, load_env
from tectum_memory.embed import Embedder, to_literal
from tectum_memory.manifest import build_manifest
from tectum_memory.testing import EMBED_ON, FakeEmbedServer, fake_vector, make_config, with_tags


def test_boot_fails_naming_the_missing_variable():
    with pytest.raises(MissingSetting, match="TECTUM_MODULE_SECRET"):
        load_env({})
    with pytest.raises(RuntimeError, match="hit_threshold"):
        load_env({"TECTUM_MODULE_SECRET": "module-sec-s7" * 4, "TECTUM_MEMORY__HIT_THRESHOLD": "7"})
    env = load_env({"TECTUM_MODULE_SECRET": "module-sec-s7" * 4})
    assert env.port == 4740 and "sss" not in repr(env)


def test_ttl_by_intent_and_manifest():
    cfg = MemoryConfig()
    assert (cfg.ttl_for("direct"), cfg.ttl_for("reference"), cfg.ttl_for("news")) == (365, 30, 1)
    assert cfg.ttl_for("logs") == 0 and cfg.ttl_for("something-new") == 7
    assert cfg.hit_threshold == 0.90
    view = make_config(TECTUM_MEMORY__TTL_DAYS='{"news": 2}', TECTUM_MEMORY__HIT_THRESHOLD="0.9")
    assert view().ttl_for("news") == 2 and view().ttl_for("reference") == 30
    assert view().hit_threshold == 0.9
    view.source.apply_core({"hit_threshold": "high"})
    assert view().hit_threshold == 0.9  # env still wins; and a bad core value changes nothing
    manifest = build_manifest().to_dict()
    assert manifest["name"] == "memory" and manifest["port"] == 4740
    assert manifest["schema"] == "tectum_memory"
    assert manifest["tools"] == ["memory_store", "memory_recall", "memory_forget"]


async def test_no_endpoint_configured_means_no_calls_and_none():
    def explode(request):
        raise AssertionError("nothing may be sent")

    embedder = Embedder(make_config(), transport=httpx.MockTransport(explode))
    assert await embedder.embed("anything") is None
    assert embedder.state == "unconfigured" and not embedder.available()


async def test_ollama_embed_and_fallback_to_the_older_route():
    server = FakeEmbedServer()
    embedder = Embedder(make_config(**EMBED_ON), transport=server.transport)
    vector, model = await embedder.embed("speed of light")
    assert model == "fake-embed" and vector == fake_vector("speed of light")
    assert embedder.state == "ok" and to_literal([1.0, 0.5]).startswith("[1,0.5")

    paths = []

    def old_server(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        if request.url.path == "/api/embed":
            return httpx.Response(404)
        assert json.loads(request.content) == {"model": "fake-embed", "prompt": "hi", "keep_alive": "2m"}
        return httpx.Response(200, json={"embedding": [0.1, 0.2]})

    embedder = Embedder(make_config(**EMBED_ON), transport=httpx.MockTransport(with_tags(old_server)))
    assert (await embedder.embed("hi"))[0] == [0.1, 0.2]
    assert paths == ["/api/embed", "/api/embeddings"]


async def test_openai_kind_and_api_key():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.update(path=request.url.path, auth=request.headers.get("authorization"))
        return httpx.Response(200, json={"data": [{"embedding": [1, 0, 0]}]})

    cfg = make_config(**{**EMBED_ON, "TECTUM_MEMORY__EMBED__ENDPOINT":
                         '{"name": "big", "kind": "openai", "url": "http://embed.test/v1"}'})
    embedder = Embedder(cfg, transport=httpx.MockTransport(handler), api_key="k")
    assert (await embedder.embed("x")) == ([1.0, 0.0, 0.0], "fake-embed")
    assert seen == {"path": "/v1/embeddings", "auth": "Bearer k"}


@pytest.mark.parametrize("reply", ["down", "500", "empty", "zeros", "nan", "garbage"])
async def test_failures_return_none_and_start_a_cooldown(reply):
    calls = []

    def handler(request):
        calls.append(1)
        if reply == "down":
            raise httpx.ConnectError("host is off")
        if reply == "500":
            return httpx.Response(500)
        body = {"empty": {"embeddings": [[]]}, "zeros": {"embeddings": [[0, 0]]},
                "nan": {"embeddings": [[float("inf"), 1]]}, "garbage": {"nope": 1}}[reply]
        return httpx.Response(200, content=json.dumps(body).replace("Infinity", "1e999"))

    now = [0.0]
    transport = httpx.MockTransport(handler if reply == "down" else with_tags(handler))
    embedder = Embedder(make_config(**EMBED_ON), transport=transport, clock=lambda: now[0])
    assert await embedder.embed("q") is None and embedder.state == "unreachable"
    assert await embedder.embed("q") is None and len(calls) == 1  # cooling down: no second call
    assert not embedder.available()
    now[0] = 31.0
    assert embedder.available()
    await embedder.embed("q")
    assert len(calls) == 2


def test_embed_endpoint_is_a_named_endpoint_resolved_by_core():
    view = make_config()
    assert view().embed.target() is None
    # As core serves memory: {embed: {endpoint: local, model: ...}} with the name resolved.
    view.source.apply_core({"embed": {"model": "nomic-embed-text", "endpoint": {
        "name": "local", "kind": "ollama", "url": "http://gpu:11434/"}}})
    assert view().embed.target() == ("ollama", "http://gpu:11434", "nomic-embed-text")
    embedder = Embedder(view)
    assert embedder.model == "nomic-embed-text" and embedder.available()
    # A name core could not resolve stays a string: the model is simply off.
    view.source.apply_core({"embed": {"endpoint": "ghost", "model": "m"}})
    assert view().embed.target() is None and not embedder.available()
    assert embedder.state == "unconfigured"
    for bad in ({"endpoint": {"kind": "weird", "url": "u"}, "model": "m"},
                {"endpoint": {"kind": "ollama", "url": ""}, "model": "m"},
                {"endpoint": {"kind": "ollama", "url": "http://x"}}):
        view.source.apply_core({"embed": bad})
        assert view().embed.target() is None


# -- task prefixes -------------------------------------------------------------------------

NOMIC = {**EMBED_ON, "TECTUM_MEMORY__EMBED__MODEL": "nomic-embed-text"}


async def test_nomic_gets_search_prefixes_by_default_and_other_models_get_none():
    server = FakeEmbedServer()
    nomic = Embedder(make_config(**NOMIC), transport=server.transport)
    _, tag = await nomic.embed("speed of light", role="stored")
    await nomic.embed("how fast is light", role="query")
    await nomic.embed("no role given")                       # looking something up is the default
    await nomic.embed("a passage", role="document")
    # stored and looked-up text are both questions: both get the query prefix
    assert server.calls == ["search_query: speed of light", "search_query: how fast is light",
                            "search_query: no role given", "search_document: a passage"]
    assert tag == nomic.label == "nomic-embed-text|search_query:" and nomic.model == "nomic-embed-text"
    asymmetric = Embedder(make_config(**NOMIC, TECTUM_MEMORY__EMBED__STORED_AS="document"),
                          transport=server.transport)
    _, tag = await asymmetric.embed("speed of light", role="stored")
    assert server.calls[-1] == "search_document: speed of light"
    assert tag == asymmetric.label == "nomic-embed-text|search_document:"

    plain_server = FakeEmbedServer()
    plain = Embedder(make_config(**EMBED_ON), transport=plain_server.transport)
    _, tag = await plain.embed("speed of light", role="document")
    assert plain_server.calls == ["speed of light"] and tag == plain.label == "fake-embed"


@pytest.mark.parametrize("model,expected", [
    ("nomic-embed-text", "search_query: "), ("nomic-embed-text:latest", "search_query: "),
    ("nomic-embed-text:v1.5", "search_query: "), ("nomic-embed-text-v2-moe", "search_query: "),
    ("mxbai-embed-large", ""), ("all-minilm:l6", ""), ("", ""),
])
def test_prefix_lookup_ignores_the_tag(model, expected):
    cfg = make_config(**{**EMBED_ON, "TECTUM_MEMORY__EMBED__MODEL": model})().embed
    assert cfg.prefix_for("query") == expected


def test_prefix_map_is_configurable_per_model_and_changes_the_tag():
    custom = {"mxbai-embed-large": {"query": "Represent this sentence for searching relevant passages: "},
              "nomic-embed-text": {"query": "Q: ", "document": "D: "},
              "nomic-embed-text-v2": {"query": "search_query: ", "document": "search_document: "}}
    def cfg(model):
        return make_config(**{**EMBED_ON, "TECTUM_MEMORY__EMBED__MODEL": model,
                              "TECTUM_MEMORY__EMBED__PREFIXES": json.dumps(custom)})().embed
    mxbai = cfg("mxbai-embed-large:335m")
    assert mxbai.prefix_for("query").startswith("Represent this") and mxbai.prefix_for("document") == ""
    # the tag names the prefix the stored text gets: the query prefix by default
    assert mxbai.label() == "mxbai-embed-large:335m|Represent this sentence for searching relevant passages:"
    assert mxbai.model_copy(update={"stored_as": "document"}).label() == "mxbai-embed-large:335m"
    assert cfg("nomic-embed-text").label() == "nomic-embed-text|Q:"
    assert cfg("nomic-embed-text").model_copy(update={"stored_as": "document"}).label() == "nomic-embed-text|D:"
    assert cfg("nomic-embed-text-v2-moe").prefix_for("document") == "search_document: "   # longest key wins
    # config layers merge, so a default is switched off by blanking it, not by omitting it
    off = make_config(**{**NOMIC, "TECTUM_MEMORY__EMBED__PREFIXES":
                         '{"nomic-embed-text": {"query": "", "document": ""}}'})().embed
    assert off.prefix_for("query") == "" and off.label() == "nomic-embed-text"


async def test_prefix_counts_towards_the_length_cap():
    server = FakeEmbedServer()
    await Embedder(make_config(**NOMIC), transport=server.transport).embed("x" * 9000, role="document")
    assert len(server.calls[0]) == 8000 and server.calls[0].startswith("search_document: xxx")


# ── a shared model host: named model only, size cap, keep_alive ──────────────────────────


def endpoint_env(**policy):
    """memory.embed.endpoint as core serves it: the endpoint with the host's rules attached."""
    endpoint = {"name": "local", "kind": "ollama", "url": "http://embed.test:11434", **policy}
    return {**EMBED_ON, "TECTUM_MEMORY__EMBED__ENDPOINT": json.dumps(endpoint)}


async def test_embedding_model_over_the_size_cap_is_refused_and_never_asked():
    server = FakeEmbedServer(sizes={"fake-embed": 20.0})        # over the default cap of 16 GB
    embedder = Embedder(make_config(**EMBED_ON), transport=server.transport)
    assert await embedder.embed("q") is None
    assert embedder.state == "refused" and server.calls == []   # /api/tags was read; no embed sent
    assert "fake-embed is 20 GB, over models.max_model_gb (16)" in embedder.refused
    assert "allow_large: true" in embedder.refused
    await embedder.embed("q")
    assert server.tags_calls == 1 and server.calls == []        # the size is remembered

    # the cap comes with the endpoint core resolved; a lower one refuses a smaller model
    server = FakeEmbedServer(sizes={"fake-embed": 2.0})
    embedder = Embedder(make_config(**endpoint_env(max_model_gb=1)), transport=server.transport)
    assert await embedder.embed("q") is None and embedder.state == "refused"
    assert "over models.max_model_gb (1)" in embedder.refused

    # allow_large on memory.embed lets the named model through
    server = FakeEmbedServer(sizes={"fake-embed": 20.0})
    embedder = Embedder(make_config(**EMBED_ON, TECTUM_MEMORY__EMBED__ALLOW_LARGE="true"),
                        transport=server.transport)
    assert await embedder.embed("q") is not None and embedder.state == "ok" and embedder.refused is None


async def test_every_embed_request_carries_keep_alive_from_the_models_section():
    server = FakeEmbedServer()
    embedder = Embedder(make_config(**EMBED_ON), transport=server.transport)
    await embedder.embed("one")
    assert server.keep_alives == ["2m"]                          # the default
    server = FakeEmbedServer()
    embedder = Embedder(make_config(**endpoint_env(keep_alive="30s")), transport=server.transport)
    await embedder.embed("one")
    await embedder.embed("two", role="document")
    assert server.keep_alives == ["30s", "30s"]
    # "keep forever" is not accepted from configuration
    server = FakeEmbedServer()
    embedder = Embedder(make_config(**endpoint_env(keep_alive=-1)), transport=server.transport)
    await embedder.embed("one")
    assert server.keep_alives == ["2m"]


async def test_only_the_named_embedding_model_is_ever_requested():
    asked = []

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append(json.loads(request.content)["model"])
        return httpx.Response(200, json={"embeddings": [[0.1, 0.2]]})

    # The server has other, larger models installed; none of them is touched.
    transport = httpx.MockTransport(with_tags(handler, {"fake-embed": 0.3, "huge:70b": 42.0, "other-embed": 0.5}))
    embedder = Embedder(make_config(**EMBED_ON), transport=transport)
    assert await embedder.embed("q") is not None and asked == ["fake-embed"]
    # no model named: nothing is picked from what is installed, and nothing is sent
    unnamed = Embedder(make_config(**{**EMBED_ON, "TECTUM_MEMORY__EMBED__MODEL": ""}), transport=transport)
    assert await unnamed.embed("q") is None and unnamed.state == "unconfigured" and asked == ["fake-embed"]


# ── the model host is in use: wait your turn, and say why ────────────────────────────────


class FakeKeeper:
    """Stands in for tectum_common.arbiter.LeaseKeeper: `turn` is what ensure() answers."""

    def __init__(self, turn):
        self.turn, self.asked = turn, []

    async def ensure(self, model, vram_gb):
        self.asked.append((model, vram_gb))
        return self.turn


async def test_when_the_arbiter_says_busy_no_model_is_loaded_and_the_reason_is_kept():
    from tectum_common.arbiter import Busy

    server = FakeEmbedServer()
    busy = Busy(holder="comfyui", purpose="image generation (ComfyUI): 1 running", eta_s=120, position=1)
    keeper = FakeKeeper(busy)
    embedder = Embedder(make_config(**EMBED_ON), transport=server.transport, keeper=keeper)
    assert await embedder.embed("q") is None
    assert embedder.state == "busy" and embedder.busy is busy and server.calls == []
    assert keeper.asked == [("fake-embed", 0.36)]          # 0.3 GB file, with overhead
    keeper.turn = True                                     # its turn: the call goes out
    assert await embedder.embed("q") is not None and embedder.state == "ok" and embedder.busy is None


async def test_without_an_arbiter_api_ps_is_read_and_a_load_that_would_not_fit_is_not_made():
    asked, resident = [], {"models": [{"name": "theirs:70b", "size_vram": 43_900_000_000}]}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/ps":
            return httpx.Response(200, json=resident)
        asked.append(json.loads(request.content)["model"])
        return httpx.Response(200, json={"embeddings": [[0.1, 0.2]]})

    transport = httpx.MockTransport(with_tags(handler, {"fake-embed": 0.3}))
    # core sends the host's size with the endpoint; the keeper found no arbiter (None)
    embedder = Embedder(make_config(**endpoint_env(gpu_total_gb=44)), transport=transport,
                        keeper=FakeKeeper(None))
    assert await embedder.embed("q") is None and embedder.state == "busy" and asked == []
    assert "theirs:70b" in embedder.busy.purpose
    resident["models"] = [{"name": "theirs:9b", "size_vram": 6_000_000_000}]      # room now
    assert await embedder.embed("q") is not None and asked == ["fake-embed"]
    resident["models"] = [{"name": "theirs:70b", "size_vram": 43_900_000_000},
                          {"name": "fake-embed", "size_vram": 300_000_000}]
    assert await embedder.embed("q") is not None           # already resident: free to use
    # no host size known and no keeper at all: nothing to compare with, the call goes out
    plain = Embedder(make_config(**EMBED_ON), transport=transport)
    assert await plain.embed("q") is not None


# ── a pool of model servers ─────────────────────────────────────────────────────────────


class PoolServers:
    """Ollama servers by host name; each lists the models it has and embeds with them."""

    def __init__(self, **hosts):
        self.hosts = hosts                       # host -> {model: GB}
        self.down: set[str] = set()
        self.embedded: list[str] = []            # host of every embed call
        self.ps: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        host, path = request.url.host, request.url.path
        if host in self.down:
            raise httpx.ConnectError("off")
        if path == "/api/version":
            return httpx.Response(200, json={"version": "0.40.0"})
        if path == "/api/tags":
            return httpx.Response(200, json={"models": [
                {"name": n, "size": int(gb * 1e9)} for n, gb in self.hosts[host].items()]})
        if path == "/api/ps":
            self.ps.append(host)
            return httpx.Response(200, json={"models": []})
        self.embedded.append(host)
        return httpx.Response(200, json={"embeddings": [fake_vector("x")]})


POOL_MODELS = {"endpoints": [
    {"name": "main", "kind": "ollama", "url": "http://main.test:11434", "arbiter": True,
     "gpu_total_gb": 32},
    {"name": "spare", "kind": "ollama", "url": "http://spare.test:11434", "priority": 10,
     "gpu_total_gb": 8},
]}


def pool_embedder(servers, models=POOL_MODELS, keeper=None, clock=None):
    async def section():
        return models
    cfg = make_config(**EMBED_ON)                 # memory.embed.endpoint: used when the pool is not
    return Embedder(cfg, transport=httpx.MockTransport(servers), keeper=keeper, models=section,
                    **({"clock": clock} if clock else {}))


async def test_embeddings_go_to_the_best_healthy_server_that_has_the_model_and_fall_back():
    servers = PoolServers(**{"main.test": {"fake-embed": 0.3}, "spare.test": {"fake-embed": 0.3}})
    now = [0.0]
    keeper = FakeKeeper(True)
    embedder = pool_embedder(servers, keeper=keeper, clock=lambda: now[0])
    assert await embedder.embed("q") is not None
    assert servers.embedded == ["spare.test"] and embedder.routed_to == "spare"
    # spare is not the arbiter's host: no lease, its own /api/ps decides
    assert keeper.asked == [] and servers.ps == ["spare.test"]

    servers.down.add("spare.test")
    now[0] += 120
    assert await embedder.embed("q") is not None
    assert servers.embedded[-1] == "main.test" and embedder.routed_to == "main"
    assert keeper.asked == [("fake-embed", 0.36)]          # main is the arbiter's: a lease


async def test_a_model_only_one_server_has_goes_there_whatever_the_priority():
    servers = PoolServers(**{"main.test": {"fake-embed": 0.3}, "spare.test": {"other": 4}})
    embedder = pool_embedder(servers)
    assert await embedder.embed("q") is not None and servers.embedded == ["main.test"]


async def test_without_the_pool_the_configured_endpoint_is_used_as_before():
    servers = PoolServers(**{"embed.test": {"fake-embed": 0.3}})
    embedder = pool_embedder(servers, models={})
    assert await embedder.embed("q") is not None and servers.embedded == ["embed.test"]


async def test_pin_endpoint_keeps_embeddings_on_the_named_server_whatever_the_pool_prefers():
    # main is named (memory.embed.endpoint) and pinned; spare has the model at a higher
    # priority, which would win without the pin.
    servers = PoolServers(**{"main.test": {"fake-embed": 0.3}, "spare.test": {"fake-embed": 0.3}})
    keeper = FakeKeeper(True)

    async def section():
        return POOL_MODELS

    cfg = make_config(TECTUM_MEMORY__EMBED__ENDPOINT=json.dumps(POOL_MODELS["endpoints"][0]),
                      TECTUM_MEMORY__EMBED__MODEL="fake-embed",
                      TECTUM_MEMORY__EMBED__PIN_ENDPOINT="true")
    embedder = Embedder(cfg, transport=httpx.MockTransport(servers), keeper=keeper, models=section)
    assert await embedder.embed("q") is not None
    assert servers.embedded == ["main.test"] and embedder.routed_to == "main"
    assert keeper.asked == [("fake-embed", 0.36)]       # main is the arbiter's host: a lease
    # Down: no vector, and no other server is loaded in its place.
    servers.down.add("main.test")
    assert await embedder.embed("q") is None and embedder.state == "unreachable"
    assert servers.embedded == ["main.test"]


async def test_pinned_to_a_second_server_it_is_used_without_a_lease():
    servers = PoolServers(**{"main.test": {"fake-embed": 0.3}, "spare.test": {"fake-embed": 0.3}})
    keeper = FakeKeeper(True)
    models = {"endpoints": [{**POOL_MODELS["endpoints"][0], "priority": 20},
                            POOL_MODELS["endpoints"][1]]}

    async def section():
        return models

    cfg = make_config(TECTUM_MEMORY__EMBED__ENDPOINT=json.dumps(POOL_MODELS["endpoints"][1]),
                      TECTUM_MEMORY__EMBED__MODEL="fake-embed",
                      TECTUM_MEMORY__EMBED__PIN_ENDPOINT="true")
    embedder = Embedder(cfg, transport=httpx.MockTransport(servers), keeper=keeper, models=section)
    assert await embedder.embed("q") is not None
    assert servers.embedded == ["spare.test"] and keeper.asked == [] and servers.ps == ["spare.test"]
