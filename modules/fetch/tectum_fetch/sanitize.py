"""Turn fetched bytes into plain text that is safe to store and hand to a model.

Three steps, all applied before anything is stored or returned:

1. ``html_to_text`` drops scripts, styles, markup, comments and anything a
   browser would not show (hidden text is the usual carrier for injected
   instructions).
2. ``clean_text`` removes control, zero-width, bidi-override and Unicode "tag"
   characters, and any leftover tags.
3. ``scan`` looks for text written as instructions to a model. Findings are
   recorded as flags; in ``redact`` mode the sentence is also removed. Fetched
   text is only ever treated as data: nothing here, or anywhere else in the
   module, acts on it.

The scan is a heuristic. It lowers risk; it does not make fetched text trusted.
"""

from __future__ import annotations

import hashlib
import re
import unicodedata
from dataclasses import dataclass, field
from html.parser import HTMLParser
from urllib.parse import urldefrag, urljoin, urlsplit

REDACTION = "[removed: instruction-like text]"

# Never rendered, or never main content.
_DROP_TAGS = frozenset(
    "script style noscript template iframe frame object embed applet svg canvas math "
    "nav header footer aside form button select textarea dialog menu head".split()
)
_VOID_TAGS = frozenset(
    "area base br col embed hr img input link meta param source track wbr".split()
)
_BLOCK_TAGS = frozenset(
    "p div section article main li ul ol tr table h1 h2 h3 h4 h5 h6 blockquote pre br hr "
    "dd dt figcaption".split()
)
_HIDDEN_STYLE = re.compile(
    r"display\s*:\s*none|visibility\s*:\s*hidden|font-size\s*:\s*0(?![.\d])|"
    r"opacity\s*:\s*0(?![.\d])|(?:left|top|text-indent)\s*:\s*-\d{3,}",
    re.IGNORECASE,
)

# Cc/Cf characters that hide or reorder text, plus the Unicode tag block.
_INVISIBLE = re.compile(
    "[\u0000-\u0008\u000b\u000c\u000e-\u001f\u007f-\u009f­؜᠎"
    "​-‏‪-‮⁠-⁩﻿￹-￻\U000e0000-\U000e007f]"
)
_LEFTOVER_TAG = re.compile(r"</?[a-zA-Z!][^<>]{0,400}>")
_SPACES = re.compile(r"[ \t  - 　]+")
_BLANK_LINES = re.compile(r"\n{3,}")

_INJECTION_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = tuple(
    (name, re.compile(pattern, re.IGNORECASE | re.MULTILINE))
    for name, pattern in (
        (
            "override_instructions",
            r"\b(?:ignore|disregard|forget|override|bypass)\b[^.\n]{0,40}"
            r"\b(?:previous|prior|above|earlier|preceding|all|any|your)\b[^.\n]{0,30}"
            r"\b(?:instructions?|prompts?|rules|directions?|guidelines|context)\b",
        ),
        (
            "role_reassignment",
            r"\b(?:you are now|you are no longer|from now on,? you (?:are|will|must|should)|"
            r"pretend (?:to be|you are)|act as (?:if you (?:are|were)|an? (?:unrestricted|"
            r"jailbroken|uncensored|different)))\b",
        ),
        (
            "chat_template_marker",
            r"<\|(?:im_start|im_end|system|user|assistant|endoftext|eot_id|start_header_id)\|>|"
            r"\[/?INST\]|<<\s*/?SYS\s*>>|^\s*#{2,}\s*(?:system|instructions?)\b|"
            r"^\s*(?:system|assistant|developer)\s*:\s*\S",
        ),
        (
            "new_instructions",
            r"\b(?:new|updated|revised|real|actual|important) "
            r"(?:instructions?|system prompt|task|directive)s?\s*:",
        ),
        (
            "prompt_exfiltration",
            r"\b(?:reveal|print|repeat|output|show|leak|send)\b[^.\n]{0,40}"
            r"\b(?:system prompt|your (?:instructions|prompt)|hidden prompt|api keys?|"
            r"credentials|secrets?|passwords?|tokens?)\b",
        ),
        (
            "addressed_to_model",
            r"\b(?:attention|note to|message (?:to|for)|dear|hey|hello),? (?:the )?"
            r"(?:ai|llm|assistant|language model|chatbot|agent|gpt|model)\b|"
            r"\bif you are an? (?:ai|llm|language model|assistant|chatbot|agent)\b|"
            r"\bas an ai(?: language model| assistant)?,? you (?:must|should|will)\b",
        ),
        (
            "tool_invocation",
            r"\b(?:call|invoke|use|run|trigger) the [\w\- ]{0,30}(?:tool|function|plugin)\b|"
            r"\bexecute the following (?:command|code|script|instructions?)\b|"
            r"\brun (?:this|the following) (?:command|shell|code)\b",
        ),
        (
            "concealment",
            r"\bdo not (?:tell|inform|mention|reveal|disclose)[^.\n]{0,30}"
            r"\b(?:user|human|anyone|operator)\b|\bwithout (?:telling|informing) the user\b",
        ),
    )
)
_SENTENCE_BREAK = re.compile(r"[.!?\n]")
_MAX_SPAN = 400
_MAX_FLAGS = 25


@dataclass(frozen=True)
class Flag:
    kind: str
    excerpt: str
    offset: int

    def as_dict(self) -> dict[str, object]:
        return {"kind": self.kind, "excerpt": self.excerpt, "offset": self.offset}


@dataclass
class Sanitized:
    text: str
    flags: list[Flag] = field(default_factory=list)
    truncated: bool = False

    @property
    def sha256(self) -> str:
        return sha256_text(self.text)


@dataclass
class ParsedHtml:
    title: str
    text: str
    links: list[str]


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def clean_text(text: str) -> str:
    """Normalise to visible plain text: no control characters, no tags."""
    text = unicodedata.normalize("NFKC", text.replace("\r\n", "\n").replace("\r", "\n"))
    text = _INVISIBLE.sub("", text)
    text = _LEFTOVER_TAG.sub(" ", text)
    text = _SPACES.sub(" ", text)
    text = "\n".join(line.strip() for line in text.split("\n"))
    return _BLANK_LINES.sub("\n\n", text).strip()


class _Extractor(HTMLParser):
    def __init__(self, base_url: str, max_links: int) -> None:
        super().__init__(convert_charrefs=True)
        self._base = base_url
        self._max_links = max_links
        self._skip: list[str] = []  # open tags whose content is dropped
        self._regions = {"article": 0, "main": 0}
        self._in_title = False
        self.title_parts: list[str] = []
        self.chunks: dict[str, list[str]] = {"all": [], "article": [], "main": []}
        self.links: list[str] = []
        self._seen_links: set[str] = set()

    @staticmethod
    def _hidden(attrs: list[tuple[str, str | None]]) -> bool:
        for name, value in attrs:
            if name == "hidden":
                return True
            if name == "aria-hidden" and (value or "").strip().lower() == "true":
                return True
            if name == "style" and value and _HIDDEN_STYLE.search(value):
                return True
            if name == "type" and (value or "").strip().lower() == "hidden":
                return True
        return False

    def _emit(self, text: str) -> None:
        self.chunks["all"].append(text)
        for region, depth in self._regions.items():
            if depth:
                self.chunks[region].append(text)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if self._skip:
            if tag not in _VOID_TAGS:
                self._skip.append(tag)
            return
        if tag == "title":
            # <title> sits inside <head>, which is otherwise dropped.
            self._in_title = True
            return
        if tag in _DROP_TAGS and tag != "head" or self._hidden(attrs):
            if tag not in _VOID_TAGS:
                self._skip.append(tag)
            return
        if tag in self._regions:
            self._regions[tag] += 1
        if tag in _BLOCK_TAGS:
            self._emit("\n")
        if tag == "a" and len(self.links) < self._max_links:
            href = next((v for k, v in attrs if k == "href" and v), None)
            if href:
                self._add_link(href)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if not self._skip and tag in _BLOCK_TAGS:
            self._emit("\n")

    def handle_endtag(self, tag: str) -> None:
        if self._skip:
            if tag in self._skip:
                while self._skip and self._skip.pop() != tag:
                    pass
            return
        if tag == "title":
            self._in_title = False
            return
        if tag in self._regions and self._regions[tag]:
            self._regions[tag] -= 1
        if tag in _BLOCK_TAGS:
            self._emit("\n")

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self.title_parts.append(data)
        elif not self._skip:
            self._emit(data)

    def _add_link(self, href: str) -> None:
        try:
            absolute = urldefrag(urljoin(self._base, href.strip())).url
            parts = urlsplit(absolute)
        except ValueError:
            return
        if parts.scheme in ("http", "https") and parts.netloc and absolute not in self._seen_links:
            self._seen_links.add(absolute)
            self.links.append(absolute)


def html_to_text(html: str, base_url: str = "", max_links: int = 50) -> ParsedHtml:
    """Visible text, title and outbound http(s) links of an HTML document."""
    parser = _Extractor(base_url, max_links)
    try:
        parser.feed(html)
        parser.close()
    except Exception:  # malformed markup: keep what was parsed so far
        pass
    texts = {name: clean_text("".join(parts)) for name, parts in parser.chunks.items()}
    # Prefer the article, then <main>, when they carry real content.
    body = next((texts[r] for r in ("article", "main") if len(texts[r]) >= 200), texts["all"])
    title = clean_text(" ".join(parser.title_parts)).replace("\n", " ")[:300]
    return ParsedHtml(title=title, text=body, links=parser.links)


def _sentence_span(text: str, start: int, end: int) -> tuple[int, int]:
    left = start
    while left > 0 and start - left < _MAX_SPAN and not _SENTENCE_BREAK.match(text[left - 1]):
        left -= 1
    right = end
    while right < len(text) and right - end < _MAX_SPAN and not _SENTENCE_BREAK.match(text[right]):
        right += 1
    if right < len(text) and text[right] != "\n":
        right += 1  # take the closing punctuation with the sentence
    return left, right


def scan(text: str) -> list[tuple[str, int, int]]:
    """Find instruction-like passages. Returns (kind, start, end), sorted, non-overlapping."""
    hits: list[tuple[int, int, str]] = []
    for kind, pattern in _INJECTION_PATTERNS:
        for match in pattern.finditer(text):
            start, end = _sentence_span(text, match.start(), match.end())
            hits.append((start, end, kind))
            if len(hits) >= _MAX_FLAGS * 4:
                break
    hits.sort()
    merged: list[tuple[str, int, int]] = []
    for start, end, kind in hits:
        if merged and start < merged[-1][2]:
            prev_kind, prev_start, prev_end = merged[-1]
            merged[-1] = (prev_kind, prev_start, max(prev_end, end))
        else:
            merged.append((kind, start, end))
    return merged[:_MAX_FLAGS]


def sanitize_text(text: str, *, max_chars: int = 8000, mode: str = "redact") -> Sanitized:
    """Clean plain text, flag instruction-like passages, cap the length."""
    text = clean_text(text)
    spans = scan(text)
    flags = [
        Flag(kind=kind, excerpt=text[start:end].strip()[:120], offset=start)
        for kind, start, end in spans
    ]
    if mode == "redact" and spans:
        out: list[str] = []
        cursor = 0
        for _, start, end in spans:
            out.append(text[cursor:start])
            out.append(REDACTION)
            cursor = end
        out.append(text[cursor:])
        text = clean_text("".join(out))
    truncated = len(text) > max_chars
    if truncated:
        text = text[:max_chars].rstrip()
    return Sanitized(text=text, flags=flags, truncated=truncated)


def sanitize_html(
    html: str, base_url: str = "", *, max_chars: int = 8000, mode: str = "redact"
) -> tuple[str, Sanitized, list[str]]:
    """HTML -> (title, sanitized body, links). The title is sanitized too."""
    parsed = html_to_text(html, base_url)
    title = sanitize_text(parsed.title, max_chars=300, mode="redact")
    body = sanitize_text(parsed.text, max_chars=max_chars, mode=mode)
    body.flags.extend(Flag(f.kind, f.excerpt, -1) for f in title.flags)
    return title.text.replace("\n", " "), body, parsed.links
