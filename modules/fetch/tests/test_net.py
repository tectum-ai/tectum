import asyncio

import httpx
import pytest

from tectum_fetch.net import PIN_EXTENSION, BlockedURL, FetchError, HttpFetcher, PinnedTransport
from tectum_fetch.ratelimit import HostBusy, MemoryHostGate

from tectum_fetch.testing import make_config, make_fetcher, no_sleep, public_resolver


async def test_get_returns_body_hash_and_provenance():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["user-agent"] == "TectumFetch/0.1"
        return httpx.Response(200, text="<p>hi</p>", headers={"content-type": "text/html; charset=utf-8"})

    fetcher = make_fetcher(make_config(), handler)
    page = await fetcher.get("https://a.test/x")
    assert (page.status, page.content_type, page.text()) == (200, "text/html", "<p>hi</p>")
    assert len(page.raw_sha256) == 64 and page.final_url == "https://a.test/x"
    assert page.fetched_at.tzinfo is not None
    await fetcher.aclose()


async def test_transient_failures_are_retried_up_to_the_cap_with_backoff():
    calls = []
    sleeps = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(503)

    async def record_sleep(seconds):
        sleeps.append(seconds)

    cfg = make_config(TECTUM_FETCH__HTTP_RETRIES="2", TECTUM_FETCH__HTTP_BACKOFF_BASE_S="1",
                      TECTUM_FETCH__HTTP_BACKOFF_CAP_S="1.5")
    fetcher = HttpFetcher(cfg, MemoryHostGate(cfg, sleep=no_sleep),
                          transport=httpx.MockTransport(handler), resolver=public_resolver,
                          sleep=record_sleep)
    with pytest.raises(FetchError) as err:
        await fetcher.get("https://a.test/")
    assert err.value.retryable and len(calls) == 3 and len(sleeps) == 2
    assert all(0 < s <= 1.5 for s in sleeps)
    await fetcher.aclose()


async def test_retry_then_success_and_no_retry_on_404():
    answers = [httpx.Response(502), httpx.ConnectError("reset"), httpx.Response(200, text="ok")]

    def flaky(request):
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    fetcher = make_fetcher(make_config(), flaky)
    assert (await fetcher.get("https://a.test/")).text() == "ok"
    await fetcher.aclose()

    hits = []
    fetcher = make_fetcher(make_config(), lambda r: (hits.append(1), httpx.Response(404))[1])
    with pytest.raises(FetchError) as err:
        await fetcher.get("https://a.test/")
    assert not err.value.retryable and len(hits) == 1
    await fetcher.aclose()


async def test_hard_timeout_covers_a_stalled_response():
    async def stall(request):
        await asyncio.sleep(30)
        return httpx.Response(200)

    cfg = make_config(TECTUM_FETCH__HTTP_TIMEOUT_S="0.05", TECTUM_FETCH__HTTP_RETRIES="1")
    fetcher = make_fetcher(cfg, stall)
    started = asyncio.get_running_loop().time()
    with pytest.raises(FetchError, match="timed out") as err:
        await fetcher.get("https://slow.test/")
    assert err.value.retryable and asyncio.get_running_loop().time() - started < 2
    await fetcher.aclose()


async def test_body_is_capped():
    fetcher = make_fetcher(make_config(TECTUM_FETCH__MAX_BYTES="2048"),
                           lambda r: httpx.Response(200, content=b"x" * 50_000))
    page = await fetcher.get("https://big.test/")
    assert len(page.body) == 2048 and page.truncated
    await fetcher.aclose()


@pytest.mark.parametrize("url", [
    "http://127.0.0.1/", "http://localhost.internal.test/", "http://10.1.2.3:8080/x",
    "http://169.254.169.254/latest/meta-data", "http://[::1]/", "http://[::ffff:10.0.0.1]/",
    "ftp://a.test/", "file:///etc/passwd", "https://user:pw@a.test/", "http:///nohost",
    "http://0.0.0.0/", "http://192.168.1.1/",
])
async def test_private_and_odd_urls_are_blocked_before_any_request(url):
    def explode(request):
        raise AssertionError("request must not be sent")

    fetcher = make_fetcher(make_config(), explode)
    with pytest.raises(BlockedURL):
        await fetcher.get(url)
    await fetcher.aclose()


async def test_redirects_are_followed_but_rechecked():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "a.test":
            return httpx.Response(302, headers={"location": "https://b.test/final"})
        if request.url.host == "b.test":
            return httpx.Response(200, text="done")
        if request.url.host == "evil.test":
            return httpx.Response(301, headers={"location": "http://127.0.0.1:5432/"})
        if request.url.host == "loop.test":
            return httpx.Response(302, headers={"location": "https://loop.test/again"})
        raise AssertionError(request.url)

    fetcher = make_fetcher(make_config(), handler)
    page = await fetcher.get("https://a.test/start")
    assert (page.url, page.final_url, page.text()) == ("https://a.test/start", "https://b.test/final", "done")
    with pytest.raises(BlockedURL):
        await fetcher.get("https://evil.test/")
    with pytest.raises(FetchError, match="too many redirects"):
        await fetcher.get("https://loop.test/")
    await fetcher.aclose()


async def test_private_hosts_allowed_only_when_configured():
    fetcher = make_fetcher(make_config(TECTUM_FETCH__ALLOW_PRIVATE_HOSTS="true"),
                           lambda r: httpx.Response(200, text="lan"))
    assert (await fetcher.get("http://10.1.2.3/")).text() == "lan"
    await fetcher.aclose()


async def test_memory_gate_spaces_requests_per_host_and_reports_long_queues():
    now = [0.0]
    waits = []

    async def fake_sleep(seconds):
        waits.append(round(seconds, 3))
        now[0] += seconds

    cfg = make_config(TECTUM_FETCH__PER_HOST_RPS="2", TECTUM_FETCH__RATE_WAIT_MAX_S="1.2")
    gate = MemoryHostGate(cfg, sleep=fake_sleep, clock=lambda: now[0])
    assert await gate.acquire("a.test") == 0
    assert await gate.acquire("b.test") == 0  # other hosts are independent
    await gate.acquire("a.test")
    await gate.acquire("A.test")
    assert waits == [0.5, 0.5]
    now[0] = 0.0  # pretend three callers arrive at once behind a full queue
    gate._next_free["a.test"] = 5.0
    with pytest.raises(HostBusy) as busy:
        await gate.acquire("a.test")
    assert busy.value.retry_in_s == 5.0


async def test_requests_carry_the_checked_address_for_pinning():
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.url.host, request.extensions.get(PIN_EXTENSION)))
        if request.url.host == "a.test":
            return httpx.Response(302, headers={"location": "https://b.test/"})
        return httpx.Response(200, text="ok")

    resolutions = {"a.test": ["2001:4860:4860::8888", "93.184.216.34"], "b.test": ["1.1.1.1"]}

    async def resolver(host):
        return resolutions[host]

    cfg = make_config()
    fetcher = HttpFetcher(cfg, MemoryHostGate(cfg, sleep=no_sleep),
                          transport=httpx.MockTransport(handler), resolver=resolver, sleep=no_sleep)
    await fetcher.get("https://a.test/")
    # IPv4 preferred; each redirect hop is pinned to its own checked address.
    assert seen == [("a.test", "93.184.216.34"), ("b.test", "1.1.1.1")]
    await fetcher.aclose()


async def test_rebinding_resolver_cannot_move_the_connection():
    """The name is resolved once per hop. A resolver that answers with a public address
    first and a private one afterwards (DNS rebinding) is only ever asked once, and the
    connection goes to the address that passed the check."""
    answers = [["93.184.216.34"], ["127.0.0.1"], ["127.0.0.1"]]
    asked = []

    async def rebinding(host):
        asked.append(host)
        return answers.pop(0)

    pinned = []

    def handler(request):
        pinned.append(request.extensions.get(PIN_EXTENSION))
        return httpx.Response(200, text="ok")

    cfg = make_config()
    fetcher = HttpFetcher(cfg, MemoryHostGate(cfg, sleep=no_sleep),
                          transport=httpx.MockTransport(handler), resolver=rebinding, sleep=no_sleep)
    await fetcher.get("http://rebind.test/")
    assert asked == ["rebind.test"] and pinned == ["93.184.216.34"]
    with pytest.raises(BlockedURL):  # the next fetch sees the private answer and is refused
        await fetcher.get("http://rebind.test/")
    await fetcher.aclose()


async def test_mixed_public_and_private_answers_are_refused():
    async def resolver(host):
        return ["93.184.216.34", "10.0.0.1"]

    cfg = make_config()
    fetcher = HttpFetcher(cfg, MemoryHostGate(cfg, sleep=no_sleep),
                          transport=httpx.MockTransport(lambda r: httpx.Response(200)),
                          resolver=resolver, sleep=no_sleep)
    with pytest.raises(BlockedURL):
        await fetcher.get("http://mixed.test/")
    await fetcher.aclose()


async def test_pinned_transport_connects_to_the_address_and_keeps_host_and_sni():
    captured = []

    class Inner(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request):
            captured.append(request)
            return httpx.Response(200, text="ok")

    client = httpx.AsyncClient(transport=PinnedTransport(Inner()))
    await client.get("https://site.test:8443/p?q=1", extensions={PIN_EXTENSION: "93.184.216.34"})
    await client.get("http://six.test/", extensions={PIN_EXTENSION: "2606:2800:220:1::1"})
    await client.get("http://plain.test/x")
    tls, six, plain = captured
    assert str(tls.url) == "https://93.184.216.34:8443/p?q=1"
    assert tls.headers["host"] == "site.test:8443" and tls.extensions["sni_hostname"] == "site.test"
    assert six.url.host == "2606:2800:220:1::1" and six.headers["host"] == "six.test"
    assert "sni_hostname" not in six.extensions
    assert str(plain.url) == "http://plain.test/x"  # nothing to pin: left alone
    await client.aclose()


# ── robots.txt ────────────────────────────────────────────────────────────────

ROBOTS = """User-agent: *
Disallow: /private/
Crawl-delay: 1

User-agent: TectumFetch
Disallow: /no-tectum/
Allow: /
"""


def robots_site(status_by_host):
    hits = []

    def handler(request: httpx.Request) -> httpx.Response:
        hits.append(f"{request.url.host}{request.url.path}")
        if request.url.path == "/robots.txt":
            status = status_by_host.get(request.url.host, 200)
            if status == "down":
                raise httpx.ConnectError("refused")
            return httpx.Response(status, text=ROBOTS if status == 200 else "nope")
        return httpx.Response(200, text="<p>page</p>", headers={"content-type": "text/html"})

    return handler, hits


async def test_robots_rules_are_obeyed_and_cached_per_host():
    from tectum_fetch.robots import RobotsCache, product_token

    assert product_token("TectumFetch/0.2 (+https://example.org/contact)") == "TectumFetch"
    handler, hits = robots_site({})
    now = [0.0]
    cfg = make_config(TECTUM_FETCH__HTTP_RETRIES="0", TECTUM_FETCH__OBEY_ROBOTS="true")
    fetcher = make_fetcher(cfg, handler)
    robots = RobotsCache(fetcher, cfg, clock=lambda: now[0])
    # Our own group applies, not the * group.
    assert await robots.allowed("https://a.test/private/x") is True
    assert await robots.allowed("https://a.test/no-tectum/x") is False
    assert await robots.allowed("https://a.test/story") is True
    assert hits == ["a.test/robots.txt"]  # one fetch for three questions
    assert await robots.allowed("https://b.test/no-tectum/") is False
    assert await robots.allowed("http://a.test/no-tectum/") is False  # another origin: own file
    assert hits.count("a.test/robots.txt") == 2 and hits.count("b.test/robots.txt") == 1
    now[0] = 3601.0
    await robots.allowed("https://a.test/story")
    assert hits.count("a.test/robots.txt") == 3  # re-read after robots_cache_s
    await fetcher.aclose()


async def test_robots_missing_allows_and_unreachable_disallows():
    from tectum_fetch.robots import RobotsCache

    handler, hits = robots_site({"none.test": 404, "gone.test": 410, "broken.test": 503,
                                 "off.test": "down", "forbidden.test": 403})
    cfg = make_config(TECTUM_FETCH__HTTP_RETRIES="0", TECTUM_FETCH__OBEY_ROBOTS="true")
    fetcher = make_fetcher(cfg, handler)
    now = [0.0]
    robots = RobotsCache(fetcher, cfg, clock=lambda: now[0])
    for host in ("none.test", "gone.test", "forbidden.test"):  # 4xx: no rules
        assert await robots.allowed(f"https://{host}/x") is True
    for host in ("broken.test", "off.test"):  # 5xx or no answer: nothing allowed for now
        assert await robots.allowed(f"https://{host}/x") is False
    now[0] = 301.0  # ...and asked again a few minutes later, not an hour later
    await robots.allowed("https://broken.test/x")
    assert hits.count("broken.test/robots.txt") == 2 and hits.count("none.test/robots.txt") == 1
    with pytest.raises(BlockedURL):  # a private target is refused as such, not cached as a rule
        await robots.allowed("http://10.0.0.8/x")
    off = RobotsCache(fetcher, make_config(TECTUM_FETCH__OBEY_ROBOTS="false"))
    assert await off.allowed("https://broken.test/x") is True
    await fetcher.aclose()


async def test_crawler_skips_pages_robots_disallows():
    import time

    from tectum_fetch.robots import RobotsCache
    from tectum_fetch.sources import SourceContext, web

    handler, hits = robots_site({})
    cfg = make_config(TECTUM_FETCH__OBEY_ROBOTS="true")
    fetcher = make_fetcher(cfg, handler)
    stored = []

    async def store(doc):
        stored.append(doc.url)

    ctx = SourceContext(cfg=cfg(), fetcher=fetcher, store=store, deadline=time.monotonic() + 30,
                        robots=RobotsCache(fetcher, cfg),
                        payload={"source": "web", "max_hops": 0, "seed_urls": [
                            "https://a.test/story", "https://a.test/no-tectum/secret"]})
    result = await web.run(ctx)
    assert stored == ["https://a.test/story"]
    assert result["errors"] == ["a.test: disallowed by robots.txt"]
    assert "a.test/no-tectum/secret" not in hits
    await fetcher.aclose()


# ── Crawl-delay ───────────────────────────────────────────────────────────────


def delay_site(robots_by_host):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            text = robots_by_host.get(request.url.host)
            return httpx.Response(200, text=text) if text is not None else httpx.Response(404)
        return httpx.Response(200, text="<p>page</p>", headers={"content-type": "text/html"})

    return handler


async def crawl(cfg, robots_by_host, urls):
    """Fetch `urls` in order through robots + the in-memory gate; return {host: [gaps between
    the starts of consecutive page requests]} on a fake clock."""
    from tectum_fetch.ratelimit import MemoryHostGate
    from tectum_fetch.robots import RobotsCache

    now, starts = [0.0], {}

    async def sleep(seconds):
        now[0] += seconds

    gate = MemoryHostGate(cfg, sleep=sleep, clock=lambda: now[0])
    fetcher = make_fetcher(cfg, delay_site(robots_by_host), gate=gate)
    robots = RobotsCache(fetcher, cfg, clock=lambda: now[0])
    for url in urls:
        assert await robots.allowed(url)
        await fetcher.get(url)
        starts.setdefault(httpx.URL(url).host, []).append(now[0])
    gaps = {h: [round(b - a, 3) for a, b in zip(t, t[1:])] for h, t in starts.items()}
    return gaps, robots


async def test_crawl_delay_is_honoured_per_host_up_to_the_cap():
    cfg = make_config(TECTUM_FETCH__OBEY_ROBOTS="true", TECTUM_FETCH__PER_HOST_RPS="2",
                      TECTUM_FETCH__RATE_WAIT_MAX_S="600")
    sites = {
        "slow.test": "User-agent: *\nCrawl-delay: 4\n",
        "greedy.test": "User-agent: *\nCrawl-delay: 120\n",          # more than we will give
        "ours.test": "User-agent: *\nCrawl-delay: 9\n\nUser-agent: TectumFetch\nCrawl-delay: 3\n",
        "plain.test": "User-agent: *\nDisallow: /x/\n",
        "fast.test": "User-agent: *\nCrawl-delay: 0\n",
    }
    urls = [f"https://{h}/p{i}" for h in [*sites, "norobots.test"] for i in range(3)]
    gaps, robots = await crawl(cfg, sites, urls)
    assert gaps["slow.test"] == [4.0, 4.0]
    assert gaps["greedy.test"] == [10.0, 10.0]          # capped at crawl_delay_max_s
    assert gaps["ours.test"] == [3.0, 3.0]              # the group that names us wins
    # no Crawl-delay: the configured rate (2 a second) and nothing slower
    assert gaps["plain.test"] == gaps["fast.test"] == gaps["norobots.test"] == [0.5, 0.5]
    assert robots.crawl_delays == {"slow.test": 4.0, "greedy.test": 10.0, "ours.test": 3.0,
                                   "plain.test": 0.0, "fast.test": 0.0}


async def test_crawl_delay_never_speeds_fetching_up_and_the_cap_is_configurable():
    slow_default = make_config(TECTUM_FETCH__OBEY_ROBOTS="true", TECTUM_FETCH__PER_HOST_RPS="0.2",
                               TECTUM_FETCH__RATE_WAIT_MAX_S="600")
    gaps, _ = await crawl(slow_default, {"a.test": "User-agent: *\nCrawl-delay: 1\n"},
                          [f"https://a.test/p{i}" for i in range(3)])
    assert gaps["a.test"] == [5.0, 5.0]                 # our own limit is already slower

    for cap, expected in (("30", 20.0), ("0", 1.0)):    # raised cap; 0 = ignore Crawl-delay
        cfg = make_config(TECTUM_FETCH__OBEY_ROBOTS="true", TECTUM_FETCH__PER_HOST_RPS="1",
                          TECTUM_FETCH__CRAWL_DELAY_MAX_S=cap, TECTUM_FETCH__RATE_WAIT_MAX_S="600")
        gaps, robots = await crawl(cfg, {"a.test": "User-agent: *\nCrawl-delay: 20\n"},
                                   [f"https://a.test/p{i}" for i in range(2)])
        assert gaps["a.test"] == [expected]

    off = make_config(TECTUM_FETCH__OBEY_ROBOTS="false", TECTUM_FETCH__PER_HOST_RPS="1",
                      TECTUM_FETCH__RATE_WAIT_MAX_S="600")
    gaps, _ = await crawl(off, {"a.test": "User-agent: *\nCrawl-delay: 8\n"},
                          [f"https://a.test/p{i}" for i in range(2)])
    assert gaps["a.test"] == [1.0]                      # robots off: the file is never read


async def test_a_delay_longer_than_the_wait_limit_defers_instead_of_blocking_a_worker():
    from tectum_fetch.ratelimit import HostBusy

    cfg = make_config(TECTUM_FETCH__OBEY_ROBOTS="true", TECTUM_FETCH__PER_HOST_RPS="1",
                      TECTUM_FETCH__RATE_WAIT_MAX_S="5")
    with pytest.raises(HostBusy):                       # third request would wait 2 x 8 s
        await crawl(cfg, {"a.test": "User-agent: *\nCrawl-delay: 8\n"},
                    [f"https://a.test/p{i}" for i in range(3)])
