"""Source fetchers. Each takes a SourceContext and stores Documents as it goes."""

from .base import Document, SourceContext
from . import rss, web, wiki

HANDLERS = {"rss": rss.run, "web": web.run, "wiki": wiki.run}

__all__ = ["Document", "HANDLERS", "SourceContext"]
