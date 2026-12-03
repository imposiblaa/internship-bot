"""The two code-only sources of the talking-points panel (PLAN §8).

- own_material(): which of Colin's projects (headings of data/resume/projects.md)
  and which answer-library tags share words with the prompt. Headings and tags
  only, never body text.
- prompt_parts(): the prompt split into the parts it asks for.

Everything here is computed, never generated: no Claude call, no prose.
Company research points come from research.py.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Sequence

from .adapt_guard import _stem
from .schemas.answer import AnswerFile
from .suggest import content_words

MAX_PROJECTS = 3
MAX_TAGS = 6
MAX_PARTS = 8
MAX_PART_WORDS = 20
HEADING_CHARS = 100


@dataclass(frozen=True)
class ProjectMatch:
    heading: str
    matched: tuple[str, ...]  # prompt words the project section shares


def projects_path(root: Path) -> Path:
    return root / "resume" / "projects.md"


def split_projects(text: str) -> list[tuple[str, str]]:
    """[(heading, body)] for each `## ` section of projects.md."""
    out: list[tuple[str, list[str]]] = []
    for line in text.splitlines():
        if line.startswith("## "):
            out.append((line[3:].strip().strip("#").strip(), []))
        elif out:
            out[-1][1].append(line)
    return [(h[:HEADING_CHARS], "\n".join(b)) for h, b in out if h]


def match_projects(prompt: str, sections: Sequence[tuple[str, str]],
                   k: int = MAX_PROJECTS) -> list[ProjectMatch]:
    """Rank project sections by idf-weighted overlap with the prompt's content words."""
    surface: dict[str, str] = {}
    for s, w in content_words(prompt):
        surface.setdefault(s, w)
    if not surface or not sections:
        return []
    docs = [{s for s, _ in content_words(f"{h} {h} {b}")} for h, b in sections]
    n = len(docs)
    df = Counter(t for d in docs for t in d)
    scored = []
    for (heading, _), d in zip(sections, docs):
        shared = [t for t in surface if t in d]
        score = sum(math.log(1 + n / df[t]) for t in shared)
        if score > 0:
            scored.append((score, heading, shared))
    scored.sort(key=lambda x: -x[0])
    return [ProjectMatch(h, tuple(surface[t] for t in shared[:5])) for _, h, shared in scored[:k]]


def matching_tags(prompt: str, answers: Sequence[AnswerFile],
                  k: int = MAX_TAGS) -> list[tuple[str, int]]:
    """[(tag, number of answers with it)] for library tags that share a word with the prompt."""
    stems = {s for s, _ in content_words(prompt)}
    counts: Counter[str] = Counter(t for a in answers for t in a.meta.tags)
    out = []
    for tag, n in counts.most_common():
        words = {_stem(w.lower()) for w in re.split(r"[-_\s]+", tag) if w}
        if words & stems:
            out.append((tag, n))
    return out[:k]


def own_material(root: Path, prompt: str, answers: Sequence[AnswerFile]) -> dict:
    p = projects_path(root)
    has = p.is_file()
    sections = split_projects(p.read_text(encoding="utf-8")) if has else []
    return {"has_projects": has, "projects": match_projects(prompt, sections),
            "tags": matching_tags(prompt, answers)}


# --- the prompt itself ----------------------------------------------------------------

_BULLET = re.compile(r"^\s*(?:[-*•·◦▪]|\(?\d{1,2}[.)]|\(?[a-z][.)])\s+")
_SPLIT = re.compile(r"(?<=[?;])\s+|(?<=[.:!])\s+(?=[A-Z(\"“])")
_AND = re.compile(r",?\s+and\s+", re.I)
_TRIM = " \t.,;:?!-–—\"'“”‘’()"


def _split_and(part: str) -> list[str]:
    """Split on ' and ' only between clauses: both sides at least 3 words."""
    pieces = _AND.split(part)
    if len(pieces) < 2:
        return [part]
    out = [pieces[0]]
    for p in pieces[1:]:
        if len(out[-1].split()) >= 3 and len(p.split()) >= 3:
            out.append(p)
        else:
            out[-1] = f"{out[-1]} and {p}"
    return out


def prompt_parts(prompt: str) -> list[str]:
    parts: list[str] = []
    for line in (prompt or "").splitlines():
        line = _BULLET.sub("", line).strip()
        if not line:
            continue
        for sent in _SPLIT.split(line):
            for p in _split_and(sent):
                p = p.strip(_TRIM)
                words = p.split()
                if not words:
                    continue
                if len(words) > MAX_PART_WORDS:
                    p = " ".join(words[:MAX_PART_WORDS]) + " …"
                if p.casefold() not in (x.casefold() for x in parts):
                    parts.append(p)
    return parts[:MAX_PARTS]
