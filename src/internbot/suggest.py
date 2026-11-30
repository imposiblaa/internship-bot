"""Suggest past answers for a question: local BM25 over prompt + tags + body.

PLAN §7.1 calls for an embedding search plus a Claude rerank; this is the
dependency-free first step (NEXT_STEPS 3d). `Ranker` is the hook for swapping in
something better later. Reasons and gaps are word lists computed here, never
generated prose: the app names the gap, Colin fills it.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from dataclasses import dataclass
from typing import Protocol, Sequence

from .adapt_guard import _stem
from .schemas.answer import AnswerFile

_WORD = re.compile(r"[A-Za-z][A-Za-z0-9+#'-]*")
STOPWORDS = frozenset("""
a about above after again all also am an and any are as at be because been before being
below between both but by can could did do does doing down during each either few for from
further had has have having he her here hers him his how i if in into is it its itself just
me more most my myself no nor not of off on once only or other our ours out over own same
she should so some such than that the their theirs them then there these they this those
through to too under until up very was we were what when where which while who whom why
will with would you your yours yourself
describe tell share explain please answer question response briefly example examples time
words word characters character maximum max limit include including give provide us
""".split())

K1, B = 1.5, 0.75
PROMPT_WEIGHT = 2  # prompt and tags count double: "same prompt type" matters most
MAX_SUGGESTIONS = 3


def content_words(text: str) -> list[tuple[str, str]]:
    """(stem, surface) pairs for the non-stopwords in text."""
    out = []
    for m in _WORD.finditer(text):
        w = m.group().lower().strip("'-")
        if len(w) < 3 or w in STOPWORDS:
            continue
        out.append((_stem(w), w))
    return out


@dataclass(frozen=True)
class Suggestion:
    answer: AnswerFile
    score: float
    reason: str  # short fragment, e.g. "similar prompt; matches fpga, debugging"
    uncovered: tuple[str, ...]  # prompt words the answer doesn't touch
    chars: int
    over_limit: int | None  # characters over the question's limit, if any


class Ranker(Protocol):
    def __call__(self, prompt: str, answers: Sequence[AnswerFile],
                 char_limit: int | None = None, k: int = MAX_SUGGESTIONS) -> list[Suggestion]: ...


def _doc_terms(a: AnswerFile) -> list[str]:
    prompt = [s for s, _ in content_words(a.meta.prompt)]
    tags = [_stem(t.replace("-", " ").lower()) for t in a.meta.tags]
    tag_words = [s for t in a.meta.tags for s, _ in content_words(t.replace("-", " "))]
    body = [s for s, _ in content_words(a.body)]
    return (prompt + tags + tag_words) * PROMPT_WEIGHT + body


def suggest(prompt: str, answers: Sequence[AnswerFile], char_limit: int | None = None,
            k: int = MAX_SUGGESTIONS) -> list[Suggestion]:
    query = content_words(prompt)
    if not query or not answers:
        return []
    surface: dict[str, str] = {}
    for s, w in query:
        surface.setdefault(s, w)
    qterms = list(surface)

    docs = [_doc_terms(a) for a in answers]
    n = len(docs)
    avgdl = sum(len(d) for d in docs) / n or 1.0
    df = Counter(t for d in docs for t in set(d))
    idf = {t: math.log(1 + (n - df[t] + 0.5) / (df[t] + 0.5)) for t in qterms}

    scored = []
    for a, d in zip(answers, docs):
        tf = Counter(d)
        s = 0.0
        for t in qterms:
            f = tf.get(t, 0)
            if f:
                s += idf[t] * f * (K1 + 1) / (f + K1 * (1 - B + B * len(d) / avgdl))
        if s > 0:
            scored.append((s, a, set(d)))
    scored.sort(key=lambda x: (-x[0], x[1].id))

    out = []
    qset = set(qterms)
    for s, a, dset in scored[:k]:
        aprompt = {st for st, _ in content_words(a.meta.prompt)}
        jacc = len(qset & aprompt) / len(qset | aprompt) if aprompt else 0.0
        matched = sorted(qset & dset, key=lambda t: -idf[t])
        parts = []
        if jacc >= 0.3:
            parts.append("similar prompt")
        if matched:
            parts.append("matches " + ", ".join(surface[t] for t in matched[:4]))
        if a.meta.written_for:
            parts.append(f"written for {a.meta.written_for}")
        uncovered = tuple(surface[t] for t in qterms if t not in dset)[:6]
        chars = len(a.body)
        over = chars - char_limit if char_limit and chars > char_limit else None
        out.append(Suggestion(a, round(s, 3), "; ".join(parts) or "related words", uncovered,
                              chars, over))
    return out
