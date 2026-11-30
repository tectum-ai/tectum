"""Who is calling the gateway.

The gateway has two listeners (docs/LAN.md).

**The edge listener** (`authenticate_edge`) is the only thing a Cloudflare tunnel may
point at. Every request on it must carry a valid `Cf-Access-Jwt-Assertion` from an
allowed identity, in either LAN mode. Nothing else is accepted there: not the master
key, not a scoped key. Without Access configured it refuses everything.

**The LAN listener** (`authenticate`) never sees Access assertions: a request carrying
any Cloudflare header is refused before it gets here (tectum_common.lan). Credentials:

1. `Authorization: Bearer <key>`: the master key (TECTUM_GATEWAY_KEY, every target)
   or a scoped key (only its namespaces).
2. On the status routes only: a core-issued module token addressed to the gateway.
3. With `TECTUM_LAN=open`: anything else, including no header at all, is a LAN caller
   with every target and no limits, labelled from `X-Tectum-Caller` or its source
   address. Nobody is refused for being unknown.

With `TECTUM_LAN=keyed` a request without an acceptable credential is answered `401`
with `WWW-Authenticate` at the HTTP layer, before any MCP processing. There is no
key-in-arguments and no endpoint that issues or returns keys.
"""

from __future__ import annotations

import hmac
from collections.abc import Mapping
from dataclasses import dataclass

from tectum_common import tokens
from tectum_common.lan import caller_label

from .access import AccessError, AccessVerifier
from .settings import GatewaySettings, ScopedKey

ACCESS_HEADER = "cf-access-jwt-assertion"
REALM = "tectum-gateway"


@dataclass(frozen=True)
class Caller:
    label: str                           # safe for logs, metrics and the call log
    kind: str                            # master | key | access | module | lan
    namespaces: frozenset[str] | None    # None = every target
    allow_large: bool = False            # may pass allow_large: true to a tool

    def allows(self, target: str) -> bool:
        return self.namespaces is None or target in self.namespaces


class AuthFailed(Exception):
    """`message` is safe to send; `presented` says whether any credential came at all."""

    def __init__(self, message: str, *, presented: bool):
        super().__init__(message)
        self.message = message
        self.presented = presented

    def challenge(self) -> str:
        if not self.presented:
            return f'Bearer realm="{REALM}"'
        safe = self.message.replace('"', "'")
        return f'Bearer realm="{REALM}", error="invalid_token", error_description="{safe}"'


def _equal(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode(), b.encode())


class ClientAuth:
    def __init__(self, master_key: str, module_secret: str, module_name: str = "gateway",
                 *, lan_open: bool = False):
        if not master_key:
            raise ValueError("master key is empty")
        self.lan_open = lan_open
        self._master = master_key
        self._module_key = tokens.derive_signing_key(module_secret)
        self._module_name = module_name
        self._scoped: tuple[ScopedKey, ...] = ()
        self._access: AccessVerifier | None = None

    def configure(self, settings: GatewaySettings, access: AccessVerifier | None) -> None:
        """Apply (re-read) tectum.yaml settings. The master key never changes at runtime."""
        self._scoped = settings.keys
        self._access = access if settings.access.enabled else None

    def is_master(self, credential: str | None) -> bool:
        """The master key (TECTUM_GATEWAY_KEY), compared in constant time. /settings
        accepts nothing else, in either LAN mode."""
        return bool(credential) and _equal(credential.strip(), self._master)

    @property
    def edge_ready(self) -> bool:
        return self._access is not None

    async def authenticate_edge(self, headers: Mapping[str, str]) -> Caller:
        """The edge listener: a valid Access assertion from an allowed identity, always."""
        if self._access is None:
            raise AuthFailed("Cloudflare Access is not configured on this gateway; "
                             "the edge listener refuses every request", presented=False)
        assertion = (headers.get(ACCESS_HEADER) or "").strip()
        if not assertion:
            raise AuthFailed("a Cloudflare Access assertion is required", presented=False)
        try:
            ident = await self._access.verify_and_authorise(assertion)
        except AccessError as exc:
            raise AuthFailed(f"Cloudflare Access: {exc.message}", presented=True) from None
        return Caller(f"access:{ident.identity}", "access", self._access.settings.namespaces)

    def lan_caller(self, headers: Mapping[str, str], client_host: str | None) -> Caller:
        return Caller(caller_label(headers, client_host), "lan", None, allow_large=True)

    async def authenticate(self, headers: Mapping[str, str], *, allow_module_token: bool = False,
                           client_host: str | None = None) -> Caller:
        try:
            return self._from_bearer(headers, allow_module_token)
        except AuthFailed:
            if not self.lan_open:
                raise
            return self.lan_caller(headers, client_host)

    def _from_bearer(self, headers: Mapping[str, str], allow_module_token: bool) -> Caller:
        scheme, _, credential = (headers.get("authorization") or "").partition(" ")
        credential = credential.strip()
        if scheme.lower() != "bearer" or not credential:
            raise AuthFailed("credentials required", presented=False)

        if _equal(credential, self._master):
            return Caller("master", "master", None, allow_large=True)
        match: ScopedKey | None = None
        for scoped in self._scoped:  # compare against every key: no early exit to time
            if _equal(credential, scoped.key):
                match = scoped
        if match is not None:
            return Caller(match.label, "key", match.namespaces, allow_large=match.allow_large)
        if allow_module_token:
            try:
                claims = tokens.verify(self._module_key, credential, self._module_name)
            except tokens.TokenError:
                pass
            else:
                return Caller(f"module:{claims['sub']}", "module", frozenset())
        raise AuthFailed("unknown key", presented=True)
