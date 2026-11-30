"""Who may use /setup, and the sessions both pages use.

/setup changes everything, before any key exists, so it is open to two kinds of caller:

- **This host**, with no code: the request comes from a loopback address (or, in the
  setup container, from the docker host itself, and only while the port is published
  on loopback), names a loopback host in `Host` (so a page on another site cannot reach
  it by DNS rebinding), and carries no proxy header (a reverse proxy on this host could
  be forwarding someone else).
- **Anyone with the setup code** printed in the gateway's log: a header
  (`X-Tectum-Setup-Code`) or a form field (`setup_code`). The code is single use, good
  for 30 minutes, and compared in constant time. Presenting it opens a session (an
  HttpOnly, SameSite=Strict cookie) for the rest of the setup; the code itself is then
  spent. Wrong codes are throttled for everyone together.

Every form post also needs a CSRF token bound to the caller (its session, or "this
host"), and a cross-origin `Origin` is refused.
"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import secrets
import time
from collections import deque
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path

CODE_HEADER = "x-tectum-setup-code"
CODE_FIELD = "setup_code"
CODE_TTL_S = 30 * 60
SESSION_TTL_S = 30 * 60
CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"     # no 0/O, 1/I
CODE_GROUPS, CODE_GROUP_LEN = 3, 4                    # XXXX-XXXX-XXXX: 60 bits
FAILURES_PER_MINUTE = 10
PROXY_HEADERS = ("x-forwarded-for", "x-forwarded-host", "forwarded", "x-real-ip",
                 "x-client-ip", "true-client-ip", "cf-connecting-ip")
LOOPBACK_NAMES = ("localhost", "127.0.0.1", "[::1]", "::1")


def _norm(code: str) -> str:
    return "".join(c for c in code.upper() if c.isalnum())


def new_code() -> str:
    raw = "".join(secrets.choice(CODE_ALPHABET) for _ in range(CODE_GROUPS * CODE_GROUP_LEN))
    return "-".join(raw[i:i + CODE_GROUP_LEN] for i in range(0, len(raw), CODE_GROUP_LEN))


def is_loopback(host: str | None) -> bool:
    if not host:
        return False
    try:
        return ipaddress.ip_address(host.split("%")[0]).is_loopback
    except ValueError:
        return False


def host_is_loopback(host_header: str | None) -> bool:
    """`Host: localhost:4710`, `127.0.0.1`, `[::1]:4710`, ... (any port)."""
    host = (host_header or "").strip().lower()
    if not host:
        return False
    if host.startswith("["):
        name = host[: host.find("]") + 1] if "]" in host else host
    else:
        name = host.rsplit(":", 1)[0] if host.count(":") == 1 else host
    if name in LOOPBACK_NAMES:
        return True
    return is_loopback(name.strip("[]"))


def docker_host_address(route_file: str | Path = "/proc/net/route") -> str | None:
    """The container's default gateway: the docker host, as a container sees it."""
    try:
        lines = Path(route_file).read_text(encoding="ascii").splitlines()[1:]
    except OSError:
        return None
    for line in lines:
        fields = line.split()
        if len(fields) >= 3 and fields[1] == "00000000":
            try:
                packed = int(fields[2], 16).to_bytes(4, "little")
            except ValueError:
                return None
            return str(ipaddress.IPv4Address(packed))
    return None


@dataclass
class Code:
    value: str
    issued: float
    used: bool = False


class Sessions:
    """Random session ids kept in memory, each with an expiry; a CSRF token per session."""

    def __init__(self, ttl_s: float, clock: Callable[[], float] = time.monotonic):
        self.ttl_s = ttl_s
        self._clock = clock
        self._live: dict[str, float] = {}
        self._csrf_key = secrets.token_bytes(32)

    def open(self) -> str:
        self._sweep()
        sid = secrets.token_urlsafe(32)
        self._live[sid] = self._clock() + self.ttl_s
        return sid

    def valid(self, sid: str | None) -> bool:
        if not sid:
            return False
        exp = self._live.get(sid)
        if exp is None:
            return False
        if self._clock() >= exp:
            self._live.pop(sid, None)
            return False
        return True

    def close(self, sid: str | None) -> None:
        if sid:
            self._live.pop(sid, None)

    def close_all(self) -> None:
        self._live.clear()

    def any_live(self) -> bool:
        self._sweep()
        return bool(self._live)

    def csrf(self, binding: str) -> str:
        return hmac.new(self._csrf_key, binding.encode(), hashlib.sha256).hexdigest()

    def csrf_ok(self, binding: str, token: str | None) -> bool:
        return bool(token) and hmac.compare_digest(self.csrf(binding), token or "")

    def _sweep(self) -> None:
        now = self._clock()
        for sid in [s for s, exp in self._live.items() if exp <= now]:
            del self._live[sid]


class Throttle:
    """At most `limit` events per `window_s`, per key."""

    def __init__(self, limit: int, window_s: float = 60.0, clock: Callable[[], float] = time.monotonic):
        self.limit, self.window_s, self._clock = limit, window_s, clock
        self._events: dict[str, deque[float]] = {}

    def blocked(self, key: str = "") -> bool:
        q = self._events.get(key)
        if not q:
            return False
        now = self._clock()
        while q and q[0] <= now - self.window_s:
            q.popleft()
        return len(q) >= self.limit

    def hit(self, key: str = "") -> None:
        self._events.setdefault(key, deque()).append(self._clock())


@dataclass(frozen=True)
class Access:
    kind: str                    # "local" | "session"
    binding: str                 # what the CSRF token is bound to
    new_sid: str | None = None   # a session opened by this request (set the cookie)
    by_header: bool = False      # the code came in a header: an API caller, no CSRF


class SetupGuard:
    def __init__(self, *, trusted: Iterable[str] = (), ttl_s: float = CODE_TTL_S,
                 clock: Callable[[], float] = time.monotonic,
                 announce: Callable[[str, float], None] | None = None):
        self._clock = clock
        self.ttl_s = ttl_s
        self.trusted = {t for t in trusted if t}
        self.sessions = Sessions(SESSION_TTL_S, clock)
        self.failures = Throttle(FAILURES_PER_MINUTE, 60.0, clock)
        self._announce = announce or (lambda code, ttl: None)
        self.code: Code | None = None

    # -- the code --------------------------------------------------------------------

    def issue(self) -> str:
        """A new code (the previous one stops working); it is announced in the log."""
        self.code = Code(new_code(), self._clock())
        self._announce(self.code.value, self.ttl_s)
        return self.code.value

    def code_live(self) -> bool:
        c = self.code
        return c is not None and not c.used and self._clock() < c.issued + self.ttl_s

    def ensure_code(self) -> None:
        """Issue a fresh code when the last one expired, or was spent and its session is
        gone: whoever reads the log can still get in, nobody else can."""
        if self.code is None:
            self.issue()
            return
        if self.code_live():
            return
        if self.code.used and self.sessions.any_live():
            return
        self.issue()

    def redeem(self, presented: str | None) -> str | None:
        """A session id for the right, live, unused code; None otherwise. Single use:
        the code is spent by its first success. Compared in constant time."""
        if not presented or self.failures.blocked():
            return None
        c = self.code
        given = _norm(presented)
        expected = _norm(c.value) if c is not None else ""
        match = hmac.compare_digest(given.encode(), expected.encode()) if expected else False
        if not match or c is None or not self.code_live():
            self.failures.hit()
            return None
        c.used = True
        return self.sessions.open()

    def throttled(self) -> bool:
        return self.failures.blocked()

    # -- callers ---------------------------------------------------------------------

    def is_local(self, client_host: str | None, headers: Mapping[str, str]) -> bool:
        if any(h in headers for h in PROXY_HEADERS):
            return False
        if not host_is_loopback(headers.get("host")):
            return False
        return is_loopback(client_host) or (client_host in self.trusted)

    def access(self, client_host: str | None, headers: Mapping[str, str], cookie: str | None,
               form_code: str | None = None) -> Access | None:
        if self.sessions.valid(cookie):
            return Access("session", f"s:{cookie}")
        header_code = headers.get(CODE_HEADER)
        presented = header_code or form_code
        if presented:
            sid = self.redeem(presented)
            if sid:
                return Access("session", f"s:{sid}", new_sid=sid, by_header=bool(header_code))
        if self.is_local(client_host, headers):
            return Access("local", "local")
        return None
