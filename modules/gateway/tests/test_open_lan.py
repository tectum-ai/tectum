"""The gateway on an open LAN, and its edge listener (docs/LAN.md).

Open LAN: anyone on the LAN listener may use every target with no key and no
enrolment, and a caller nobody has heard of (no headers at all) gets the same
answers, the same limits and the same tools as a labelled one. Keys still work for
whoever sends one. The edge listener requires a Cloudflare Access assertion for
everything, and the LAN listener refuses anything that came through Cloudflare.
"""

import json
import time

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from helpers_gateway import GATEWAY_KEY, INIT, MASTER, MCP_HEADERS, SCOPED, Session, make_echo_module, rpc
from test_gateway_e2e import running

OPEN = {"TECTUM_LAN": "open"}
TEAM = "team.example"
ACCESS = {"TECTUM_GATEWAY__ACCESS": json.dumps({
    "team_domain": TEAM, "audience": "app-aud", "allowed_identities": ["me@example.com"]})}
KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
FORGED = rsa.generate_private_key(public_exponent=65537, key_size=2048)
CF_HEADERS = [{"Cf-Access-Jwt-Assertion": "x.y.z"}, {"Cf-Connecting-Ip": "203.0.113.7"},
              {"CF-Ray": "8a1b2c3d4e5f-LHR"}]
NOBODY: dict = {}                                   # a brand-new app: no headers at all
LABELLED = {"X-Tectum-Caller": "claude-code"}


def assertion(key=KEY, email="me@example.com"):
    now = int(time.time())
    return jwt.encode({"iss": f"https://{TEAM}", "aud": ["app-aud"], "iat": now, "exp": now + 300,
                       "email": email}, key, algorithm="RS256", headers={"kid": "k1"})


def jwks(request):
    jwk = jwt.algorithms.RSAAlgorithm.to_jwk(KEY.public_key(), as_dict=True)
    return httpx.Response(200, json={"keys": [{**jwk, "kid": "k1", "alg": "RS256"}]})


@pytest.fixture
def edge_router(router):
    router.routes[TEAM] = httpx.MockTransport(jwks)
    return router


async def lan_session(http, headers):
    s = Session(http, headers)
    await s.start()
    return s


# -- no key, no enrolment ------------------------------------------------------------------


async def test_an_unknown_caller_with_no_headers_gets_exactly_what_a_labelled_one_gets(make_gateway, core):
    core.add_module("echo", tools=("echo", "add", "fail", "whoami"))
    async with running(make_gateway(OPEN)) as (gw, http):
        await gw.tick()
        answers = []
        for headers in (NOBODY, LABELLED, MASTER):
            s = await lan_session(http, headers)
            answers.append((await s.tools(), await s.call("echo__add", {"a": 2, "b": 3}),
                            await s.call("echo__fail"), await s.call("echo__echo", {"text": "hi"})))
        assert answers[0] == answers[1] == answers[2]
        assert answers[0][1]["structuredContent"] == {"sum": 5}
        # a plain request with no MCP session headers at all is not refused either
        bare = await http.post("/mcp", json=INIT, headers=MCP_HEADERS)
        assert bare.status_code == 200 and "mcp-session-id" in bare.headers


async def test_a_wrong_or_stale_key_is_not_refused_on_an_open_lan(make_gateway, core):
    core.add_module("echo", tools=("echo",))
    async with running(make_gateway(OPEN)) as (gw, http):
        await gw.tick()
        for headers in ({"Authorization": "Bearer stale-key-from-last-year-0000000000"},
                        {"Authorization": "Basic dXNlcjpwYXNz"}, {"X-Tectum-Caller": "bad name with spaces"}):
            s = await lan_session(http, headers)
            assert "echo__echo" in await s.tools()


async def test_a_scoped_key_still_works_for_whoever_sends_one(make_gateway, core, router):
    router.routes["other.test"] = httpx.ASGITransport(
        app=make_echo_module("other", secret="other-module-secret-0123456789abcdef"))
    core.add_module("echo", tools=("echo",))
    core.add_module("other", tools=("echo",))
    core.config = {"keys": [{"label": "reader", "key_env": "READER_KEY", "namespaces": ["other"]}]}
    async with running(make_gateway(OPEN)) as (gw, http):
        gw.rt.config.apply_core(core.config)
        await gw.tick()
        assert {t.split("__")[0] for t in await (await lan_session(http, NOBODY)).tools()} == {"echo", "other"}
        assert {t.split("__")[0] for t in await (await lan_session(http, SCOPED)).tools()} == {"other"}


async def test_lan_calls_are_logged_by_label_or_source_address(make_gateway, core):
    core.add_module("echo", tools=("echo",))
    async with running(make_gateway(OPEN)) as (gw, http):
        await gw.tick()
        for headers in (NOBODY, LABELLED):
            await (await lan_session(http, headers)).call("echo__echo", {"text": "x"})
        await gw.calls.flush_once()
    callers = [e["caller"] for e in core.calls]
    assert callers == ["lan@127.0.0.1", "lan:claude-code"]


async def test_unlabelled_callers_are_not_rate_limited_harder(make_gateway, core):
    core.add_module("echo", tools=("echo",))
    environ = {**OPEN, "TECTUM_GATEWAY__RATE_LIMIT_RPM": "3"}
    async with running(make_gateway(environ)) as (gw, http):
        await gw.tick()
        allowed = {}
        for name, headers in (("nobody", NOBODY), ("labelled", LABELLED)):
            s = await lan_session(http, headers)
            results = [await s.call("echo__echo", {"text": "x"}) for _ in range(5)]
            allowed[name] = sum(not r["isError"] for r in results)
    assert allowed["nobody"] == allowed["labelled"] == 3


async def test_status_tools_and_metrics_answer_lan_callers(make_gateway, core):
    async with running(make_gateway(OPEN)) as (gw, http):
        for path in ("/status", "/tools", "/metrics"):
            assert (await http.get(path)).status_code == 200, path
        status = (await http.get("/status")).json()
        assert status["auth"]["lan"] == "open"
        assert GATEWAY_KEY not in json.dumps(status)


async def test_keyed_mode_still_asks_for_a_key(make_gateway, core):
    async with running(make_gateway()) as (gw, http):
        assert (await http.post("/mcp", json=INIT, headers=MCP_HEADERS)).status_code == 401
        assert (await http.get("/status")).status_code == 401


# -- the LAN listener refuses anything that came through Cloudflare -------------------------


@pytest.mark.parametrize("mode", [OPEN, {}])
@pytest.mark.parametrize("cf", CF_HEADERS)
async def test_the_lan_listener_refuses_cloudflare_headers_in_either_mode(make_gateway, mode, cf):
    async with running(make_gateway({**mode, **ACCESS})) as (gw, http):
        for method, path in (("POST", "/mcp"), ("GET", "/health"), ("GET", "/status")):
            resp = await http.request(method, path, json=INIT if method == "POST" else None,
                                      headers={**MCP_HEADERS, **MASTER, **cf})
            assert resp.status_code == 421, (path, cf)
            assert resp.json()["error"] == "edge_request_on_lan_listener"
            assert GATEWAY_KEY not in resp.text


# -- the edge listener: Cloudflare Access, always --------------------------------------------


async def edge_client(app):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app.state.edge_app), base_url="http://edge")


@pytest.mark.parametrize("mode", [OPEN, {}])
async def test_the_edge_requires_a_valid_access_assertion_for_everything(make_gateway, core, edge_router, mode):
    core.add_module("echo", tools=("echo",))
    app = make_gateway({**mode, **ACCESS})
    async with running(app) as (gw, http):
        await gw.tick()
        async with await edge_client(app) as edge:
            refused = [NOBODY, LABELLED, MASTER, SCOPED,
                       {"Cf-Access-Jwt-Assertion": assertion(key=FORGED)},
                       {"Cf-Access-Jwt-Assertion": assertion(email="stranger@example.com")},
                       {"Cf-Access-Jwt-Assertion": "not-a-jwt"}]
            for headers in refused:
                resp = await edge.post("/mcp", json=INIT, headers={**MCP_HEADERS, **headers})
                assert resp.status_code == 401, headers
                assert "mcp-session-id" not in resp.headers and GATEWAY_KEY not in resp.text
                for path in ("/health", "/status", "/tools", "/metrics", "/anything"):
                    assert (await edge.get(path, headers=headers)).status_code == 401, path
            good = {"Cf-Access-Jwt-Assertion": assertion(), "Cf-Ray": "8a1b-LHR"}
            s = Session(edge, good)
            await s.start()
            assert "echo__echo" in await s.tools()
            assert (await s.call("echo__echo", {"text": "far"}))["content"][0]["text"] == "far"
            # only /mcp exists on the edge, even for an allowed identity
            assert (await edge.get("/status", headers=good)).status_code == 404
        await gw.calls.flush_once()
    assert core.calls[-1]["caller"] == "access:me@example.com"


async def test_the_edge_refuses_everything_without_access_configured(make_gateway, core):
    app = make_gateway(OPEN)
    async with running(app) as (gw, http):
        async with await edge_client(app) as edge:
            for headers in (NOBODY, MASTER, {"Cf-Access-Jwt-Assertion": assertion()}):
                resp = await edge.post("/mcp", json=rpc("tools/list"), headers={**MCP_HEADERS, **headers})
                assert resp.status_code == 401 and "not configured" in resp.text
        assert (await http.get("/status")).json()["auth"]["edge"] == "refusing everything"
