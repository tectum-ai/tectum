"""Cloudflare Access assertion verification (optional client auth path).

When Access is configured and a request carries `Cf-Access-Jwt-Assertion`, that
assertion alone decides who is calling. The checks are strict and fail closed:

    alg     RS256 only, checked before any key is looked up
    key     from the team's JWKS, by `kid`
    iss     exactly https://<team_domain>
    aud     must contain the configured application audience
    exp/iat required; nbf honoured; 60 s leeway
    who     email (or a service token's common_name) must be on the allow-list;
            an empty allow-list admits nobody

A present but unacceptable assertion is refused. It never falls back to a key.
Nothing from the token is logged except its `kid` and, once the signature has
verified, the identity. Reasons come from a fixed table, never from the JWT
library's messages.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

import httpx
import jwt

from .settings import AccessSettings

log = logging.getLogger("tectum.gateway.access")

LEEWAY_S = 60
JWKS_MIN_REFETCH_S = 60.0   # an unknown kid triggers at most one fetch per this long
JWKS_TIMEOUT_S = 10.0
MAX_ASSERTION_BYTES = 8192


class AccessError(Exception):
    """`reason` is a stable token for logs; `message` is safe to show the caller."""

    def __init__(self, reason: str, message: str, kid: str = ""):
        super().__init__(message)
        self.reason = reason
        self.message = message
        self.kid = kid


@dataclass(frozen=True)
class AccessIdentity:
    identity: str      # email, else common_name; lower-cased
    service_token: bool
    kid: str


class AccessVerifier:
    def __init__(
        self,
        settings: AccessSettings,
        *,
        fetch: Callable[[], Awaitable[dict[str, Any]]] | None = None,
        http: httpx.AsyncClient | None = None,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.settings = settings
        self._http = http
        self._fetch = fetch or self._http_fetch
        self._clock = clock
        self._keys: dict[str, Any] = {}
        self._fetched_at: float | None = None
        self._lock = asyncio.Lock()

    async def _http_fetch(self) -> dict[str, Any]:
        if self._http is not None:
            resp = await self._http.get(self.settings.jwks_url, timeout=JWKS_TIMEOUT_S)
        else:
            async with httpx.AsyncClient(timeout=JWKS_TIMEOUT_S) as client:
                resp = await client.get(self.settings.jwks_url)
        resp.raise_for_status()
        return resp.json()

    async def _refresh(self) -> None:
        # Stamp first: an endpoint that is down is throttled like one that has no such key.
        self._fetched_at = self._clock()
        try:
            raw = await self._fetch()
        except Exception as exc:  # noqa: BLE001 - transport detail stays out of the reply
            log.warning("JWKS fetch failed", extra={"error": type(exc).__name__})
            raise AccessError("jwks_unavailable", "the Access signing keys could not be fetched") from None
        keys: dict[str, Any] = {}
        for entry in (raw.get("keys") if isinstance(raw, dict) else None) or []:
            if not isinstance(entry, dict) or entry.get("kty") != "RSA":
                continue
            if entry.get("alg") not in (None, "RS256") or not entry.get("kid"):
                continue
            try:
                keys[str(entry["kid"])] = jwt.PyJWK.from_dict(entry).key
            except Exception:  # noqa: BLE001 - one bad entry must not void the set
                continue
        if keys:
            self._keys = keys
        log.info("JWKS refreshed", extra={"keys": len(keys)})

    async def _key_for(self, kid: str) -> Any:
        key = self._keys.get(kid)
        if key is not None:
            return key
        async with self._lock:
            key = self._keys.get(kid)
            if key is not None:
                return key
            if self._fetched_at is not None and self._clock() - self._fetched_at < JWKS_MIN_REFETCH_S:
                raise AccessError("unknown_kid", "signing key not recognised", kid)
            await self._refresh()
            key = self._keys.get(kid)
            if key is None:
                raise AccessError("unknown_kid", "signing key not recognised", kid)
            return key

    async def verify(self, assertion: str) -> AccessIdentity:
        if not assertion or len(assertion) > MAX_ASSERTION_BYTES:
            raise AccessError("malformed", "assertion is not a well-formed JWT")
        try:
            header = jwt.get_unverified_header(assertion)
        except Exception:  # noqa: BLE001
            raise AccessError("malformed", "assertion is not a well-formed JWT") from None
        kid = str(header.get("kid") or "")[:128]
        if header.get("alg") != "RS256":  # before the key lookup: `none` and HS256 stop here
            raise AccessError("bad_alg", "assertion must be signed with RS256", kid)
        if not kid:
            raise AccessError("no_kid", "assertion names no signing key")
        key = await self._key_for(kid)
        try:
            claims = jwt.decode(
                assertion,
                key=key,
                algorithms=["RS256"],
                audience=self.settings.audience,
                issuer=self.settings.issuer,
                leeway=LEEWAY_S,
                options={"require": ["exp", "iat"]},
            )
        except jwt.ExpiredSignatureError:
            raise AccessError("expired", "assertion has expired", kid) from None
        except jwt.ImmatureSignatureError:
            raise AccessError("not_yet_valid", "assertion is not valid yet", kid) from None
        except jwt.InvalidAudienceError:
            raise AccessError("bad_aud", "assertion is for a different application", kid) from None
        except jwt.InvalidIssuerError:
            raise AccessError("bad_iss", "assertion is from a different issuer", kid) from None
        except jwt.MissingRequiredClaimError:
            raise AccessError("missing_claim", "assertion lacks a required claim", kid) from None
        except jwt.InvalidSignatureError:
            raise AccessError("bad_signature", "assertion signature is invalid", kid) from None
        except jwt.InvalidTokenError:
            raise AccessError("invalid", "assertion failed verification", kid) from None
        email = str(claims.get("email") or "").strip().lower()
        common_name = str(claims.get("common_name") or "").strip().lower()
        identity = email or common_name
        if not identity:
            raise AccessError("no_identity", "assertion names nobody", kid)
        return AccessIdentity(identity, service_token=not email, kid=kid)

    async def verify_and_authorise(self, assertion: str) -> AccessIdentity:
        try:
            ident = await self.verify(assertion)
        except AccessError as exc:
            log.warning("access assertion refused",
                        extra={"reason": exc.reason, "kid": exc.kid or "-", "verified": False})
            raise
        if ident.identity not in self.settings.allowed_identities:
            log.warning("access identity not allowed",
                        extra={"reason": "not_allowed", "kid": ident.kid, "identity": ident.identity})
            raise AccessError("not_allowed", "identity is not allowed on this gateway", ident.kid)
        return ident
