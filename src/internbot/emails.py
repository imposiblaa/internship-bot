"""Application emails -> suggested status changes (PLAN Phase 4).

Emails reach the app two ways, never through Gmail access of its own:
- the `report_email` MCP tool, which `/check-email` on the laptop calls for each
  application email Claude Code finds in Colin's Gmail, and
- the "Paste an email" form on the Tracker page.

Everything here is code: classifying (fixed phrase lists, no LLM), matching to an
application (company names with word boundaries), and the suggestion. Nothing
changes an application's status by itself; Colin applies or dismisses each event
in the Tracker. Email text is untrusted data: only the sender, subject and a short
snippet are stored, and they're shown escaped.
"""

from __future__ import annotations

import hashlib
import re
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parseaddr, parsedate_to_datetime

from . import db, workflow
from .text import clean_text, html_to_text

KINDS = ("confirmation", "rejection", "interview", "assessment", "offer", "other")
SNIPPET_MAX = 300
SENDER_MAX = 300
SUBJECT_MAX = 300
BODY_MAX = 200_000
MESSAGE_ID_MAX = 300

# Status each kind points to. Offers stay in Interview (keep the board simple).
KIND_STATUS: dict[str, str | None] = {
    "confirmation": "submitted", "interview": "interview", "assessment": "interview",
    "offer": "interview", "rejection": "closed", "other": None,
}

# Phrases are matched on normalized text (lowercase, punctuation -> spaces), so write
# them that way. Order of the checks in classify() decides ties.
_PHRASES: dict[str, list[str]] = {
    "offer": [
        r"pleased to offer", r"happy to offer", r"excited to offer", r"offer letter",
        r"extend (?:you )?an offer", r"offer of employment", r"offer of internship",
        r"internship offer", r"accept (?:the|this|your) offer",
    ],
    "rejection": [
        r"not (?:be )?moving forward", r"not to move forward", r"move forward with (?:other|another)", r"other candidates", r"another candidate",
        r"other applicants", r"position has been filled", r"role has been filled",
        r"no longer (?:being )?considered", r"no longer considering", r"not been selected",
        r"were not selected", r"not selected", r"regret to inform",
        r"(?:will not|wont) be (?:proceeding|progressing|moving)", r"not (?:to )?proceed",
        r"decided to pursue other", r"pursue other candidates", r"unable to offer you",
        r"not able to offer you", r"(?:position|role|opening) is no longer available",
        r"we have decided not to",
    ],
    "assessment": [
        r"coding challenge", r"online assessment", r"technical assessment", r"coding assessment",
        r"hackerrank", r"hacker rank", r"codesignal", r"code signal", r"codility", r"hirevue",
        r"take home", r"skills assessment", r"complete (?:the|an|this|your) assessment",
    ],
    "interview": [
        r"schedule (?:an|your|a) interview", r"interview invitation", r"invite you to (?:an )?interview",
        r"invitation to interview", r"phone screen", r"phone interview", r"video interview",
        r"technical interview", r"first round", r"next round", r"interview availability",
        r"availability for (?:an|a|the) (?:interview|call|chat|phone)",
        r"schedule (?:a|some) time (?:to|with)", r"recruiter (?:call|screen)",
    ],
    "confirmation": [
        r"received your application", r"application (?:has been |was |is )?received",
        r"thank you for applying", r"thanks for applying", r"thank you for your application",
        r"thanks for your application", r"application (?:has been |was )?submitted",
        r"successfully (?:submitted|applied)", r"application confirmation",
        r"we got your application", r"confirm(?:ing)? (?:receipt|that we received)",
    ],
}
# "unfortunately" alone is a rejection only when nothing stronger matched; an interview
# email can say "unfortunately the 2pm slot is gone".
_WEAK_REJECTION = r"unfortunately"
# "next steps" counts as interview only with the word interview somewhere.
_NEXT_STEPS = r"next steps"

_COMPILED = {k: [re.compile(rf"(?<![a-z0-9]){p}(?![a-z0-9])") for p in ps]
             for k, ps in _PHRASES.items()}
_WEAK_RE = re.compile(rf"(?<![a-z0-9]){_WEAK_REJECTION}(?![a-z0-9])")
_NEXT_RE = re.compile(rf"(?<![a-z0-9]){_NEXT_STEPS}(?![a-z0-9])")
_INTERVIEW_WORD = re.compile(r"(?<![a-z0-9])interview(?:s|ing)?(?![a-z0-9])")

# Company suffixes ignored when matching ("Example Robotics, Inc." == "Example Robotics").
_SUFFIXES = {"inc", "incorporated", "llc", "l l c", "corp", "corporation", "co", "company",
             "ltd", "limited", "plc", "gmbh", "lp", "llp", "ag", "sa"}
# Names too generic to find in free text. They still match the sender's name/address.
_COMMON = {
    "other", "general", "global", "first", "united", "american", "national", "international",
    "apple", "amazon", "meta", "block", "square", "box", "slack", "notion", "figma", "zoom",
    "target", "visa", "oracle", "intel", "signal", "discord", "stripe", "ramp", "brex",
    "the", "team", "careers", "jobs", "talent", "recruiting", "hiring", "university", "group",
    "systems", "technologies", "labs", "lab", "robotics", "energy", "health", "capital",
    "data", "cloud", "software", "solutions", "partners", "ventures", "digital", "studio",
}
_MIN_TEXT_LEN = 4  # shorter keys ("HP", "AMD", "IBM") only match the sender
# Address parts that say nothing about the company (ATS and mail hosts).
_GENERIC_ADDR = {"us", "eu", "uk", "mail", "email", "mailer", "noreply", "donotreply", "reply",
                 "notifications", "notification", "jobs", "careers", "talent", "recruiting",
                 "hiring", "hr", "team", "info", "app", "apps", "greenhouse", "greenhousemail",
                 "lever", "hire", "ashbyhq", "myworkday", "workday", "icims", "smartrecruiters",
                 "jobvite", "gmail", "outlook", "google", "googlemail"}


def normalize(s: str | None) -> str:
    """Lowercase, apostrophes dropped, other punctuation -> spaces, whitespace collapsed."""
    s = (s or "").lower().replace("’", "'").replace("&amp;", "&")
    s = re.sub(r"(?<=[a-z])'(?=[a-z])", "", s)  # don't -> dont, won't -> wont
    s = re.sub(r"[^a-z0-9]+", " ", s)
    return " ".join(s.split())


def classify(subject: str, body: str) -> str:
    """One of KINDS, from fixed phrases in the subject and body. Code only, no LLM."""
    text = normalize(f"{subject}\n{body}")
    hit = {k: any(r.search(text) for r in rs) for k, rs in _COMPILED.items()}
    if _NEXT_RE.search(text) and _INTERVIEW_WORD.search(text):
        hit["interview"] = True
    if hit["offer"]:
        return "offer"
    # Many rejections also thank you for applying: rejection beats confirmation.
    if hit["rejection"]:
        return "rejection"
    if hit["assessment"]:
        return "assessment"
    if hit["interview"]:
        return "interview"
    if _WEAK_RE.search(text):
        return "rejection"
    if hit["confirmation"]:
        return "confirmation"
    return "other"


def _rank(status: str | None) -> int:
    return workflow.APP_STATUS_KEYS.index(status) if status in workflow.APP_STATUS_KEYS else -1


def suggest_status(kind: str, current: str | None) -> str | None:
    """The status this email points to, or None. Never backwards: a late confirmation
    for an app already in Interview suggests nothing."""
    target = KIND_STATUS.get(kind)
    if target is None:
        return None
    if current is not None and _rank(target) <= _rank(current):
        return None
    return target


# --- matching ---------------------------------------------------------------------

def company_keys(company: str) -> list[str]:
    """Normalized names for a company: the full name, and without a legal suffix."""
    full = normalize(company)
    keys = [full] if full else []
    words = full.split()
    while len(words) > 1 and " ".join(words[-1:]) in _SUFFIXES:
        words = words[:-1]
    stripped = " ".join(words)
    if stripped and stripped not in keys:
        keys.append(stripped)
    return keys


def _text_ok(key: str) -> bool:
    return len(key.replace(" ", "")) >= _MIN_TEXT_LEN and key not in _COMMON


def _has(text: str, key: str) -> bool:
    return re.search(rf"(?<![a-z0-9]){re.escape(key)}(?![a-z0-9])", text) is not None


@dataclass(frozen=True)
class Sender:
    name: str      # normalized display name
    local: str     # address before @, compacted
    domains: list[str]  # domain labels, compacted (no TLD)


def parse_sender(sender: str) -> Sender:
    name, addr = parseaddr(sender or "")
    local, _, domain = addr.lower().partition("@")
    labels = [re.sub(r"[^a-z0-9]", "", x) for x in domain.split(".")[:-1]] if domain else []
    return Sender(normalize(name), re.sub(r"[^a-z0-9]", "", local), [x for x in labels if x])


def _matches(company: str, sender: Sender, text: str) -> bool:
    for key in company_keys(company):
        compact = key.replace(" ", "")
        if len(compact) >= 2 and compact not in _GENERIC_ADDR \
                and (compact in sender.domains or compact == sender.local):
            return True
        if len(compact) >= 2 and _has(sender.name, key):
            return True
        if _text_ok(key) and _has(text, key):
            return True
    return False


def match_application(conn: sqlite3.Connection, sender: str, subject: str,
                      body: str) -> tuple[int | None, list[int]]:
    """(application id or None, every candidate id). None when nothing or more than one
    application matches; Colin picks in the Tracker."""
    apps = conn.execute(
        """SELECT a.id, a.status, p.company, p.title FROM applications a
           JOIN postings p ON p.id = a.posting_id ORDER BY a.id""").fetchall()
    s = parse_sender(sender)
    text = normalize(f"{subject}\n{body}")
    found = [a for a in apps if _matches(a["company"], s, text)]
    if len(found) > 1:
        # "Example Robotics" also matches an app at "Example"? Keep the longer name.
        keys = {a["id"]: company_keys(a["company"])[0] for a in found}
        found = [a for a in found if not any(
            o != keys[a["id"]] and _has(o, keys[a["id"]]) for o in keys.values())]
    if len(found) > 1:
        # Two roles at one company: the role title in the email decides.
        by_title = [a for a in found if _has(text, normalize(a["title"]))]
        if len(by_title) == 1:
            found = by_title
    if len(found) > 1:
        open_ = [a for a in found if a["status"] != "closed"]
        if open_:
            found = open_
    ids = [a["id"] for a in found]
    return (ids[0] if len(ids) == 1 else None), ids


# --- storing ----------------------------------------------------------------------

def _plain(body: str) -> str:
    body = body[:BODY_MAX]
    if re.search(r"<(?:p|div|br|html|body|table|span|a)\b", body, re.I):
        body = html_to_text(body) or ""
    return " ".join((clean_text(body) or "").split())


def _received(value: str | None) -> str | None:
    if not value or not value.strip():
        return None
    v = value.strip()[:100]
    try:
        d = datetime.fromisoformat(v.replace("Z", "+00:00"))
    except ValueError:
        try:
            d = parsedate_to_datetime(v)
        except (TypeError, ValueError, IndexError):
            return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=UTC)
    return d.astimezone(UTC).isoformat(timespec="seconds")


def _one_line(s: str | None, limit: int) -> str:
    return " ".join((s or "").split())[:limit]


class EmailError(Exception):
    pass


def report(conn: sqlite3.Connection, sender: str, subject: str, body: str,
           received_at: str | None = None, message_id: str | None = None) -> tuple[dict, bool]:
    """Classify, match and store one email. Returns (event, new). The same message
    reported twice (same message_id, or for pasted mail the same text) is a no-op."""
    sender_s = _one_line(sender, SENDER_MAX)
    subject_s = _one_line(subject, SUBJECT_MAX)
    text = _plain(body or "")
    if not sender_s and not subject_s and not text:
        raise EmailError("empty email: send at least a sender, subject or body")
    mid = _one_line(message_id, MESSAGE_ID_MAX)
    if not mid:
        mid = "sha256:" + hashlib.sha256(
            f"{sender_s}\n{subject_s}\n{text}".encode()).hexdigest()
    old = conn.execute("SELECT id FROM email_events WHERE message_id = ?", (mid,)).fetchone()
    if old is not None:
        return get_event(conn, old["id"]), False
    kind = classify(subject_s, text)
    app_id, _ = match_application(conn, sender_s, subject_s, text)
    current = None
    if app_id is not None:
        current = conn.execute("SELECT status FROM applications WHERE id = ?",
                               (app_id,)).fetchone()["status"]
    with conn:
        cur = conn.execute(
            """INSERT OR IGNORE INTO email_events (message_id, received_at, sender, subject,
                 snippet, kind, application_id, suggested_status, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (mid, _received(received_at), sender_s, subject_s, text[:SNIPPET_MAX] or None, kind,
             app_id, suggest_status(kind, current), db.now()))
    if cur.rowcount == 0:  # raced with another report of the same message
        eid = conn.execute("SELECT id FROM email_events WHERE message_id = ?",
                           (mid,)).fetchone()["id"]
        return get_event(conn, eid), False
    return get_event(conn, cur.lastrowid), True


def get_event(conn: sqlite3.Connection, event_id: int) -> dict:
    r = conn.execute(
        """SELECT e.*, a.status AS app_status, p.company, p.title FROM email_events e
           LEFT JOIN applications a ON a.id = e.application_id
           LEFT JOIN postings p ON p.id = a.posting_id WHERE e.id = ?""", (event_id,)).fetchone()
    if r is None:
        raise EmailError(f"no email event #{event_id}")
    d = dict(r)
    # Recomputed against the app's status now, so a stale suggestion never moves it back.
    d["suggestion"] = (suggest_status(d["kind"], d["app_status"])
                       if d["application_id"] is not None else d["suggested_status"])
    return d


def open_events(conn: sqlite3.Connection) -> list[dict]:
    ids = [r["id"] for r in conn.execute(
        "SELECT id FROM email_events WHERE status = 'open' ORDER BY id DESC").fetchall()]
    return [get_event(conn, i) for i in ids]


def _open(conn: sqlite3.Connection, event_id: int) -> dict:
    e = get_event(conn, event_id)
    if e["status"] != "open":
        raise EmailError(f"email event #{event_id} is already {e['status']}")
    return e


def set_application(conn: sqlite3.Connection, event_id: int, app_id: int | None) -> dict:
    """Colin picks (or clears) the application an email is about."""
    _open(conn, event_id)
    kind = conn.execute("SELECT kind FROM email_events WHERE id = ?",
                        (event_id,)).fetchone()["kind"]
    current = None
    if app_id is not None:
        row = conn.execute("SELECT status FROM applications WHERE id = ?", (app_id,)).fetchone()
        if row is None:
            raise EmailError(f"no application #{app_id}")
        current = row["status"]
    with conn:
        conn.execute("UPDATE email_events SET application_id = ?, suggested_status = ? "
                     "WHERE id = ?", (app_id, suggest_status(kind, current), event_id))
    return get_event(conn, event_id)


def apply(conn: sqlite3.Connection, event_id: int) -> dict:
    """Colin clicked Apply: move the matched application to the suggested status."""
    e = _open(conn, event_id)
    if e["application_id"] is None:
        raise EmailError("pick the application this email is about first")
    if e["suggestion"] is None:
        raise EmailError(f"nothing to apply: the application is already {e['app_status']}")
    try:
        workflow.set_status(conn, e["application_id"], e["suggestion"])
    except workflow.WorkflowError as err:
        raise EmailError(str(err)) from None
    with conn:
        conn.execute("UPDATE email_events SET status = 'applied', suggested_status = ?, "
                     "decided_at = ? WHERE id = ?", (e["suggestion"], db.now(), event_id))
    return get_event(conn, event_id)


def dismiss(conn: sqlite3.Connection, event_id: int) -> dict:
    _open(conn, event_id)
    with conn:
        conn.execute("UPDATE email_events SET status = 'dismissed', decided_at = ? WHERE id = ?",
                     (db.now(), event_id))
    return get_event(conn, event_id)
