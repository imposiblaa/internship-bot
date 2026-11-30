"""Cheap code-only filter. Drops deal-breakers; everything else goes to scoring.

Lenient by design: when a fact is unknown (no season, no degree list, no
location), the posting is kept and the scorer decides.
"""

from __future__ import annotations

import re
from functools import lru_cache

from .models import Posting
from .schemas.interests import Interests
from .schemas.profile import Profile

_SEASON = r"(summer|fall|autumn|winter|spring)"
_SEASON_RES = (
    re.compile(rf"\b{_SEASON}\s*(?:of\s*)?'?(20\d\d|\d\d)\b", re.I),  # Summer 2027, Summer '27
    re.compile(rf"\b(20\d\d)\s*{_SEASON}\b", re.I),                    # 2027 Summer
)
_DEGREE_ALIASES = {
    "masters": ("master's", "masters", "ms", "m.s."),
    "phd": ("phd", "ph.d.", "doctorate"),
    "mba": ("mba",),
}
NO_SPONSORSHIP = {"does not offer sponsorship", "u.s. citizenship is required"}


@lru_cache(maxsize=512)
def _word_re(term: str, case_sensitive: bool = False) -> re.Pattern:
    body = r"\s+".join(re.escape(w) for w in term.split())
    return re.compile(rf"(?<![\w]){body}(?![\w])", 0 if case_sensitive else re.I)


def has_term(text: str, term: str) -> bool:
    # Short all-caps acronyms (IT, ARM, DSP) match case-sensitively so "it"/"arm" don't.
    cs = term.isupper() and len(term) <= 5
    return bool(_word_re(term, cs).search(text))


def seasons_mentioned(text: str) -> set[tuple[str, int]]:
    found = set()
    for rx in _SEASON_RES:
        for m in rx.finditer(text):
            a, b = m.groups()
            term, year = (a, b) if not a[0].isdigit() else (b, a)
            y = int(year)
            found.add(("fall" if term.lower() == "autumn" else term.lower(), y + 2000 if y < 100 else y))
    return found


def posting_seasons(p: Posting) -> set[tuple[str, int]]:
    """Seasons from structured terms, else title, else description. Empty = unknown."""
    if p.terms:
        return seasons_mentioned(" ".join(p.terms))
    return seasons_mentioned(p.title) or seasons_mentioned((p.description or "")[:3000])


def _degree_level(d: str) -> str | None:
    d = d.lower().strip()
    for level, aliases in _DEGREE_ALIASES.items():
        if d in aliases:
            return level
    return None


def check(p: Posting, interests: Interests, profile: Profile) -> str | None:
    """Return the reason to drop this posting, or None to keep it."""
    db = interests.deal_breakers
    if not p.active:
        return "inactive"
    company = p.company.lower()
    for c in db.companies_excluded:
        if c.lower() == company:
            return f"company excluded: {c}"
    for t in db.title_terms:
        if has_term(p.title, t):
            return f"title term: {t}"
    if p.category and p.category.lower() in {c.lower() for c in db.categories_excluded}:
        return f"category excluded: {p.category}"

    seasons = posting_seasons(p)
    wanted = {(s.term, s.year) for s in interests.seasons}
    if seasons and not seasons & wanted:
        return "season: " + ", ".join(f"{t} {y}" for t, y in sorted(seasons))

    if p.degrees and db.degree_levels:
        levels = [_degree_level(d) for d in p.degrees]
        if all(lv in db.degree_levels for lv in levels):
            return "degree: " + ", ".join(p.degrees)

    if (db.drop_no_sponsorship_if_needed
            and profile.work_authorization.requires_sponsorship_now
            and p.sponsorship and p.sponsorship.lower() in NO_SPONSORSHIP):
        return f"sponsorship: {p.sponsorship}"

    excluded = list(db.locations_excluded)
    if not interests.locations.allow_remote:
        excluded.append("remote")
    if p.locations and excluded:
        if all(any(x.lower() in loc.lower() for x in excluded) for loc in p.locations):
            return "location: " + "; ".join(p.locations)
    return None


def priority(p: Posting, interests: Interests) -> int:
    """Scoring order only (not a filter): weighted count of interest keywords present."""
    text = " ".join(filter(None, [p.title, p.category, p.description]))
    score = 0
    for weight, groups in ((3, interests.core), (1, interests.stretch)):
        for g in groups:
            if any(has_term(text, k) for k in g.keywords):
                score += weight
    score += sum(1 for k in interests.nice_to_have if has_term(text, k))
    return score
