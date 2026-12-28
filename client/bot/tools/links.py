"""Bounded extraction and request-scoped collection of http(s) source links."""

from __future__ import annotations

import contextvars
import re
from contextlib import contextmanager

MAX_LINKS = 5
MAX_URL_CHARS = 2048
_MAX_COLLECTED_LINKS = 50

_MD_LINK = re.compile(r"\[[^\]]*\]\(\s*<?(https?://[^)\s>]+)>?\s*\)", re.IGNORECASE)
_BARE_URL = re.compile(r"https?://[^\s<>\"'`\]\)]+", re.IGNORECASE)
_TRAILING = ".,;:!?]}'\""

_TOOL_LINKS: contextvars.ContextVar[list[str] | None] = contextvars.ContextVar(
    "dorf_tool_links", default=None
)


def _clean_url(value) -> str:
    if not isinstance(value, str):
        return ""
    url = value.strip()
    while url and url[-1] in _TRAILING:
        url = url[:-1]
    if not url.lower().startswith(("http://", "https://")):
        return ""
    if len(url) > MAX_URL_CHARS or any(ch.isspace() for ch in url):
        return ""
    return url


@contextmanager
def collect_tool_links():
    """Collect source links recorded by tools during one request."""
    links: list[str] = []
    token = _TOOL_LINKS.set(links)
    try:
        yield links
    finally:
        _TOOL_LINKS.reset(token)


def record_tool_link(url) -> None:
    """Record one source link for the active request, if any."""
    links = _TOOL_LINKS.get()
    if links is None:
        return
    cleaned = _clean_url(url)
    if cleaned and len(links) < _MAX_COLLECTED_LINKS:
        links.append(cleaned)


def extract_links(text, extra=(), *, max_links: int = MAX_LINKS) -> list[str]:
    """Return de-duplicated bounded http(s) links from text and tool results."""
    try:
        limit = max(0, min(MAX_LINKS, int(max_links)))
    except (TypeError, ValueError, OverflowError):
        limit = MAX_LINKS
    if limit == 0:
        return []

    seen: set[str] = set()
    links: list[str] = []

    def _add(url) -> None:
        cleaned = _clean_url(url)
        if not cleaned:
            return
        key = cleaned.casefold()
        if key in seen:
            return
        seen.add(key)
        links.append(cleaned)

    if isinstance(text, str):
        matches: list[tuple[int, str]] = []
        for match in _MD_LINK.finditer(text):
            matches.append((match.start(), match.group(1)))
        for match in _BARE_URL.finditer(text):
            matches.append((match.start(), match.group(0)))
        for _position, url in sorted(matches, key=lambda item: item[0]):
            if len(links) >= limit:
                break
            _add(url)

    for url in extra or ():
        if len(links) >= limit:
            break
        _add(url)
    return links[:limit]
