"""The LAN listener and the edge (docs/LAN.md).

Two kinds of listener exist:

* **LAN listener**: every module's own port. With `TECTUM_LAN=open` it has no
  restrictions at all: no key, no registration, no enrolment, admin actions
  included. A caller with no headers gets exactly what a labelled caller gets.
  With `TECTUM_LAN=keyed` (the default) the bearer rules of the module contract
  apply as before.
* **Edge listener**: the gateway's second port, the only thing a Cloudflare
  tunnel may point at. It requires a valid Cloudflare Access assertion for
  everything, in either mode.

So that a tunnel can never be pointed at an open port by mistake, every LAN
listener refuses any request that carries a header Cloudflare adds
(`EdgeHeaderGuard`), in either mode.

A caller may send `X-Tectum-Caller: <name>` so the call log and pulse show who
called. It is a label, not a credential: it is never checked against anything,
and a missing or malformed one changes nothing but the label
(`lan@<source address>` instead of `lan:<name>`).
"""

from __future__ import annotations

import json
import logging
import re
import time
from collections.abc import Mapping

from .settings import BadSetting

log = logging.getLogger("tectum.lan")

LAN_ENV = "TECTUM_LAN"
OPEN, KEYED = "open", "keyed"
MODES = (OPEN, KEYED)

CALLER_HEADER = "x-tectum-caller"
# Headers a Cloudflare tunnel (or Cloudflare's proxy) adds to every request it forwards.
EDGE_HEADERS = ("cf-access-jwt-assertion", "cf-connecting-ip", "cf-ray")
_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._@:+-]{0,63}$")
_WARN_EVERY_S = 60.0


def lan_mode(environ: Mapping[str, str]) -> str:
    """`open` or `keyed` from TECTUM_LAN (default keyed). Raises BadSetting naming the variable."""
    raw = (environ.get(LAN_ENV) or KEYED).strip().lower()
    if raw not in MODES:
        raise BadSetting(LAN_ENV, f"must be one of {', '.join(MODES)}, not {raw!r}")
    return raw


def lan_open(environ: Mapping[str, str]) -> bool:
    return lan_mode(environ) == OPEN


def caller_label(headers: Mapping[str, str], client_host: str | None) -> str:
    """`lan:<name>` for a usable X-Tectum-Caller, else `lan@<source address>`."""
    name = (headers.get(CALLER_HEADER) or "").strip()
    if name and _NAME_RE.match(name):
        return f"lan:{name}"
    return f"lan@{client_host or 'unknown'}"


def edge_headers_present(headers: Mapping[str, str]) -> list[str]:
    return [h for h in EDGE_HEADERS if headers.get(h) is not None]


class EdgeHeaderGuard:
    """ASGI middleware for a LAN listener: refuse anything that came through Cloudflare.

    Answers 421 (misdirected request) before any route, auth or body handling runs.
    Logs the header names (never their values) at most once a minute.
    """

    def __init__(self, app, *, listener: str = "lan"):
        self.app = app
        self.listener = listener
        self.refused = 0
        self._warned_at = 0.0

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        names = {k.decode("latin-1").lower() for k, _ in scope.get("headers") or ()}
        found = [h for h in EDGE_HEADERS if h in names]
        if not found:
            await self.app(scope, receive, send)
            return
        self.refused += 1
        now = time.monotonic()
        if now - self._warned_at >= _WARN_EVERY_S:
            self._warned_at = now
            log.warning("request with Cloudflare headers refused on the LAN listener",
                        extra={"headers": found, "refused": self.refused, "listener": self.listener})
        body = json.dumps({
            "error": "edge_request_on_lan_listener",
            "detail": "this port is the LAN listener; a Cloudflare tunnel must point at the "
                      "gateway's edge listener instead",
        }).encode()
        await send({"type": "http.response.start", "status": 421,
                    "headers": [(b"content-type", b"application/json"),
                                (b"content-length", str(len(body)).encode())]})
        await send({"type": "http.response.body", "body": body})
