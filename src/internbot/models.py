"""Normalized posting shape shared by every fetcher."""

from __future__ import annotations

import re
from dataclasses import dataclass, field

_SEASON_WORDS = r"(?:summer|fall|autumn|winter|spring)"
_NOISE = re.compile(rf"\b(?:{_SEASON_WORDS}|20\d\d|intern(?:ship)?s?|co-?op)\b", re.I)


@dataclass(frozen=True)
class Posting:
    """A job posting. Every text field is UNTRUSTED data from the web."""

    source: str  # "simplify" | "greenhouse:<slug>" | "lever:<slug>" | "ashby:<slug>"
    external_id: str
    company: str
    title: str
    url: str
    active: bool = True
    locations: tuple[str, ...] = ()
    terms: tuple[str, ...] = ()  # e.g. ("Summer 2027",); empty = unknown
    degrees: tuple[str, ...] = ()  # e.g. ("Bachelor's", "Master's"); empty = unknown
    sponsorship: str | None = None
    category: str | None = None
    description: str | None = None  # plain text
    posted_at: str | None = None  # ISO 8601
    extra: dict = field(default_factory=dict, compare=False)


def _norm(s: str) -> str:
    return " ".join(re.sub(r"[^a-z0-9+#]+", " ", s.lower()).split())


def dedup_key(company: str, title: str) -> str:
    """Company+title, ignoring case, punctuation, season/year and 'intern' noise."""
    return f"{_norm(company)}|{_norm(_NOISE.sub(' ', title))}"
