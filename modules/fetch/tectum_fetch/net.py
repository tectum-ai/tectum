"""The only place the module talks to the outside world.

Every request made through ``HttpFetcher``:

* is http(s) only, to a host that is not loopback/private/link-local unless
  ``allow_private_hosts`` is set (checked again on every redirect hop),
* connects to the very address that was checked: the name is resolved once,
  the result is validated, and the connection is pinned to it, so a DNS
  answer that changes between check and connect (rebinding) cannot redirect
  the request to an internal address,
* waits for the per-host rate limit before each attempt,
* has a hard wall-clock timeout that covers connect, headers and body,
* reads at most ``max_bytes`` of body,
* is retried only on transient failures, at most ``http_retries`` times, with
  capped exponential backoff.
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import socket
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Awaitable, Callable, Mapping
from urllib.parse import urljoin, urlsplit

import httpx

from .config import FetchConfig
from tectum_common.coreclient import backoff_delay

from .ratelimit import HostBusy, HostGate
from .sanitize import sha256_bytes

log = logging.getLogger("tectum.fetch.net")

Resolver = Callable[[str], Awaitable[list[str]]]
_RETRY_STATUS = frozenset({408, 425, 429, 500, 502, 503, 504})
_REDIRECT_STATUS = frozenset({301, 302, 303, 307, 308})


class FetchError(Exception):
    def __init__(self, message: str, *, retryable: bool, status: int | None = None) -> None:
        super().__init__(message)
        self.retryable = retryable
        self.status = status


class BlockedURL(FetchError):
    def __init__(self, message: str) -> None:
        super().__init__(message, retryable=False)


@dataclass(frozen=True)
class Fetched:
    url: str  # as requested
    final_url: str  # after redirects
    status: int
    content_type: str
    body: bytes
    truncated: bool
    fetched_at: datetime
    raw_sha256: str
    charset: str | None = None

    def text(self) -> str:
        for encoding in (self.charset, "utf-8"):
            if not encoding:
                continue
            try:
                return self.body.decode(encoding)
            except (LookupError, UnicodeDecodeError):
                continue
        return self.body.decode("utf-8", errors="replace")


async def system_resolver(host: str) -> list[str]:
    loop = asyncio.get_running_loop()
    infos = await loop.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    return sorted({info[4][0] for info in infos})


def host_of(url: str) -> str:
    return (urlsplit(url).hostname or "").lower()


def _is_public(address: str) -> bool:
    try:
        ip = ipaddress.ip_address(address.split("%", 1)[0])
    except ValueError:
        return False
    mapped = getattr(ip, "ipv4_mapped", None)
    return (mapped or ip).is_global


PIN_EXTENSION = "tectum_pinned_ip"


class PinnedTransport(httpx.AsyncBaseTransport):
    """Sends each request to the address in its ``tectum_pinned_ip`` extension.

    The URL's host is swapped for that address just before connecting. The Host
    header and, for https, the TLS server name (SNI and certificate check) stay
    the original hostname, so the server and the certificate validation see the
    name while the socket goes where the fetcher decided.
    """

    def __init__(self, inner: httpx.AsyncBaseTransport) -> None:
        self._inner = inner

    @staticmethod
    def pin(request: httpx.Request) -> httpx.Request:
        address = request.extensions.get(PIN_EXTENSION)
        host = request.url.host
        if not address or address == host:
            return request
        extensions = dict(request.extensions)
        if request.url.scheme == "https":
            extensions["sni_hostname"] = host
        headers = httpx.Headers(request.headers)
        if "host" not in headers:
            headers["host"] = request.url.netloc.decode("ascii")
        return httpx.Request(
            request.method,
            request.url.copy_with(host=address),
            headers=headers,
            stream=request.stream,
            extensions=extensions,
        )

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        return await self._inner.handle_async_request(self.pin(request))

    async def aclose(self) -> None:
        await self._inner.aclose()


class HttpFetcher:
    def __init__(
        self,
        config: Callable[[], FetchConfig],
        gate: HostGate,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        resolver: Resolver = system_resolver,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._config = config
        self._gate = gate
        self._resolver = resolver
        self._sleep = sleep
        # host -> seconds to leave after each request, where a site asked for more than
        # the configured rate gives (robots.txt Crawl-delay). Set by RobotsCache.
        self._host_intervals: dict[str, float] = {}
        if transport is None:
            # Real network: pin every connection to the checked address.
            transport = PinnedTransport(
                httpx.AsyncHTTPTransport(
                    trust_env=False,
                    limits=httpx.Limits(max_connections=20, max_keepalive_connections=10),
                )
            )
        # No client-level redirects: each hop is validated and rate limited here.
        self._client = httpx.AsyncClient(transport=transport, follow_redirects=False,
                                         trust_env=False)

    async def aclose(self) -> None:
        await self._client.aclose()

    def _exempt_hosts(self, cfg: FetchConfig) -> set[str]:
        hosts = {h.lower() for h in cfg.private_host_allowlist}
        if not cfg.search_url.strip() and cfg.bundled_search_url.strip():
            hosts.add(host_of(cfg.bundled_search_url))  # the bundled search service
        return hosts

    async def check_url(self, url: str) -> tuple[str, list[str]]:
        """Raise BlockedURL unless this URL may be fetched.

        Returns (host, addresses): the addresses the name resolved to, all of
        which passed the check. The caller connects to one of exactly these.
        """
        try:
            parts = urlsplit(url)
            host = (parts.hostname or "").lower()
            _ = parts.port
        except ValueError as exc:
            raise BlockedURL("unparseable URL") from exc
        if parts.scheme not in ("http", "https"):
            raise BlockedURL(f"scheme {parts.scheme or '(none)'} is not allowed")
        if not host:
            raise BlockedURL("URL has no host")
        if parts.username or parts.password:
            raise BlockedURL("URLs with credentials are not allowed")
        cfg = self._config()
        try:
            ipaddress.ip_address(host)
            addresses = [host]
        except ValueError:
            try:
                async with asyncio.timeout(5):
                    addresses = await self._resolver(host)
            except (OSError, TimeoutError) as exc:
                raise FetchError(f"cannot resolve {host}", retryable=True) from exc
        if not addresses:
            raise FetchError(f"cannot resolve {host}", retryable=True)
        private_ok = cfg.allow_private_hosts or host in self._exempt_hosts(cfg)
        if not private_ok and not all(_is_public(a) for a in addresses):
            raise BlockedURL(f"{host} is not a public address")
        # IPv4 first: container networks often have no IPv6 route.
        return host, sorted(addresses, key=lambda a: (":" in a, a))

    async def get(
        self,
        url: str,
        *,
        params: Mapping[str, str] | None = None,
        accept: str = "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.5",
        source: str | None = None,
    ) -> Fetched:
        """``source`` (rss, web, wiki) picks that source's contact for the User-Agent."""
        cfg = self._config()
        if params:
            url = str(httpx.URL(url).copy_merge_params(params))
        current = url
        for _hop in range(cfg.max_redirects + 1):
            host, addresses = await self.check_url(current)
            response = await self._attempts(current, host, addresses, accept, cfg, source)
            if isinstance(response, str):  # redirect target
                current = response
                continue
            return Fetched(
                url=url,
                final_url=current,
                status=response[0],
                content_type=response[1],
                body=response[2],
                truncated=response[3],
                fetched_at=datetime.now(timezone.utc),
                raw_sha256=sha256_bytes(response[2]),
                charset=response[4],
            )
        raise FetchError("too many redirects", retryable=False)

    def set_host_interval(self, host: str, seconds: float | None) -> None:
        """Ask for at least `seconds` between requests to `host` (None or 0 clears it)."""
        host = host.lower()
        if not seconds or seconds <= 0:
            self._host_intervals.pop(host, None)
            return
        if host not in self._host_intervals and len(self._host_intervals) >= 5000:
            self._host_intervals.pop(next(iter(self._host_intervals)))
        self._host_intervals[host] = float(seconds)

    async def _attempts(
        self, url: str, host: str, addresses: list[str], accept: str, cfg: FetchConfig,
        source: str | None = None,
    ):
        last: FetchError | None = None
        for attempt in range(cfg.http_retries + 1):
            if attempt:
                await self._sleep(
                    max(
                        backoff_delay(attempt, base=cfg.http_backoff_base_s, cap=cfg.http_backoff_cap_s),
                        min(getattr(last, "retry_after", 0.0), cfg.http_backoff_cap_s),
                    )
                )
            # HostBusy propagates to the job layer
            await self._gate.acquire(host, self._host_intervals.get(host.lower(), 0.0))
            try:
                async with asyncio.timeout(cfg.http_timeout_s):
                    # A retry moves on to the next checked address, if there are several.
                    return await self._once(url, addresses[attempt % len(addresses)], accept, cfg,
                                            cfg.user_agent_for(host, source))
            except TimeoutError:
                last = FetchError(f"timed out after {cfg.http_timeout_s:g}s", retryable=True)
            except httpx.TransportError as exc:
                last = FetchError(f"transport error: {type(exc).__name__}", retryable=True)
            except FetchError as exc:
                if not exc.retryable:
                    raise
                last = exc
        assert last is not None
        raise last

    async def _once(self, url: str, address: str, accept: str, cfg: FetchConfig,
                    user_agent: str):
        headers = {
            "User-Agent": user_agent,
            "Accept": accept,
            "Accept-Language": "en;q=0.8,*;q=0.5",
        }
        # The asyncio timeout above is the hard cap; these stop a stalled socket sooner.
        timeout = httpx.Timeout(cfg.http_timeout_s, connect=min(10.0, cfg.http_timeout_s))
        async with self._client.stream(
            "GET", url, headers=headers, timeout=timeout, extensions={PIN_EXTENSION: address}
        ) as resp:
            status = resp.status_code
            if status in _REDIRECT_STATUS:
                location = resp.headers.get("location", "")
                if not location:
                    raise FetchError(f"HTTP {status} without Location", retryable=False)
                return urljoin(url, location)
            if status in _RETRY_STATUS:
                error = FetchError(f"HTTP {status}", retryable=True, status=status)
                try:
                    error.retry_after = float(resp.headers.get("retry-after", "0"))  # type: ignore[attr-defined]
                except ValueError:
                    pass
                raise error
            if status >= 400:
                raise FetchError(f"HTTP {status}", retryable=False, status=status)
            chunks: list[bytes] = []
            size = 0
            truncated = False
            async for chunk in resp.aiter_bytes():
                room = cfg.max_bytes - size
                if len(chunk) >= room:
                    chunks.append(chunk[:room])
                    truncated = len(chunk) > room
                    size += room
                    break
                chunks.append(chunk)
                size += len(chunk)
            content_type = resp.headers.get("content-type", "").split(";")[0].strip().lower()
            return status, content_type, b"".join(chunks), truncated, resp.charset_encoding


__all__ = [
    "BlockedURL", "FetchError", "Fetched", "HostBusy", "HttpFetcher", "PinnedTransport", "host_of",
]
