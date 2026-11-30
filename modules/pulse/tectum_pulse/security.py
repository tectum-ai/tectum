"""Sessions, CSRF and login throttling.

* **Session cookie.** After a key is accepted, the browser gets a signed cookie holding
  only a role, an id and an expiry. The key itself is never stored, here or in the
  cookie. The cookie is HttpOnly, SameSite=Strict, and Secure over https. The signing
  key is derived from the module secret, so sessions survive a restart and nothing
  needs a database.
* **CSRF.** Every state-changing request (login, logout, delete) must carry a token
  bound to the session (or, before login, to a short-lived pre-session cookie), and
  when the browser sends an Origin header it must be this site. A cross-site form
  post has neither the token nor, with SameSite=Strict, the cookie.
* **Logout** adds the session id to an in-memory revocation list until it would have
  expired anyway.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import Callable
from urllib.parse import urlsplit

SESSION_COOKIE = "tectum_pulse"
PRE_COOKIE = "tectum_pulse_pre"
PRE_TTL_S = 1800


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


@dataclass(frozen=True)
class Session:
    sid: str
    role: str          # admin (master key) | viewer (scoped key)
    exp: float

    @property
    def can_write(self) -> bool:
        return self.role == "admin"


class Sessions:
    def __init__(self, module_secret: str, clock: Callable[[], float] = time.time) -> None:
        self._key = hmac.new(module_secret.encode(), b"tectum/pulse/session/v1", hashlib.sha256).digest()
        self._csrf_key = hmac.new(module_secret.encode(), b"tectum/pulse/csrf/v1", hashlib.sha256).digest()
        self._clock = clock
        self._revoked: OrderedDict[str, float] = OrderedDict()  # sid -> exp

    # ── signed values ────────────────────────────────────────────────────────

    def _sign(self, payload: dict) -> str:
        body = _b64(json.dumps(payload, separators=(",", ":")).encode())
        mac = _b64(hmac.new(self._key, body.encode(), hashlib.sha256).digest())
        return f"{body}.{mac}"

    def _verify(self, value: str | None) -> dict | None:
        if not value or len(value) > 2048 or value.count(".") != 1:
            return None
        body, mac = value.split(".")
        expected = _b64(hmac.new(self._key, body.encode(), hashlib.sha256).digest())
        if not hmac.compare_digest(mac, expected):
            return None
        try:
            payload = json.loads(_unb64(body))
        except (ValueError, TypeError):
            return None
        if not isinstance(payload, dict) or not isinstance(payload.get("exp"), (int, float)):
            return None
        return payload if payload["exp"] > self._clock() else None

    # ── sessions ─────────────────────────────────────────────────────────────

    def issue(self, role: str, hours: float) -> tuple[str, Session]:
        session = Session(sid=secrets.token_urlsafe(18), role=role,
                          exp=self._clock() + hours * 3600)
        return self._sign({"k": "s", "sid": session.sid, "role": session.role,
                           "exp": session.exp}), session

    def read(self, cookie: str | None) -> Session | None:
        payload = self._verify(cookie)
        if (not payload or payload.get("k") != "s" or payload.get("role") not in ("admin", "viewer")
                or not isinstance(payload.get("sid"), str) or payload["sid"] in self._revoked):
            return None
        return Session(sid=payload["sid"], role=payload["role"], exp=float(payload["exp"]))

    def revoke(self, session: Session) -> None:
        now = self._clock()
        for sid in [s for s, exp in self._revoked.items() if exp <= now]:
            del self._revoked[sid]
        self._revoked[session.sid] = session.exp
        while len(self._revoked) > 10_000:
            self._revoked.popitem(last=False)

    # ── CSRF ─────────────────────────────────────────────────────────────────

    def csrf_token(self, binding: str) -> str:
        """The token for a session id (or a pre-session nonce)."""
        return _b64(hmac.new(self._csrf_key, binding.encode(), hashlib.sha256).digest())

    def csrf_ok(self, binding: str | None, presented: str | None) -> bool:
        if not binding or not presented or len(presented) > 128:
            return False
        return hmac.compare_digest(self.csrf_token(binding), presented)

    def issue_pre(self) -> tuple[str, str]:
        """(cookie value, nonce) for the login form, before any session exists."""
        nonce = secrets.token_urlsafe(18)
        return self._sign({"k": "p", "n": nonce, "exp": self._clock() + PRE_TTL_S}), nonce

    def read_pre(self, cookie: str | None) -> str | None:
        payload = self._verify(cookie)
        if payload and payload.get("k") == "p" and isinstance(payload.get("n"), str):
            return payload["n"]
        return None


def same_origin(origin: str | None, host: str | None) -> bool:
    """True when the Origin header (if the browser sent one) names this site."""
    if not origin:
        return True  # not every browser sends it on same-origin form posts; the token decides
    if origin == "null" or not host:
        return False
    return urlsplit(origin).netloc.lower() == host.lower()


class Throttle:
    """At most ``limit`` attempts per minute per client address. Bounded memory."""

    def __init__(self, clock: Callable[[], float] = time.monotonic, max_clients: int = 5000) -> None:
        self._clock = clock
        self._max = max_clients
        self._hits: OrderedDict[str, list[float]] = OrderedDict()

    def allow(self, client: str, limit: int) -> bool:
        now = self._clock()
        recent = [t for t in self._hits.pop(client, []) if now - t < 60.0]
        allowed = len(recent) < limit
        if allowed:
            recent.append(now)
        self._hits[client] = recent
        while len(self._hits) > self._max:
            self._hits.popitem(last=False)
        return allowed
