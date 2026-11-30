"""Web source: a bounded breadth-first crawl.

Seeds are the caller's URLs, or the result links of an HTML search page for the
expanded queries. Each page is scored for how primary it looks (few "according
to"-style markers, few hops from a seed) and how well it matches the query
keywords. Links are followed up to ``max_hops``, within a page cap, a per-host
cap and a wall-clock budget. Pages are stored as they arrive, so a crawl that
runs out of time keeps what it has.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from typing import Any
from urllib.parse import parse_qs, urldefrag, urlsplit

from ..net import BlockedURL, FetchError, HostBusy, host_of
from ..sanitize import html_to_text, sanitize_html, sanitize_text
from .base import SourceContext, domain_matches, keyword_relevance, lean_for, make_document

log = logging.getLogger("tectum.fetch.web")

_DERIVATIVE = re.compile(
    r"\b(?:according to|as reported by|reported by|first reported|citing|quoting|"
    r"sources? (?:said|say|told)|told reporters|in a statement to|via)\b",
    re.IGNORECASE,
)
_HTML_TYPES = ("text/html", "application/xhtml+xml")
_TEXT_TYPES = ("text/plain", "text/markdown")
_BATCH = 4
_PER_HOST_PAGES = 5
_FRONTIER_CAP = 200


def primary_score(text: str, hop: int) -> float:
    markers = min(len(_DERIVATIVE.findall(text)) * 0.1, 0.5)
    return round(max(0.0, 1.0 - markers - min(hop * 0.2, 0.6)), 2)


def _skippable(url: str, skip_domains: list[str]) -> bool:
    host = host_of(url)
    return not host or any(domain_matches(host, d) for d in skip_domains)


def search_result_links(body: str, search_url: str, redirect_param: str) -> list[str]:
    """Target URLs from a search response: a JSON ``{"results": [{"url": ..}]}`` body, or
    an HTML results page (unwrapping redirect-style result links)."""
    search_host = host_of(search_url)
    candidates: list[str] = []
    if body.lstrip()[:1] == "{":
        try:
            results = json.loads(body).get("results", [])
        except (ValueError, AttributeError):
            results = []
        candidates = [
            r["url"] for r in results
            if isinstance(r, dict) and isinstance(r.get("url"), str)
        ]
    else:
        candidates = html_to_text(body, search_url, max_links=200).links
    out: list[str] = []
    for link in candidates:
        if not link.startswith(("http://", "https://")):
            continue
        if host_of(link) == search_host or domain_matches(host_of(link), search_host):
            target = parse_qs(urlsplit(link).query).get(redirect_param, [""])[0]
            if not target.startswith(("http://", "https://")) or host_of(target) == search_host:
                continue
            link = target
        link = urldefrag(link).url
        if link not in out:
            out.append(link)
    return out


def search_endpoint(cfg) -> tuple[str, dict[str, str], bool]:
    """(url, extra query parameters, is_bundled) for the search backend in use, or ("", {}, False)."""
    if cfg.search_url.strip():
        return cfg.search_url.strip(), {}, False
    if cfg.bundled_search_url.strip():
        return cfg.bundled_search_url.strip(), {"format": "json"}, True
    return "", {}, False


async def _seeds_from_search(
    ctx: SourceContext, errors: list[str], notes: list[str]
) -> list[str]:
    """Seed URLs from the search backend. ``errors`` are transient; ``notes`` are not."""
    cfg = ctx.cfg
    url, extra, bundled = search_endpoint(cfg)
    if not url:
        notes.append("no seed_urls given and no search backend is configured")
        return []
    queries = [q for q in ctx.payload.get("expanded_queries", []) if isinstance(q, str)][:3]
    seeds: list[str] = []
    for query in queries or [str(ctx.payload.get("query", ""))]:
        if ctx.expired():
            break
        try:
            page = await ctx.fetcher.get(
                url, params={cfg.search_query_param: query, **extra},
                accept="application/json,text/html;q=0.9", source="web",
            )
        except HostBusy:
            raise
        except FetchError as exc:
            if bundled and "cannot resolve" in str(exc):
                # The optional `search` profile is not running: nothing to retry.
                notes.append("no seed_urls given and the bundled search service is not running")
                break
            errors.append(f"search: {exc}")
            continue
        links = search_result_links(page.text(), page.final_url, cfg.search_redirect_param)
        if not links:
            # Typically a consent or bot-check page. Retrying at once would not change it.
            notes.append(f"search returned no result links (HTTP {page.status})")
        for link in links[:5]:
            if link not in seeds:
                seeds.append(link)
    return seeds


async def run(ctx: SourceContext) -> dict[str, Any]:
    cfg = ctx.cfg
    payload = ctx.payload
    max_pages = max(1, min(int(payload.get("max_pages", 15)), 50))
    max_hops = max(0, min(int(payload.get("max_hops", 1)), 3))
    keywords = ctx.keywords
    errors: list[str] = []
    retryable_failure = False

    seeds = [u for u in payload.get("seed_urls") or [] if isinstance(u, str)]
    if not seeds:
        notes: list[str] = []
        seeds = await _seeds_from_search(ctx, errors, notes)
        retryable_failure = bool(errors)
        errors.extend(dict.fromkeys(notes))

    seen: set[str] = set()
    frontier: list[tuple[str, int]] = []
    for url in seeds:
        url = urldefrag(url).url
        if url not in seen and not _skippable(url, cfg.skip_domains):
            seen.add(url)
            frontier.append((url, 0))

    per_host: dict[str, int] = {}
    stored = 0

    async def visit(url: str, hop: int) -> list[str]:
        nonlocal stored, retryable_failure
        try:
            if ctx.robots is not None and not await ctx.robots.allowed(url):
                errors.append(f"{host_of(url)}: disallowed by robots.txt")
                return []
            page = await ctx.fetcher.get(url, source="web")
        except BlockedURL as exc:
            errors.append(f"{host_of(url)}: {exc}")
            return []
        except HostBusy as exc:
            errors.append(str(exc))
            return []
        except FetchError as exc:
            retryable_failure = retryable_failure or exc.retryable
            errors.append(f"{host_of(url)}: {exc}")
            return []
        if page.content_type in _HTML_TYPES or (
            not page.content_type and page.body.lstrip()[:1] == b"<"
        ):
            title, body, links = await asyncio.to_thread(
                sanitize_html,
                page.text(),
                page.final_url,
                max_chars=cfg.max_content_chars,
                mode=cfg.on_injection,
            )
        elif page.content_type in _TEXT_TYPES:
            title, links = "", []
            body = sanitize_text(page.text(), max_chars=cfg.max_content_chars, mode=cfg.on_injection)
        else:
            errors.append(f"{host_of(url)}: unsupported content type {page.content_type[:40]!r}")
            return []
        if not body.text:
            return []
        await ctx.store(
            make_document(
                "web",
                url,
                page,
                title,
                body,
                hop=hop,
                primary_score=primary_score(body.text, hop),
                relevance=keyword_relevance(f"{url} {title} {body.text[:500]}", keywords),
                lean=lean_for(page.final_url, cfg),
            )
        )
        stored += 1
        return links

    while frontier and stored < max_pages and not ctx.expired():
        batch: list[tuple[str, int]] = []
        rest: list[tuple[str, int]] = []
        for url, hop in frontier:
            host = host_of(url)
            if len(batch) < min(_BATCH, max_pages - stored):
                if per_host.get(host, 0) >= _PER_HOST_PAGES:
                    continue  # this host has had its share of the crawl
                per_host[host] = per_host.get(host, 0) + 1
                batch.append((url, hop))
            else:
                rest.append((url, hop))
        frontier = rest
        if not batch:
            break
        results = await asyncio.gather(*(visit(url, hop) for url, hop in batch))
        for (_, hop), links in zip(batch, results):
            if hop >= max_hops:
                continue
            # Links that mention a query keyword are followed first.
            links.sort(key=lambda link: -keyword_relevance(link, keywords) if keywords else 0)
            for link in links:
                if len(frontier) >= _FRONTIER_CAP:
                    break
                if link not in seen and not _skippable(link, cfg.skip_domains):
                    seen.add(link)
                    frontier.append((link, hop + 1))

    if stored == 0 and retryable_failure:
        raise FetchError("; ".join(errors[:3]) or "no pages fetched", retryable=True)
    return {
        "documents": stored,
        "errors": errors[:5],
        "error_count": len(errors),
        "partial": bool(frontier) and stored < max_pages,
    }
