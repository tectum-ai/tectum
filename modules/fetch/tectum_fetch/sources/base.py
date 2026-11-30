from __future__ import annotations

import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Awaitable, Callable

from ..config import FetchConfig
from ..labels import label_for, labels_for
from ..net import Fetched, HttpFetcher
from ..sanitize import Sanitized


@dataclass
class Document:
    source_type: str
    url: str
    final_url: str
    title: str
    content: str
    content_sha256: str
    raw_sha256: str
    fetched_at: datetime
    http_status: int | None = None
    hop: int = 0
    primary_score: float | None = None
    relevance: float | None = None
    lean: str = "unknown"
    published: str = ""
    flags: list[dict[str, Any]] = field(default_factory=list)
    meta: dict[str, Any] = field(default_factory=dict)


@dataclass
class SourceContext:
    cfg: FetchConfig
    fetcher: HttpFetcher
    payload: dict[str, Any]
    store: Callable[[Document], Awaitable[None]]
    deadline: float  # time.monotonic() value after which the source stops starting work
    robots: Any = None  # RobotsCache, or None to skip the check

    def expired(self) -> bool:
        return time.monotonic() >= self.deadline

    @property
    def keywords(self) -> list[str]:
        return [str(k) for k in self.payload.get("keywords", []) if isinstance(k, str)]


def domain_matches(host: str, domain: str) -> bool:
    host = host.lower().removeprefix("www.")
    domain = domain.lower().removeprefix("www.")
    return host == domain or host.endswith("." + domain)


def lean_for(url: str, cfg: FetchConfig) -> str:
    """The bias label for a URL under fetch.bias_labels (+ lean_map); 'unknown' if none."""
    return label_for(url, labels_for(cfg))


def keyword_relevance(text: str, keywords: list[str]) -> float:
    """Share of the query keywords present in the text; 0.5 when there are none to test."""
    if not keywords:
        return 0.5
    haystack = text.lower()
    return round(sum(1 for k in keywords if k.lower() in haystack) / len(keywords), 2)


def make_document(
    source_type: str,
    url: str,
    fetched: Fetched,
    title: str,
    body: Sanitized,
    **extra: Any,
) -> Document:
    meta = dict(extra.pop("meta", {}))
    meta["fetched_from"] = fetched.final_url
    if fetched.truncated or body.truncated:
        meta["truncated"] = True
    return Document(
        source_type=source_type,
        url=url,
        final_url=extra.pop("final_url", fetched.final_url),
        title=title[:300],
        content=body.text,
        content_sha256=body.sha256,
        raw_sha256=fetched.raw_sha256,
        fetched_at=fetched.fetched_at,
        http_status=fetched.status,
        flags=[f.as_dict() for f in body.flags],
        meta=meta,
        **extra,
    )
