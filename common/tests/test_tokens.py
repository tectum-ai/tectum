import base64
import json

import pytest

from tectum_common import tokens

KEY = tokens.derive_signing_key("memory-module-secret")


def test_roundtrip_and_claims():
    token, claims = tokens.issue(KEY, "fetch", "memory", ttl_s=60, now=1000)
    got = tokens.verify(KEY, token, "memory", now=1001)
    assert got == claims
    assert got["sub"] == "fetch" and got["aud"] == "memory"
    assert got["exp"] == 1060 and got["iss"] == tokens.ISSUER


def test_signing_key_is_derived_not_the_secret():
    assert KEY != b"memory-module-secret"
    assert tokens.derive_signing_key("memory-module-secret") == KEY
    assert tokens.derive_signing_key("another-secret") != KEY
    with pytest.raises(ValueError):
        tokens.derive_signing_key("")


def test_expired_and_leeway():
    token, _ = tokens.issue(KEY, "fetch", "memory", ttl_s=60, now=1000)
    tokens.verify(KEY, token, "memory", now=1060 + 29)
    with pytest.raises(tokens.TokenError, match="expired"):
        tokens.verify(KEY, token, "memory", now=1060 + 31)


def test_token_for_another_module_fails_on_signature_alone():
    """Each audience has its own key, so a token for reason is garbage at memory."""
    for_reason, _ = tokens.issue(tokens.derive_signing_key("reason-secret"), "fetch", "reason")
    with pytest.raises(tokens.TokenError, match="signature"):
        tokens.verify(KEY, for_reason, "memory")


def test_wrong_audience_rejected_even_with_the_right_key():
    token, _ = tokens.issue(KEY, "fetch", "reason")
    with pytest.raises(tokens.TokenError, match="audience"):
        tokens.verify(KEY, token, "memory")
    with pytest.raises(tokens.TokenError, match="audience"):
        tokens.verify(KEY, token, "")


def test_there_is_no_wildcard_audience():
    token, _ = tokens.issue(KEY, "fetch", "*")
    with pytest.raises(tokens.TokenError, match="audience"):
        tokens.verify(KEY, token, "memory")


def test_tampered_payload_rejected():
    token, _ = tokens.issue(KEY, "fetch", "memory")
    head, body, sig = token.split(".")
    claims = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
    claims["sub"] = "core"
    forged = base64.urlsafe_b64encode(json.dumps(claims).encode()).rstrip(b"=").decode()
    with pytest.raises(tokens.TokenError):
        tokens.verify(KEY, f"{head}.{forged}.{sig}", "memory")


def test_alg_none_rejected():
    head = base64.urlsafe_b64encode(b'{"alg":"none"}').rstrip(b"=").decode()
    _, body, _ = tokens.issue(KEY, "fetch", "memory")[0].split(".")
    with pytest.raises(tokens.TokenError, match="algorithm"):
        tokens.verify(KEY, f"{head}.{body}.", "memory")


@pytest.mark.parametrize("junk", ["", "a.b", "a.b.c", "....", "x" * 5000, None, 7])
def test_garbage_rejected(junk):
    with pytest.raises(tokens.TokenError):
        tokens.verify(KEY, junk, "memory")
