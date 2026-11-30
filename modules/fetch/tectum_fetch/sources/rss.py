"""RSS / Atom / RDF feed source. One job fetches one feed."""

from __future__ import annotations

from typing import Any
from urllib.parse import urljoin, urlsplit

from defusedxml import ElementTree

from ..net import FetchError
from ..sanitize import html_to_text, sanitize_text
from .base import SourceContext, keyword_relevance, lean_for, make_document

_SUMMARY_CHARS = 1000


def _local(tag: Any) -> str:
    return tag.rsplit("}", 1)[-1].lower() if isinstance(tag, str) else ""


def _child_text(node, *names: str) -> str:
    for child in node:
        if _local(child.tag) in names and (child.text or "").strip():
            return child.text.strip()
    return ""


def _entry_link(node) -> str:
    fallback = ""
    for child in node:
        if _local(child.tag) != "link":
            continue
        href = child.attrib.get("href")
        if href:  # Atom
            if child.attrib.get("rel", "alternate") == "alternate":
                return href.strip()
            fallback = fallback or href.strip()
        elif (child.text or "").strip():  # RSS
            return child.text.strip()
    return fallback


def parse_feed(data: bytes, feed_url: str) -> list[dict[str, str]]:
    """Entries of a feed as plain dicts. Raises ValueError on something that is not a feed."""
    try:
        root = ElementTree.fromstring(data)
    except Exception as exc:  # defusedxml raises its own types for hostile XML
        raise ValueError(f"not a parseable feed: {type(exc).__name__}") from exc
    entries: list[dict[str, str]] = []
    for node in root.iter():
        if _local(node.tag) not in ("item", "entry"):
            continue
        link = urljoin(feed_url, _entry_link(node))
        if urlsplit(link).scheme not in ("http", "https"):
            continue
        entries.append(
            {
                "url": link,
                "title": _child_text(node, "title"),
                "summary": _child_text(node, "description", "summary", "content", "encoded"),
                "published": _child_text(node, "pubdate", "published", "updated", "date"),
            }
        )
    return entries


async def run(ctx: SourceContext) -> dict[str, Any]:
    feed_url = str(ctx.payload.get("feed_url", ""))
    fetched = await ctx.fetcher.get(
        feed_url, accept="application/rss+xml,application/atom+xml,application/xml;q=0.9,*/*;q=0.5",
        source="rss",
    )
    try:
        entries = parse_feed(fetched.body, fetched.final_url)
    except ValueError as exc:
        raise FetchError(str(exc), retryable=False) from exc

    scored = []
    for entry in entries:
        # Feed fields are HTML fragments from a third party: same treatment as a page.
        title = sanitize_text(html_to_text(entry["title"]).text, max_chars=300, mode="redact")
        body = sanitize_text(
            html_to_text(entry["summary"]).text,
            max_chars=_SUMMARY_CHARS,
            mode=ctx.cfg.on_injection,
        )
        body.flags.extend(title.flags)
        relevance = keyword_relevance(f"{title.text} {body.text}", ctx.keywords)
        scored.append((relevance, entry, title.text.replace("\n", " "), body))
    # Stable sort: most relevant first, feed order (newest first) within a tie.
    scored.sort(key=lambda item: -item[0])

    stored = 0
    for relevance, entry, title, body in scored[: ctx.cfg.rss_entries_per_feed]:
        await ctx.store(
            make_document(
                "rss",
                entry["url"],
                fetched,
                title,
                body,
                final_url=entry["url"],
                relevance=relevance,
                primary_score=0.7,
                lean=lean_for(entry["url"], ctx.cfg),
                published=sanitize_text(entry["published"], max_chars=80).text,
                meta={"feed_url": feed_url},
            )
        )
        stored += 1
    return {"documents": stored, "entries_seen": len(entries)}
