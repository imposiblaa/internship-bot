"""Match a profile value onto a form's option list (selects, radios, checkbox groups).

Rule: exactly one confident match, or None. None means the caller leaves the
field blank and flags it (CLAUDE.md rule 3). Never pick "the closest" option
when two are plausible.

Option text comes from application pages and is untrusted; it is only compared
here, never acted on.
"""

from __future__ import annotations

import difflib
import re
import unicodedata
from collections.abc import Iterable, Sequence

from ..schemas.profile import DECLINE

_NEGATIONS = {"not", "no", "dont", "doesnt", "never", "non", "without", "none"}

# "I don't wish to answer", "Prefer not to say", "Decline to self-identify", ...
_DECLINE_RE = re.compile(
    r"\b(?:decline|declined|prefer not|rather not|choose not|chose not|not wish|dont wish|"
    r"do not wish|dont want to|do not want to|not to (?:answer|say|disclose|self identify|"
    r"specify|identify|respond)|wish not to|no answer|not disclosed?)\b"
)

# Profile wording -> equivalent form wordings. Each group is one concept.
_SYNONYMS: list[set[str]] = [
    {"man", "male"},
    {"woman", "female"},
    {"non binary", "nonbinary", "genderqueer", "gender non conforming",
     "genderqueer or non binary", "non binary or genderqueer"},
    {"heterosexual", "straight", "heterosexual or straight", "straight or heterosexual"},
    {"not a protected veteran", "i am not a protected veteran", "not a veteran",
     "i am not a veteran", "i am not a protected veteran or a veteran"},
    {"asian", "asian not hispanic or latino"},
    {"white", "white not hispanic or latino", "caucasian"},
    {"black", "black or african american", "african american",
     "black or african american not hispanic or latino"},
    {"hispanic or latino", "hispanic", "latino", "latina", "latinx", "hispanic latino",
     "hispanic or latinx"},
    {"two or more races", "two or more", "multiracial", "two or more races not hispanic or latino"},
    {"native hawaiian or other pacific islander", "pacific islander",
     "native hawaiian or other pacific islander not hispanic or latino"},
    {"american indian or alaska native", "american indian or alaskan native",
     "native american", "american indian or alaska native not hispanic or latino"},
]
_GROUP_OF: dict[str, int] = {m: i for i, g in enumerate(_SYNONYMS) for m in g}

_TRUE = {"yes", "true", "y"}
_FALSE = {"no", "false", "n"}
FUZZY_MIN = 0.9
FUZZY_MARGIN = 0.05


def norm(s: str) -> str:
    """Strip accents, lowercase, drop apostrophes, punctuation to spaces, collapse whitespace."""
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode()
    s = s.lower().replace("'", "")
    s = re.sub(r"[^a-z0-9]+", " ", s)
    return " ".join(s.split())


def is_decline(option: str) -> bool:
    return bool(_DECLINE_RE.search(norm(option)))


def _tokens(s: str) -> list[str]:
    return norm(s).split()


def _negated(tokens: Iterable[str]) -> bool:
    return any(t in _NEGATIONS for t in tokens)


def _contains_phrase(hay: list[str], needle: list[str]) -> bool:
    n = len(needle)
    return n > 0 and any(hay[i:i + n] == needle for i in range(len(hay) - n + 1))


def _one(cands: Sequence[int]) -> int | None:
    uniq = list(dict.fromkeys(cands))
    return uniq[0] if len(uniq) == 1 else None


def _yes_no(value: str | bool) -> bool | None:
    if isinstance(value, bool):
        return value
    v = norm(value)
    if v in _TRUE:
        return True
    if v in _FALSE:
        return False
    return None


def match_option(value: str | bool | None, options: Sequence[str]) -> str | None:
    """The single option that means `value`, or None (leave blank and flag)."""
    idx = match_index(value, options)
    return None if idx is None else options[idx]


def match_index(value: str | bool | None, options: Sequence[str]) -> int | None:
    if value is None or not options:
        return None
    if isinstance(value, str) and not value.strip():
        return None
    normed = [norm(o) for o in options]
    usable = [i for i, o in enumerate(normed) if o]

    # 1. The same words.
    if isinstance(value, str):
        v = norm(value)
        hit = _one([i for i in usable if normed[i] == v])
        if hit is not None:
            return hit
    else:
        v = "yes" if value else "no"

    # 2. "decline" picks the one decline-to-answer option.
    if v == DECLINE or (isinstance(value, str) and is_decline(value)):
        return _one([i for i in usable if is_decline(options[i])])
    answers = [i for i in usable if not is_decline(options[i])]

    # 3. Yes / No.
    yn = _yes_no(value)
    if yn is not None:
        want = _TRUE if yn else _FALSE
        return _one([i for i in answers if normed[i].split()[0] in want])

    # 4. Synonyms: an option that IS one of the group's wordings, else one that
    #    contains one as a phrase (with the same negation).
    g = _GROUP_OF.get(v)
    if g is not None:
        members = _SYNONYMS[g]
        exact = [i for i in answers if normed[i] in members]
        if exact:
            return _one(exact)
        cands = []
        for i in answers:
            toks = normed[i].split()
            for m in members:
                mt = m.split()
                if _contains_phrase(toks, mt) and _negated(toks) == _negated(mt):
                    cands.append(i)
        hit = _one(cands)
        if hit is not None:
            return hit

    # 5. Every word of the value appears in exactly one option (same negation).
    vt = v.split()
    cands = [i for i in answers
             if _contains_phrase(normed[i].split(), vt) and _negated(normed[i].split()) == _negated(vt)]
    hit = _one(cands)
    if hit is not None:
        return hit

    # 6. Near-identical wording (typos, small punctuation differences).
    scored = sorted(((difflib.SequenceMatcher(None, v, normed[i]).ratio(), i) for i in answers),
                    reverse=True)
    if scored and scored[0][0] >= FUZZY_MIN and \
            (len(scored) == 1 or scored[0][0] - scored[1][0] >= FUZZY_MARGIN) and \
            _negated(normed[scored[0][1]].split()) == _negated(vt):
        return scored[0][1]
    return None


def match_exact(values: Sequence[str], options: Sequence[str]) -> str | None:
    """Exact (normalized) match of any of several renderings, e.g. a date as
    'June 2029' / 'Jun 2029' / '06/2029'. Only one option may match."""
    want = {norm(v) for v in values if v}
    return (lambda i: None if i is None else options[i])(
        _one([i for i, o in enumerate(options) if norm(o) in want]))
