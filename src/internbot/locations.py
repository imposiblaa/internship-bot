"""Does a posting's location list match the preferred locations in interests.yaml?

Matched in code for the Inbox's "In my preferred locations" filter (a view filter only;
nothing is dropped). Forgiving about spelling: case, punctuation, US state codes vs
names ("Seattle, WA" = "Seattle, Washington"), a few city nicknames, and "Remote" in any
form counts when allow_remote is on.
"""

from __future__ import annotations

import re
from collections.abc import Iterable

STATES = {
    "al": "alabama", "ak": "alaska", "az": "arizona", "ar": "arkansas", "ca": "california",
    "co": "colorado", "ct": "connecticut", "de": "delaware", "fl": "florida", "ga": "georgia",
    "hi": "hawaii", "id": "idaho", "il": "illinois", "in": "indiana", "ia": "iowa",
    "ks": "kansas", "ky": "kentucky", "la": "louisiana", "me": "maine", "md": "maryland",
    "ma": "massachusetts", "mi": "michigan", "mn": "minnesota", "ms": "mississippi",
    "mo": "missouri", "mt": "montana", "ne": "nebraska", "nv": "nevada",
    "nh": "new hampshire", "nj": "new jersey", "nm": "new mexico", "ny": "new york",
    "nc": "north carolina", "nd": "north dakota", "oh": "ohio", "ok": "oklahoma",
    "or": "oregon", "pa": "pennsylvania", "ri": "rhode island", "sc": "south carolina",
    "sd": "south dakota", "tn": "tennessee", "tx": "texas", "ut": "utah", "vt": "vermont",
    "va": "virginia", "wa": "washington", "wv": "west virginia", "wi": "wisconsin",
    "wy": "wyoming", "dc": "district of columbia",
    # Canadian provinces that show up on US internship lists
    "bc": "british columbia", "on": "ontario", "qc": "quebec", "ab": "alberta",
}
# Whole-phrase rewrites, applied after state codes are spelled out (longest first).
ALIASES = {"nyc": "new york", "new york city": "new york", "sf": "san francisco",
           "st": "saint", "ft": "fort", "mt": "mount"}
# Before splitting on commas: "Washington, DC" is not the state of Washington.
DC = re.compile(r"\bwashington\s*,?\s*d\.?\s*c\b\.?")
REMOTE = re.compile(r"\b(remote|anywhere|work from home|wfh|virtual)\b")


def normalize(loc: str) -> str:
    """'Seattle, WA 98101' -> 'seattle washington'. Commas separate parts; a part that is
    a state/province code (or ends in one) is spelled out."""
    parts = []
    for part in re.split(r"[,;/|()\-–]+", DC.sub("district of columbia", loc.lower())):
        words = re.sub(r"[^a-z0-9 ]+", " ", part.replace(".", "")).split()
        words = [w for w in words if not w.isdigit()]          # zip codes
        if not words:
            continue
        if len(words) == 1 and words[0] in STATES:
            words = [STATES[words[0]]]
        elif len(words) > 1 and words[-1] in STATES and len(words[-1]) == 2:
            words = words[:-1] + [STATES[words[-1]]]
        parts.append(" ".join(words))
    s = " ".join(parts)
    for a in sorted(ALIASES, key=len, reverse=True):
        s = re.sub(rf"\b{a}\b", ALIASES[a], s)
    return " ".join(s.split())


def _phrase_in(phrase: str, text: str) -> bool:
    return bool(phrase) and re.search(rf"(?<![a-z0-9]){re.escape(phrase)}(?![a-z0-9])",
                                      text) is not None


def is_remote(loc: str) -> bool:
    return REMOTE.search(loc.lower()) is not None


def matches(locations: Iterable[str], preferred: Iterable[str], allow_remote: bool) -> bool:
    """True if ANY of the posting's locations matches ANY preferred location (or is remote
    and remote is allowed). A preferred "Seattle" matches "Seattle, WA"; a preferred
    "Seattle, WA" matches "Seattle, Washington" and "Hybrid - Seattle, WA"."""
    prefs = [normalize(p) for p in preferred]
    remote_pref = allow_remote or any(is_remote(p) for p in preferred)
    for loc in locations:
        if remote_pref and is_remote(loc):
            return True
        n = normalize(loc)
        if any(_phrase_in(p, n) for p in prefs if not REMOTE.fullmatch(p)):
            return True
    return False
