"""Wiki source: search a MediaWiki action API, store the lead text of the top articles."""

from __future__ import annotations

import json
from typing import Any

from ..net import FetchError
from ..sanitize import sanitize_text
from .base import SourceContext, keyword_relevance, lean_for, make_document


def _json(body: bytes) -> dict[str, Any]:
    try:
        data = json.loads(body)
    except ValueError as exc:
        raise FetchError("wiki API returned invalid JSON", retryable=True) from exc
    if not isinstance(data, dict):
        raise FetchError("wiki API returned an unexpected shape", retryable=False)
    return data


async def run(ctx: SourceContext) -> dict[str, Any]:
    api = ctx.cfg.wiki_api_url.strip()
    if not api:
        return {"documents": 0, "skipped": "wiki_api_url is empty"}
    query = str(ctx.payload.get("query", ""))

    found = _json(
        (
            await ctx.fetcher.get(
                api,
                params={
                    "action": "query",
                    "list": "search",
                    "srsearch": query,
                    "srlimit": str(ctx.cfg.wiki_max_articles),
                    "format": "json",
                    "formatversion": "2",
                },
                accept="application/json",
                source="wiki",
            )
        ).body
    )
    hits = found.get("query", {}).get("search", [])
    titles = [h["title"] for h in hits if isinstance(h, dict) and isinstance(h.get("title"), str)]
    if not titles:
        return {"documents": 0}

    fetched = await ctx.fetcher.get(
        api,
        params={
            "action": "query",
            "prop": "extracts|info",
            "exintro": "1",
            "explaintext": "1",
            "exlimit": "max",
            "inprop": "url",
            "redirects": "1",
            "titles": "|".join(titles),
            "format": "json",
            "formatversion": "2",
        },
        accept="application/json",
        source="wiki",
    )
    pages = _json(fetched.body).get("query", {}).get("pages", [])
    rank = {title: index for index, title in enumerate(titles)}

    stored = 0
    for page in pages if isinstance(pages, list) else []:
        if not isinstance(page, dict) or page.get("missing") or not page.get("extract"):
            continue
        title = sanitize_text(str(page.get("title", "")), max_chars=300).text
        body = sanitize_text(
            str(page["extract"]), max_chars=ctx.cfg.max_content_chars, mode=ctx.cfg.on_injection
        )
        url = str(page.get("canonicalurl") or page.get("fullurl") or "")
        if not url.startswith(("http://", "https://")) or not body.text:
            continue
        await ctx.store(
            make_document(
                "wiki",
                url,
                fetched,
                title,
                body,
                final_url=url,
                primary_score=0.9,
                relevance=keyword_relevance(f"{title} {body.text[:500]}", ctx.keywords),
                lean=lean_for(url, ctx.cfg),
                meta={"search_rank": rank.get(str(page.get("title")), len(titles))},
            )
        )
        stored += 1
    return {"documents": stored}
