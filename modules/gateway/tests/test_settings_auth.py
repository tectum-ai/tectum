import time

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from tectum_common import tokens
from tectum_gateway.access import JWKS_MIN_REFETCH_S, AccessError, AccessVerifier
from tectum_gateway.auth import AuthFailed, ClientAuth
from tectum_gateway.settings import AccessSettings, parse

MASTER = "master-key-0123456789-0123456789"
SECRET = "gateway-module-secret-0123456789abcdef"
ENV = {"K_READER": "reader-key-0123456789-0123456789", "K_SHORT": "tiny", "HDR": "header-value"}


# -- settings ----------------------------------------------------------------------------


def test_defaults_and_nonsense_values():
    s = parse(None, {})
    assert (s.rate_limit_rpm, s.breaker_threshold, s.breaker_reset_s, s.call_timeout_s) == (120, 3, 30.0, 60.0)
    assert s.keys == () and s.external == () and not s.access.enabled and s.problems == ()
    s = parse({"rate_limit_rpm": -5, "breaker": "x", "call_timeout_s": True, "keys": "no", "external": 7}, {})
    assert s.rate_limit_rpm == 120 and s.call_timeout_s == 60.0 and s.keys == () and s.external == ()
    assert len(s.problems) == 2


def test_scoped_keys_take_their_value_from_the_environment_only():
    s = parse({"keys": [
        {"label": "reader", "key_env": "K_READER", "namespaces": ["fetch", "memory"]},
        {"label": "inline", "key": "pasted-into-yaml-0123456789", "namespaces": ["fetch"]},
        {"label": "unset", "key_env": "K_MISSING", "namespaces": ["fetch"]},
        {"label": "short", "key_env": "K_SHORT", "namespaces": ["fetch"]},
        {"label": "master", "key_env": "K_READER", "namespaces": ["fetch"]},
        {"label": "reader", "key_env": "K_READER", "namespaces": ["fetch"]},
        {"label": "nowhere", "key_env": "K_READER2", "namespaces": []},
        {"label": "dup", "key_env": "K_DUP", "namespaces": ["fetch"]},
    ]}, {**ENV, "K_READER2": "another-key-0123456789-0123456789", "K_DUP": MASTER}, MASTER)
    assert [(k.label, sorted(k.namespaces)) for k in s.keys] == [("reader", ["fetch", "memory"])]
    assert len(s.problems) == 7
    assert not any(v in " ".join(s.problems) for v in (*ENV.values(), "pasted-into-yaml", MASTER))
    assert "reader-key" not in repr(s)


def test_external_entries():
    s = parse({"external": [
        {"name": "peer", "url": "https://peer.test/mcp", "headers_env": {"X-Key": "HDR"}, "timeout_s": 5},
        {"name": "api", "kind": "REST", "url": "http://api.test", "tools": []},
        {"name": "off", "url": "http://x.test", "enabled": False},
        {"name": "Bad-Name", "url": "http://x.test"},
        {"name": "a__b", "url": "http://x.test"},
        {"name": "gateway", "url": "http://x.test"},
        {"name": "peer", "url": "http://again.test"},
        {"name": "ftp", "kind": "ftp"},
        {"name": "nohdr", "url": "http://x.test", "headers_env": {"X-Key": "NOT_SET"}},
        {"name": "inline", "url": "http://x.test", "headers": {"X-Key": "v"}},
        {"name": "pw", "kind": "ssh", "host": "h", "user": "u", "password": "hunter2"},
        {"name": "pwenv", "kind": "ssh", "host": "h", "user": "u", "password_env": "NOT_SET"},
    ]}, ENV)
    assert [(e.name, e.kind) for e in s.external] == [("peer", "mcp"), ("api", "rest")]
    peer = s.external[0]
    assert peer.headers == {"X-Key": "header-value"} and peer.options == {"url": "https://peer.test/mcp", "timeout_s": 5}
    assert len(s.problems) == 9 and "hunter2" not in " ".join(s.problems)
    assert "header-value" not in repr(s)


def test_access_settings():
    s = parse({"access": {"team_domain": "https://Team.Example/", "audience": "aud1",
                          "allowed_identities": ["Me@Example.com"], "namespaces": ["fetch"]}}, {})
    assert s.access.enabled and s.access.issuer == "https://team.example"
    assert s.access.jwks_url == "https://team.example/cdn-cgi/access/certs"
    assert s.access.allowed_identities == {"me@example.com"} and s.access.namespaces == {"fetch"}
    half = parse({"access": {"team_domain": "team.example"}}, {})
    assert not half.access.enabled and half.problems
    empty = parse({"access": {"team_domain": "team.example", "audience": "a"}}, {})
    assert empty.access.enabled and "refused" in empty.problems[0]


# -- Cloudflare Access ---------------------------------------------------------------------

KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
OTHER_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
SETTINGS = AccessSettings("team.example", "app-aud", frozenset({"me@example.com", "svc-token"}))


def jwks(*pairs):
    out = []
    for kid, key in pairs:
        jwk = jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key(), as_dict=True)
        out.append({**jwk, "kid": kid, "alg": "RS256", "use": "sig"})
    return {"keys": out}


def assertion(key=KEY, kid="k1", alg="RS256", **claims):
    now = int(time.time())
    body = {"iss": "https://team.example", "aud": ["app-aud"], "iat": now, "exp": now + 300,
            "email": "Me@Example.com", **claims}
    body = {k: v for k, v in body.items() if v is not None}
    return jwt.encode(body, key, algorithm=alg, headers={"kid": kid} if kid else {})


def verifier(keys=None, settings=SETTINGS):
    state = {"fetches": 0, "now": 0.0, "fail": False, "keys": keys or jwks(("k1", KEY))}

    async def fetch():
        state["fetches"] += 1
        if state["fail"]:
            raise ConnectionError("no route")
        return state["keys"]

    return AccessVerifier(settings, fetch=fetch, clock=lambda: state["now"]), state


async def test_valid_assertion_for_a_user_and_a_service_token():
    v, state = verifier()
    ident = await v.verify_and_authorise(assertion())
    assert (ident.identity, ident.service_token, ident.kid) == ("me@example.com", False, "k1")
    svc = await v.verify_and_authorise(assertion(email=None, common_name="SVC-Token"))
    assert svc.identity == "svc-token" and svc.service_token is True
    assert state["fetches"] == 1      # keys are cached


@pytest.mark.parametrize("token_kwargs,reason", [
    (dict(aud=["someone-else"]), "bad_aud"),
    (dict(iss="https://evil.example"), "bad_iss"),
    (dict(exp=int(time.time()) - 3600), "expired"),
    (dict(nbf=int(time.time()) + 3600), "not_yet_valid"),
    (dict(exp=None), "missing_claim"),
    (dict(iat=None), "missing_claim"),
    (dict(key=OTHER_KEY), "bad_signature"),
    (dict(email=None), "no_identity"),
    (dict(kid=""), "no_kid"),
    (dict(email="stranger@example.com"), "not_allowed"),
])
async def test_rejections(token_kwargs, reason):
    v, _ = verifier()
    with pytest.raises(AccessError) as err:
        await v.verify_and_authorise(assertion(**token_kwargs))
    assert err.value.reason == reason


async def test_wrong_algorithms_never_reach_a_key_lookup():
    v, state = verifier()
    hs = jwt.encode({"email": "me@example.com"}, "x" * 40, algorithm="HS256", headers={"kid": "k1"})
    none = jwt.encode({"email": "me@example.com"}, None, algorithm="none", headers={"kid": "k1"})
    for token in (hs, none, "not-a-jwt", "", "a" * 9000):
        with pytest.raises(AccessError) as err:
            await v.verify(token)
        assert err.value.reason in ("bad_alg", "malformed")
    assert state["fetches"] == 0


async def test_unknown_kid_refetches_at_most_once_a_minute_and_rotation_works():
    v, state = verifier()
    await v.verify(assertion())
    for _ in range(20):
        with pytest.raises(AccessError) as err:
            await v.verify(assertion(key=OTHER_KEY, kid="k2"))
        assert err.value.reason == "unknown_kid"
    assert state["fetches"] == 1
    state["keys"] = jwks(("k1", KEY), ("k2", OTHER_KEY))   # the team rotated in a new key
    state["now"] += JWKS_MIN_REFETCH_S + 1
    assert (await v.verify(assertion(key=OTHER_KEY, kid="k2"))).kid == "k2"
    assert state["fetches"] == 2


async def test_jwks_down_fails_closed_and_is_throttled():
    v, state = verifier()
    state["fail"] = True
    for _ in range(5):
        with pytest.raises(AccessError) as err:
            await v.verify(assertion())
        assert err.value.reason in ("jwks_unavailable", "unknown_kid")
    assert state["fetches"] == 1


async def test_empty_allow_list_admits_nobody():
    v, _ = verifier(settings=AccessSettings("team.example", "app-aud", frozenset()))
    with pytest.raises(AccessError) as err:
        await v.verify_and_authorise(assertion())
    assert err.value.reason == "not_allowed"


# -- ClientAuth ------------------------------------------------------------------------------


def client_auth(config=None, with_access=False):
    auth = ClientAuth(MASTER, SECRET)
    settings = parse(config or {"keys": [{"label": "reader", "key_env": "K_READER", "namespaces": ["fetch"]}]}, ENV, MASTER)
    v = None
    if with_access:
        settings = parse({"keys": (config or {}).get("keys", []),
                          "access": {"team_domain": "team.example", "audience": "app-aud",
                                     "allowed_identities": ["me@example.com"], "namespaces": ["fetch"]}}, ENV, MASTER)
        v, _ = verifier(settings=settings.access)
    auth.configure(settings, v)
    return auth


def bearer(value):
    return {"authorization": f"Bearer {value}"}


async def test_master_and_scoped_keys():
    auth = client_auth()
    master = await auth.authenticate(bearer(MASTER))
    assert (master.label, master.kind, master.namespaces) == ("master", "master", None)
    assert master.allows("anything")
    reader = await auth.authenticate({"authorization": f"bearer {ENV['K_READER']}"})
    assert (reader.label, reader.kind) == ("reader", "key")
    assert reader.allows("fetch") and not reader.allows("memory")


@pytest.mark.parametrize("headers,presented", [
    ({}, False), ({"authorization": ""}, False), ({"authorization": "Bearer "}, False),
    ({"authorization": f"Basic {MASTER}"}, False), ({"authorization": MASTER}, False),
    (bearer("nope"), True), (bearer(MASTER + "x"), True), (bearer(MASTER[:-1]), True),
    ({"x-api-key": MASTER}, False),
])
async def test_everything_else_is_refused(headers, presented):
    with pytest.raises(AuthFailed) as err:
        await client_auth().authenticate(headers)
    assert err.value.presented is presented
    challenge = err.value.challenge()
    assert challenge.startswith('Bearer realm="tectum-gateway"') and MASTER not in challenge
    assert ("invalid_token" in challenge) is presented


async def test_module_token_only_where_allowed():
    auth = client_auth()
    token, _ = tokens.issue(tokens.derive_signing_key(SECRET), "pulse", "gateway")
    with pytest.raises(AuthFailed):
        await auth.authenticate(bearer(token))
    caller = await auth.authenticate(bearer(token), allow_module_token=True)
    assert (caller.label, caller.kind) == ("module:pulse", "module") and not caller.allows("fetch")
    wrong_aud, _ = tokens.issue(tokens.derive_signing_key(SECRET), "pulse", "fetch")
    foreign, _ = tokens.issue(tokens.derive_signing_key("another-secret"), "pulse", "gateway")
    for bad in (wrong_aud, foreign):
        with pytest.raises(AuthFailed):
            await auth.authenticate(bearer(bad), allow_module_token=True)


async def test_the_edge_takes_only_an_access_assertion_and_fails_closed():
    auth = client_auth(with_access=True)
    caller = await auth.authenticate_edge({"cf-access-jwt-assertion": assertion()})
    assert (caller.label, caller.kind) == ("access:me@example.com", "access")
    assert caller.allows("fetch") and not caller.allows("memory")
    # a bad assertion is refused even when a perfectly good master key rides along
    with pytest.raises(AuthFailed) as err:
        await auth.authenticate_edge({"cf-access-jwt-assertion": assertion(key=OTHER_KEY), **bearer(MASTER)})
    assert err.value.presented and "Cloudflare Access" in err.value.message
    with pytest.raises(AuthFailed):
        await auth.authenticate_edge({"cf-access-jwt-assertion": assertion(email="stranger@example.com"),
                                      **bearer(MASTER)})
    # no assertion: the master key does not open the edge
    with pytest.raises(AuthFailed) as err:
        await auth.authenticate_edge(bearer(MASTER))
    assert "assertion is required" in err.value.message


async def test_the_edge_refuses_everything_when_access_is_not_configured():
    auth = client_auth()
    for headers in ({"cf-access-jwt-assertion": assertion()}, bearer(MASTER), {}):
        with pytest.raises(AuthFailed) as err:
            await auth.authenticate_edge(headers)
        assert "not configured" in err.value.message


async def test_an_assertion_is_no_credential_on_the_lan_path():
    auth = client_auth(with_access=True)
    with pytest.raises(AuthFailed) as err:
        await auth.authenticate({"cf-access-jwt-assertion": assertion()})
    assert err.value.presented is False
    assert (await auth.authenticate({"cf-access-jwt-assertion": "junk", **bearer(MASTER)})).kind == "master"


async def test_reconfigure_revokes_a_removed_key():
    auth = client_auth()
    await auth.authenticate(bearer(ENV["K_READER"]))
    auth.configure(parse({}, ENV, MASTER), None)
    with pytest.raises(AuthFailed):
        await auth.authenticate(bearer(ENV["K_READER"]))


def test_timeouts_per_target_and_tool_and_bad_entries_are_reported():
    s = parse({"timeouts": {"reason": 90, "reason__reason_ask": 45, "Bad Name": 5, "fetch": 0,
                            "memory": True, "x__": 9},
               "external": [{"name": "peer", "url": "https://peer.test/mcp", "timeout_s": 5},
                            {"name": "slowpeer", "url": "https://peer.test/mcp", "timeout_s": 5}]},
              {})
    # an external target's own timeout_s counts as its target timeout; `timeouts` wins over it
    assert dict(s.timeouts) == {"reason": 90.0, "reason__reason_ask": 45.0, "peer": 5.0, "slowpeer": 5.0}
    assert len([p for p in s.problems if p.startswith("timeouts.")]) == 4
    assert dict(parse({"timeouts": {"peer": 120},
                       "external": [{"name": "peer", "url": "https://peer.test/mcp", "timeout_s": 5}]}, {}).timeouts) == {"peer": 120.0}
    assert parse({"timeouts": [1]}, {}).timeouts == () and parse({}, {}).timeouts == ()
    # the default must stay above the longest wait a module lets a caller ask for (reason: 25 s)
    assert parse({}, {}).call_timeout_s >= 2 * 25
