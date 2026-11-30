"""Turn untrusted HTML into bounded plain text."""

from __future__ import annotations

import html
import re
from html.parser import HTMLParser

_BLOCK = {"p", "div", "br", "li", "ul", "ol", "h1", "h2", "h3", "h4", "h5", "h6", "tr", "section"}


class _TextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self._skip += 1
        elif tag in _BLOCK:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in ("script", "style") and self._skip:
            self._skip -= 1
        elif tag in _BLOCK:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self._skip:
            self.parts.append(data)


def html_to_text(raw: str | None) -> str | None:
    if not raw:
        return None
    # Greenhouse double-escapes its HTML (&lt;p&gt;), so unescape first.
    if "&lt;" in raw:
        raw = html.unescape(raw)
    p = _TextExtractor()
    p.feed(raw)
    return clean_text("".join(p.parts))


def clean_text(s: str | None) -> str | None:
    if not s:
        return None
    s = s.replace("\xa0", " ")
    s = re.sub(r"[ \t]+", " ", s)
    s = re.sub(r"\s*\n\s*", "\n", s)
    return s.strip() or None


def truncate(s: str | None, limit: int) -> str | None:
    if s is None or len(s) <= limit:
        return s
    return s[:limit].rstrip() + " […truncated]"
