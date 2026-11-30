"""robots.txt for crawled pages (RFC 9309).

Before the crawler reads a page it asks here whether the site allows it. The
answer for a host is fetched once, through the same checked, pinned and
rate-limited HTTP layer as everything else, and remembered for
``robots_cache_s``. Outcomes of fetching ``/robots.txt``:

* 2xx          -> the file's rules apply
* 4xx          -> no rules: everything is allowed ("unavailable")
* 5xx, timeout,
  network error-> nothing is allowed until the next try ("unreachable")

A ``Crawl-delay`` in the group that applies to us is honoured for that host, up to
``crawl_delay_max_s``: the fetcher then leaves at least that long between its
requests there, across all workers (it is passed to the shared per-host gate). It
never makes fetching faster than ``per_host_rps``. A site asking for more than the
cap gets the cap; the standard library's parser reads whole seconds only.

Only crawled pages are checked. Endpoints the operator configured by hand (the
wiki API, the search service, RSS feeds) are machine interfaces the operator
chose to call, not pages found by crawling.
"""

from __future__ import annotations

import logging
import re
import time
from typing import Callable
from urllib.parse import urlsplit
from urllib.robotparser import RobotFileParser

from .config import FetchConfig
from .net import BlockedURL, FetchError, HostBusy, HttpFetcher

log = logging.getLogger("tectum.fetch.robots")

_MAX_ROBOTS_BYTES = 500_000  # RFC 9309 asks crawlers to read at least 500 KiB
_MAX_HOSTS = 2000
_FAIL_RETRY_S = 300.0


def product_token(user_agent: str) -> str:
    """`TectumFetch/0.2 (+contact)` -> `TectumFetch`: what robots.txt groups are matched on."""
    match = re.match(r"[A-Za-z][A-Za-z0-9_-]*", user_agent.strip())
    return match.group(0) if match else "*"


class RobotsCache:
    def __init__(
        self,
        fetcher: HttpFetcher,
        config: Callable[[], FetchConfig],
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._fetcher = fetcher
        self._config = config
        self._clock = clock
        # origin -> (expires, parser | True (allow all) | False (allow nothing))
        self._rules: dict[str, tuple[float, RobotFileParser | bool]] = {}
        self.crawl_delays: dict[str, float] = {}   # host -> seconds applied (0 = none asked)

    async def allowed(self, url: str) -> bool:
        cfg = self._config()
        if not cfg.obey_robots:
            return True
        parts = urlsplit(url)
        origin = f"{parts.scheme}://{parts.netloc}".lower()
        cached = self._rules.get(origin)
        if cached is None or cached[0] <= self._clock():
            cached = await self._load(origin, cfg)
            if len(self._rules) >= _MAX_HOSTS:
                self._rules.pop(next(iter(self._rules)))
            self._rules[origin] = cached
        rules = cached[1]
        if isinstance(rules, bool):
            return rules
        return rules.can_fetch(product_token(cfg.user_agent), url)

    async def _load(self, origin: str, cfg: FetchConfig) -> tuple[float, RobotFileParser | bool]:
        ttl = cfg.robots_cache_s
        try:
            page = await self._fetcher.get(f"{origin}/robots.txt", accept="text/plain,*/*;q=0.5",
                                           source="web")  # only the web source crawls
        except (BlockedURL, HostBusy):
            raise  # not a statement about robots; the page fetch will say the same
        except FetchError as exc:
            status = getattr(exc, "status", None)
            if status is not None and 400 <= status < 500:
                return self._clock() + ttl, True
            log.info("robots.txt unreachable; skipping host for now",
                     extra={"host": urlsplit(origin).hostname, "reason": str(exc)[:80]})
            return self._clock() + min(ttl, _FAIL_RETRY_S), False
        parser = RobotFileParser()
        parser.parse(page.body[:_MAX_ROBOTS_BYTES].decode("utf-8", errors="replace").splitlines())
        self._apply_crawl_delay(origin, parser, cfg)
        return self._clock() + ttl, parser

    def _apply_crawl_delay(self, origin: str, parser: RobotFileParser, cfg: FetchConfig) -> None:
        host = urlsplit(origin).hostname or ""
        try:
            asked = float(parser.crawl_delay(product_token(cfg.user_agent)) or 0.0)
        except (TypeError, ValueError):
            asked = 0.0
        delay = min(asked, cfg.crawl_delay_max_s) if cfg.crawl_delay_max_s > 0 else 0.0
        self.crawl_delays[host] = delay
        if len(self.crawl_delays) > _MAX_HOSTS:
            self.crawl_delays.pop(next(iter(self.crawl_delays)))
        self._fetcher.set_host_interval(host, delay)
        if delay > 0:
            log.info("honouring Crawl-delay", extra={
                "host": host, "asked_s": asked, "applied_s": delay, "capped": asked > delay})
