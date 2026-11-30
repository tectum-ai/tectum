"""Bearer auth for module routes (contract section 5).

Verification is local: no call to core, so it keeps working when core is down.

With `TECTUM_LAN=open` (docs/LAN.md) the LAN listener has no restrictions: a
request with no credential, or one this module does not recognise, is a LAN
caller with admin rights, labelled from `X-Tectum-Caller` or its source address.
A credential this module does recognise (a core-issued token, the root key) is
still honoured, so module-to-module calls keep their identities.
"""

from __future__ import annotations

import hmac
from dataclasses import dataclass, field
from typing import Any

from fastapi import HTTPException, Request

from . import tokens
from .lan import caller_label


@dataclass(frozen=True)
class Principal:
    sub: str
    admin: bool = False
    claims: dict[str, Any] = field(default_factory=dict)
    lan: bool = False   # an open-LAN caller: no credential was needed or recognised


def _unauthorized(detail: str) -> HTTPException:
    return HTTPException(
        status_code=401,
        detail=detail,
        headers={"WWW-Authenticate": 'Bearer realm="tectum"'},
    )


class Authenticator:
    """FastAPI dependency: `principal: Principal = Depends(runtime.auth)`.

    `secret` is the holder's own secret: the module secret for a module, the root
    key for core. Tokens addressed to `audience` are verified with a key derived
    from it. `admin_key`, used only by core, lets the holder of TECTUM_ROOT_KEY
    act as admin by presenting the key itself.
    """

    def __init__(self, secret: str, audience: str, *, admin_key: str | None = None,
                 lan_open: bool = False):
        self._signing_key = tokens.derive_signing_key(secret)
        self._root_key = admin_key.encode() if admin_key else None
        self.audience = audience
        self.lan_open = lan_open

    def authenticate(self, authorization: str | None) -> Principal:
        if not authorization:
            raise _unauthorized("missing bearer token")
        scheme, _, credential = authorization.partition(" ")
        credential = credential.strip()
        if scheme.lower() != "bearer" or not credential:
            raise _unauthorized("missing bearer token")
        if self._root_key is not None and hmac.compare_digest(credential.encode(), self._root_key):
            return Principal(sub="admin", admin=True)
        try:
            claims = tokens.verify(self._signing_key, credential, self.audience)
        except tokens.TokenError as exc:
            raise _unauthorized(str(exc)) from None
        return Principal(sub=claims["sub"], claims=claims)

    def lan_caller(self, request: Request) -> Principal:
        client = request.client.host if request.client else None
        return Principal(sub=caller_label(request.headers, client), admin=True, lan=True)

    async def __call__(self, request: Request) -> Principal:
        try:
            principal = self.authenticate(request.headers.get("authorization"))
        except HTTPException:
            if not self.lan_open:
                raise
            # Open LAN: no key, no registration. Never refused for being unknown.
            principal = self.lan_caller(request)
        request.state.principal = principal
        return principal

    async def admin(self, request: Request) -> Principal:
        principal = await self(request)
        if not principal.admin:
            raise HTTPException(status_code=403, detail="admin key required")
        return principal
