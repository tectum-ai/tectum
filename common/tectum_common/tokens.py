"""Module-to-module tokens.

Compact HS256 JWTs built with the standard library (contract section 5).

A token is addressed to exactly one module (`aud`) and signed with a key derived
from that module's secret, so the target verifies it locally while core is down
and it is worthless anywhere else. Tokens addressed to core are signed from
TECTUM_ROOT_KEY. Core is the only issuer: it alone knows every secret.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import time
from typing import Any

ISSUER = "tectum-core"
_DERIVE_LABEL = b"tectum/token-signing/v1"
_HEADER = {"alg": "HS256", "typ": "JWT"}
MAX_TOKEN_BYTES = 4096


class TokenError(Exception):
    """The token is malformed, forged, expired, or meant for someone else."""


def derive_signing_key(secret: str) -> bytes:
    """Signing key for tokens addressed to the holder of `secret`."""
    if not secret:
        raise ValueError("secret is empty")
    return hmac.new(secret.encode(), _DERIVE_LABEL, hashlib.sha256).digest()


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _sign(signing_key: bytes, signing_input: bytes) -> bytes:
    return hmac.new(signing_key, signing_input, hashlib.sha256).digest()


def issue(
    signing_key: bytes,
    sub: str,
    aud: str,
    *,
    ttl_s: int = 300,
    scope: list[str] | None = None,
    now: float | None = None,
) -> tuple[str, dict[str, Any]]:
    """Return (token, claims)."""
    if ttl_s <= 0:
        raise ValueError("ttl_s must be positive")
    iat = int(time.time() if now is None else now)
    claims: dict[str, Any] = {
        "iss": ISSUER,
        "sub": sub,
        "aud": aud,
        "iat": iat,
        "exp": iat + int(ttl_s),
        "jti": secrets.token_hex(8),
    }
    if scope:
        claims["scope"] = list(scope)
    head = _b64(json.dumps(_HEADER, separators=(",", ":")).encode())
    body = _b64(json.dumps(claims, separators=(",", ":")).encode())
    sig = _b64(_sign(signing_key, f"{head}.{body}".encode()))
    return f"{head}.{body}.{sig}", claims


def verify(
    signing_key: bytes,
    token: str,
    audience: str,
    *,
    now: float | None = None,
    leeway_s: int = 30,
) -> dict[str, Any]:
    """Return the claims or raise TokenError. Makes no network call."""
    if not isinstance(token, str) or not token or len(token) > MAX_TOKEN_BYTES:
        raise TokenError("malformed token")
    parts = token.split(".")
    if len(parts) != 3:
        raise TokenError("malformed token")
    head_b64, body_b64, sig_b64 = parts
    try:
        header = json.loads(_unb64(head_b64))
        sig = _unb64(sig_b64)
    except Exception:
        raise TokenError("malformed token") from None
    if not isinstance(header, dict) or header.get("alg") != "HS256":
        raise TokenError("unsupported algorithm")
    expected = _sign(signing_key, f"{head_b64}.{body_b64}".encode())
    if not hmac.compare_digest(sig, expected):
        raise TokenError("bad signature")
    try:
        claims = json.loads(_unb64(body_b64))
    except Exception:
        raise TokenError("malformed token") from None
    if not isinstance(claims, dict):
        raise TokenError("malformed token")
    t = time.time() if now is None else now
    exp, iat = claims.get("exp"), claims.get("iat")
    if not isinstance(exp, (int, float)) or isinstance(exp, bool):
        raise TokenError("token has no expiry")
    if t > exp + leeway_s:
        raise TokenError("token expired")
    if isinstance(iat, (int, float)) and iat > t + leeway_s:
        raise TokenError("token not yet valid")
    if claims.get("iss") != ISSUER:
        raise TokenError("wrong issuer")
    if not isinstance(claims.get("sub"), str) or not claims["sub"]:
        raise TokenError("token has no subject")
    if not audience or claims.get("aud") != audience:
        raise TokenError("wrong audience")
    return claims
