"""adapt_guard: the code-level check that adapted text is still Colin's own words.

PLAN.md "Keeping every word yours" §3 and §8. Claude may only propose *edits* to
answers Colin wrote: swap names from the posting, change tense or person, cut
words or sentences, reorder or join passages, and add a few connecting words.
This module measures a proposal against its source answers and rejects anything
outside those limits, before Colin ever sees it. It is pure (no I/O, no model).

How it works
------------
1. Tokenize the sources and the proposal into words (punctuation is ignored).
   Each word gets a *key*: lowercased, crudely stemmed, with irregular past
   forms and I/we person swaps folded together. So "designed"/"design" and
   "I"/"we" align, while still showing up as edits in the display diff.
2. Anchor: repeatedly take the longest run of >= MIN_ANCHOR words that the
   proposal shares with any source, anywhere (handles reordering and joins of
   several sources).
3. Fill gaps: words between anchors are matched in order against the few
   source words just after/before the neighbouring anchor (handles a cut word
   or a tense change in the middle of a kept sentence).
4. Every proposal word not matched by 2 or 3 is *inserted*. Words that are part
   of a posting name (company, team, role title) are marked as names.

Reject if:
- inserted words (not counting names) are more than MAX_NEW_RATIO of the proposal
- any single inserted run has more than MAX_INSERTED_RUN non-name words
- an inserted word is a number that appears in no source (a changed figure is a
  new claim)
- an inserted word is a negation, or a negation was dropped from a sentence that
  is otherwise kept (either flips meaning)

Flag (never reject): any run of >= TALKING_POINT_RUN words copied from a
talking point (PLAN §8).

"Inserted" is stricter than "a word that appears nowhere in the sources": a new
sentence built from words that occur in the sources still counts as inserted,
because it isn't anchored to where those words were.
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from difflib import SequenceMatcher
from typing import Iterable, Sequence

MAX_NEW_RATIO = 0.10
MAX_INSERTED_RUN = 6
MIN_ANCHOR = 3
GAP_WINDOW = 8
TALKING_POINT_RUN = 8

_TOKEN = re.compile(r"[A-Za-z0-9]+(?:['’][A-Za-z]+)*")
_SENTENCE_END = re.compile(r"[.!?]")

# Fold forms that tense/person edits are allowed to change onto one key.
_IRREGULAR = {
    "was": "be", "were": "be", "is": "be", "are": "be", "am": "be", "been": "be", "being": "be",
    "has": "have", "had": "have", "having": "have",
    "did": "do", "does": "do", "done": "do", "doing": "do",
    "built": "build", "led": "lead", "made": "make", "wrote": "write", "written": "write",
    "ran": "run", "found": "find", "got": "get", "gotten": "get", "took": "take",
    "taken": "take", "taught": "teach", "learnt": "learn", "began": "begin", "begun": "begin",
    "went": "go", "gone": "go", "saw": "see", "seen": "see", "gave": "give", "given": "give",
    "thought": "think", "brought": "bring", "kept": "keep", "held": "hold", "felt": "feel",
    "spent": "spend", "chose": "choose", "chosen": "choose", "grew": "grow", "grown": "grow",
    "knew": "know", "known": "know", "became": "become", "came": "come", "said": "say",
    "told": "tell", "met": "meet", "won": "win", "lost": "lose", "sent": "send",
    "drove": "drive", "driven": "drive", "fought": "fight", "caught": "catch",
    "understood": "understand", "rewrote": "rewrite", "rewritten": "rewrite",
    "i": "i", "we": "i", "me": "me", "us": "me", "my": "my", "our": "my",
    "mine": "mine", "ours": "mine", "myself": "myself", "ourselves": "myself",
}

NEGATIONS = frozenset({
    "not", "no", "never", "none", "nobody", "nothing", "neither", "nor", "cannot", "without",
    "can't", "won't", "don't", "didn't", "doesn't", "isn't", "wasn't", "aren't", "weren't",
    "shouldn't", "wouldn't", "couldn't", "hasn't", "haven't", "hadn't", "mustn't",
})


@dataclass(frozen=True)
class Token:
    text: str
    start: int
    end: int
    norm: str  # lowercased, curly apostrophe straightened
    key: str  # what alignment compares


def _stem(w: str) -> str:
    if w in _IRREGULAR:
        return _IRREGULAR[w]
    if len(w) <= 3 or w.isdigit():
        return w
    if w.endswith("ies") and len(w) > 4:
        w = w[:-3] + "y"
    elif w.endswith("ied") and len(w) > 4:
        w = w[:-3] + "y"
    elif w.endswith("ing") and len(w) > 5:
        w = w[:-3]
    elif w.endswith("ed") and len(w) > 4:
        w = w[:-2]
    elif w.endswith("s") and not w.endswith("ss"):
        w = w[:-1]
    if len(w) > 3 and w[-1] == w[-2] and w[-1] not in "lsz":
        w = w[:-1]  # planned -> plann -> plan
    if len(w) > 3 and w.endswith("e"):
        w = w[:-1]  # use/used/uses -> us
    return w


def tokenize(text: str) -> list[Token]:
    out = []
    for m in _TOKEN.finditer(text):
        norm = m.group().lower().replace("’", "'")
        out.append(Token(m.group(), m.start(), m.end(), norm, _stem(norm)))
    return out


# --- result types --------------------------------------------------------------

@dataclass(frozen=True)
class Span:
    start: int  # character offsets into the text the span belongs to
    end: int
    text: str
    words: int = 0


@dataclass(frozen=True)
class SourceSpan:
    source: int  # index into `sources`
    start: int
    end: int
    text: str


@dataclass(frozen=True)
class GuardResult:
    accepted: bool
    reasons: tuple[str, ...]  # why it was rejected (empty when accepted)
    warnings: tuple[str, ...]  # non-blocking flags
    new_word_ratio: float
    longest_run: int
    inserted: tuple[Span, ...]  # proposal spans not from any source (names excluded)
    names: tuple[Span, ...]  # proposal spans that are posting names
    deleted: tuple[SourceSpan, ...]  # source spans the proposal doesn't use
    talking_point_copies: tuple[Span, ...] = field(default=())

    def to_dict(self) -> dict:
        return asdict(self)


# --- alignment -------------------------------------------------------------------

def _anchor(pkeys: list[str], skeys: list[list[str]], owner: list, min_len: int) -> None:
    """Greedy longest-block matching of proposal regions against any source."""
    matchers = []
    for keys in skeys:
        m = SequenceMatcher(None, autojunk=False)
        m.set_seqs(pkeys, keys)
        matchers.append(m)
    regions = [(0, len(pkeys))]
    while regions:
        lo, hi = regions.pop()
        best = None
        for k, m in enumerate(matchers):
            mt = m.find_longest_match(lo, hi, 0, len(skeys[k]))
            if mt.size and (best is None or mt.size > best[1].size):
                best = (k, mt)
        if best is None or best[1].size < min_len:
            continue
        k, mt = best
        for d in range(mt.size):
            owner[mt.a + d] = (k, mt.b + d)
        if lo < mt.a:
            regions.append((lo, mt.a))
        if mt.a + mt.size < hi:
            regions.append((mt.a + mt.size, hi))


def _fill_gaps(pkeys: list[str], skeys: list[list[str]], owner: list) -> None:
    """Match unanchored words, in order, against the source near their neighbours."""
    n = len(pkeys)
    i = 0
    while i < n:
        if owner[i] is not None:
            i += 1
            continue
        g0 = i
        while i < n and owner[i] is None:
            i += 1
        g1 = i
        width = (g1 - g0) + GAP_WINDOW
        windows = []
        left = owner[g0 - 1] if g0 > 0 else None
        right = owner[g1] if g1 < n else None
        if left and right and left[0] == right[0] and left[1] < right[1]:
            windows.append((left[0], left[1] + 1, min(right[1], left[1] + 1 + width)))
        else:
            if left:
                windows.append((left[0], left[1] + 1, min(len(skeys[left[0]]), left[1] + 1 + width)))
            if right:
                windows.append((right[0], max(0, right[1] - width), right[1]))
        for k, w0, w1 in windows:
            idx = [j for j in range(g0, g1) if owner[j] is None]
            if not idx or w0 >= w1:
                continue
            gap = [pkeys[j] for j in idx]
            sm = SequenceMatcher(None, gap, skeys[k][w0:w1], autojunk=False)
            for b in sm.get_matching_blocks():
                for d in range(b.size):
                    owner[idx[b.a + d]] = (k, w0 + b.b + d)


def _name_mask(ptoks: list[Token], posting_names: Iterable[str]) -> list[bool]:
    mask = [False] * len(ptoks)
    norms = [t.norm for t in ptoks]
    for name in posting_names:
        nt = [t.norm for t in tokenize(name)]
        if not nt:
            continue
        for i in range(len(norms) - len(nt) + 1):
            if norms[i:i + len(nt)] == nt:
                for d in range(len(nt)):
                    mask[i + d] = True
    return mask


def _span(text: str, toks: list[Token], i: int, j: int, words: int = 0) -> Span:
    return Span(toks[i].start, toks[j - 1].end, text[toks[i].start:toks[j - 1].end], words)


def _runs(flags: list[bool]) -> list[tuple[int, int]]:
    out, i, n = [], 0, len(flags)
    while i < n:
        if flags[i]:
            j = i
            while j < n and flags[j]:
                j += 1
            out.append((i, j))
            i = j
        else:
            i += 1
    return out


def copied_runs(text: str, other: str, min_words: int = TALKING_POINT_RUN) -> list[Span]:
    """Spans of `text` that repeat >= min_words consecutive words of `other`."""
    toks, otoks = tokenize(text), tokenize(other)
    a, b = [t.key for t in toks], [t.key for t in otoks]
    sm = SequenceMatcher(None, a, b, autojunk=False)
    out, regions = [], [(0, len(a))]
    while regions:
        lo, hi = regions.pop()
        mt = sm.find_longest_match(lo, hi, 0, len(b))
        if mt.size < min_words:
            continue
        out.append(_span(text, toks, mt.a, mt.a + mt.size, mt.size))
        regions += [(lo, mt.a), (mt.a + mt.size, hi)]
    return sorted(out, key=lambda s: s.start)


def talking_point_copies(text: str, talking_points: Sequence[str]) -> list[Span]:
    spans = [s for tp in talking_points for s in copied_runs(text, tp)]
    return sorted(set(spans), key=lambda s: s.start)


def _sentence_ids(text: str, toks: list[Token]) -> list[int]:
    ids, sid, prev_end = [], 0, 0
    for t in toks:
        if _SENTENCE_END.search(text[prev_end:t.start]):
            sid += 1
        ids.append(sid)
        prev_end = t.end
    return ids


# --- the check ---------------------------------------------------------------------

def check(sources: Sequence[str], proposal: str, posting_names: Iterable[str] = (),
          talking_points: Sequence[str] = ()) -> GuardResult:
    """Measure `proposal` against Colin's `sources`. Pure; safe to call repeatedly."""
    posting_names = [n for n in posting_names if n and n.strip()]
    stoks = [tokenize(s) for s in sources]
    ptoks = tokenize(proposal)
    n = len(ptoks)
    if n == 0:
        return GuardResult(False, ("proposal is empty",), (), 0.0, 0, (), (), ())

    pkeys = [t.key for t in ptoks]
    skeys = [[t.key for t in st] for st in stoks]
    owner: list[tuple[int, int] | None] = [None] * n
    longest_source = max((len(k) for k in skeys), default=0)
    min_anchor = max(1, min(MIN_ANCHOR, n, longest_source or 1))
    _anchor(pkeys, skeys, owner, min_anchor)
    _fill_gaps(pkeys, skeys, owner)

    is_name = _name_mask(ptoks, posting_names)
    inserted = [owner[i] is None for i in range(n)]
    counted = [inserted[i] and not is_name[i] for i in range(n)]

    reasons: list[str] = []
    warnings: list[str] = []

    new_count = sum(counted)
    ratio = new_count / n
    if ratio > MAX_NEW_RATIO:
        reasons.append(f"{new_count} of {n} words ({ratio:.0%}) are not from your text; "
                       f"limit is {MAX_NEW_RATIO:.0%}")

    # Runs of inserted words. A name inside a run doesn't count but doesn't split it.
    longest = 0
    for i, j in _runs(inserted):
        words = sum(counted[i:j])
        longest = max(longest, words)
        if words > MAX_INSERTED_RUN:
            reasons.append(f"inserted run of {words} words (limit {MAX_INSERTED_RUN}): "
                           f"\"{_span(proposal, ptoks, i, j).text}\"")
    # For display: inserted spans and name spans never overlap.
    inserted_spans = [_span(proposal, ptoks, i, j, j - i) for i, j in _runs(counted)]
    name_spans = [_span(proposal, ptoks, i, j) for i, j in _runs(is_name)]

    source_norms = {t.norm for st in stoks for t in st}
    name_norms = {t.norm for nm in posting_names for t in tokenize(nm)}
    for i in range(n):
        if not counted[i]:
            continue
        t = ptoks[i]
        if any(c.isdigit() for c in t.norm) and t.norm not in source_norms \
                and t.norm not in name_norms:
            reasons.append(f"new number \"{t.text}\" (changing a figure is a new claim)")
        if t.norm in NEGATIONS:
            reasons.append(f"inserted negation \"{t.text}\" (changes meaning)")

    # Deletions, per source. A negation dropped from a partially kept sentence
    # flips its meaning.
    used = [set() for _ in stoks]
    for o in owner:
        if o is not None:
            used[o[0]].add(o[1])
    deleted: list[SourceSpan] = []
    for k, st in enumerate(stoks):
        unused = [j not in used[k] for j in range(len(st))]
        for i, j in _runs(unused):
            s = _span(sources[k], st, i, j)
            deleted.append(SourceSpan(k, s.start, s.end, s.text))
        sids = _sentence_ids(sources[k], st)
        kept_sentences = {sids[j] for j in used[k]}
        for j, t in enumerate(st):
            if unused[j] and t.norm in NEGATIONS and sids[j] in kept_sentences:
                reasons.append(f"dropped \"{t.text}\" from a sentence that is otherwise kept "
                               "(changes meaning)")

    tp_copies = talking_point_copies(proposal, talking_points)
    for s in tp_copies:
        warnings.append(f"{s.words} words copied from a talking point: \"{s.text}\"")

    return GuardResult(
        accepted=not reasons, reasons=tuple(dict.fromkeys(reasons)), warnings=tuple(warnings),
        new_word_ratio=round(ratio, 4), longest_run=longest, inserted=tuple(inserted_spans),
        names=tuple(name_spans), deleted=tuple(deleted), talking_point_copies=tuple(tp_copies),
    )


# --- display helpers (insertions green, deletions red) -------------------------------

def segments(text: str, spans: Sequence[Span | SourceSpan], kind: str) -> list[tuple[str, str]]:
    """Split `text` into (piece, kind-or-'') for templates. Spans must not overlap."""
    out, pos = [], 0
    for s in sorted(spans, key=lambda s: s.start):
        if s.start < pos:
            continue
        if s.start > pos:
            out.append((text[pos:s.start], ""))
        out.append((text[s.start:s.end], kind))
        pos = s.end
    if pos < len(text):
        out.append((text[pos:], ""))
    return out


def proposal_segments(proposal: str, r: GuardResult) -> list[tuple[str, str]]:
    tagged = [(s, "ins") for s in r.inserted] + [(s, "name") for s in r.names]
    out, pos = [], 0
    for s, kind in sorted(tagged, key=lambda x: x[0].start):
        if s.start < pos:
            continue
        if s.start > pos:
            out.append((proposal[pos:s.start], ""))
        out.append((proposal[s.start:s.end], kind))
        pos = s.end
    if pos < len(proposal):
        out.append((proposal[pos:], ""))
    return out


def source_segments(source: str, index: int, r: GuardResult) -> list[tuple[str, str]]:
    return segments(source, [d for d in r.deleted if d.source == index], "del")
