"""Batch question grouping (PLAN §7.7), in code.

Open questions from every application are grouped into families ("project you're
proud of", "why this company", ...). In each family the question with the longest
limit is marked "answer first": adapting can cut your words but can't add new ones.
Company-specific prompts are flagged: the general part can be reused, but the
company-specific sentences are yours to write each time.
"""

from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass, field

FAMILIES: list[tuple[str, str, str]] = [
    ("why_company", "Why this company",
     r"\bwhy (do you want to ((work|intern) (at|for|with)|join)|are you interested in (working|joining)|"
     r"(us|our company)\b)|\binterest(ed)? in (working at|joining|our)\b|"
     r"\bwhat (excites|draws|attracts|interests) you (about|to)\b|\bwhy (here|join)\b"),
    ("why_role", "Why this role or field",
     r"\bwhy (this|the) (role|position|internship|team|field)\b|"
     r"\binterest(ed)? in (this|the) (role|position|internship|field)\b|\bwhy (hardware|software|engineering)\b"),
    ("challenge", "A challenge or failure",
     r"\b(challenge|challenging|obstacle|difficult|difficulty|failure|failed|mistake|setback|overc[oa]me)\b"),
    ("teamwork", "Teamwork and conflict",
     r"\b(team ?work|teammates?|collaborat\w*|conflict|disagree\w*|worked (with|in) a team)\b"),
    ("leadership", "Leadership and initiative",
     r"\b(lead|led|leader\w*|initiative|ownership|took charge)\b"),
    ("project", "A project you're proud of",
     r"\b(projects?|built|build|proud|designed|technical (work|experience))\b"),
    ("learning", "Goals and what you want to learn",
     r"\b(career goals?|goals?|five years|5 years|hope to (learn|gain)|want to learn|"
     r"learn from|grow)\b"),
    ("about_you", "About you",
     r"\b(tell us about yourself|introduce yourself|describe yourself|about you|"
     r"background|anything else)\b"),
]
OTHER = ("other", "Other questions")
_COMPILED = [(k, label, re.compile(p, re.I)) for k, label, p in FAMILIES]
_US = re.compile(r"\b(us|our (team|company|mission|products?|values|culture))\b", re.I)
_SUFFIX = re.compile(r"\b(inc|llc|ltd|corp|corporation|co|company|technologies|labs)\b\.?", re.I)


def family_of(prompt: str) -> tuple[str, str]:
    for key, label, rx in _COMPILED:
        if rx.search(prompt):
            return key, label
    return OTHER


def _norm_company(c: str) -> str:
    return " ".join(_SUFFIX.sub(" ", re.sub(r"[^\w\s]", " ", c)).split()).casefold()


def company_specific(prompt: str, company: str) -> bool:
    if family_of(prompt)[0] == "why_company" or _US.search(prompt):
        return True
    name = _norm_company(company)
    return bool(name) and len(name) >= 3 and re.search(
        rf"\b{re.escape(name)}\b", " ".join(re.sub(r"[^\w\s]", " ", prompt).split()).casefold()
    ) is not None


@dataclass
class Item:
    qid: int
    app_id: int
    company: str
    title: str
    prompt: str
    char_limit: int | None
    status: str
    company_specific: bool
    first: bool = False


@dataclass
class Family:
    key: str
    label: str
    open: list[Item] = field(default_factory=list)
    approved: list[Item] = field(default_factory=list)


def group(conn: sqlite3.Connection) -> list[Family]:
    rows = conn.execute(
        """SELECT q.id, q.application_id, q.prompt, q.char_limit, q.status, p.company, p.title
           FROM questions q JOIN applications a ON a.id = q.application_id
           JOIN postings p ON p.id = a.posting_id
           WHERE a.status NOT IN ('submitted', 'interview', 'closed') OR q.status != 'approved'
           ORDER BY q.id""").fetchall()
    fams: dict[str, Family] = {}
    for r in rows:
        key, label = family_of(r["prompt"])
        f = fams.setdefault(key, Family(key, label))
        it = Item(r["id"], r["application_id"], r["company"], r["title"], r["prompt"],
                  r["char_limit"], r["status"], company_specific(r["prompt"], r["company"]))
        (f.approved if r["status"] == "approved" else f.open).append(it)
    order = {k: i for i, (k, _, _) in enumerate(FAMILIES + [(*OTHER, "")])}
    out = sorted((f for f in fams.values() if f.open), key=lambda f: order[f.key])
    for f in out:
        # Longest limit first (no limit counts as longest); ties: oldest question.
        f.open.sort(key=lambda i: (-(i.char_limit or 10**9), i.qid))
        if not f.approved:
            f.open[0].first = True
    return out
