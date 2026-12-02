"""Applications, questions and approvals. The ONLY module that changes question status.

Invariant (PLAN §7.6): a question becomes `approved` only through
  - approve_own_text(): text Colin typed himself, or
  - approve_proposal(): an adaptation of Colin's answers that passes adapt_guard
    *again at approval time* (the stored verdict is never trusted), after an
    explicit Approve click.
Both go through _set_approved(). tests/test_workflow.py fails if any other code
writes 'approved' or calls _set_approved.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import date

from . import adapt_guard, research
from .db import now
from .library import Library, LibraryError

APP_STATUSES: list[tuple[str, str]] = [
    ("found", "Found"), ("filling", "Filling"), ("waiting", "Waiting on you"),
    ("ready", "Ready to submit"), ("submitted", "Submitted"), ("interview", "Interview"),
    ("closed", "Closed"),
]
APP_STATUS_KEYS = [k for k, _ in APP_STATUSES]
PROMPT_MAX = 4000
FIELD_HINT_MAX = 200
SKIP_REASON_MAX = 40


class WorkflowError(Exception):
    pass


@dataclass(frozen=True)
class Approval:
    question_id: int
    answer_id: str  # answers/<id>.md now holding the approved text
    new_file: bool


# --- inbox triage + applications ------------------------------------------------

def triage(conn: sqlite3.Connection, posting_id: int, decision: str,
           reason: str | None = None) -> int | None:
    """Record Apply / Skip / Later. Apply also creates the application; returns its id."""
    if decision not in ("apply", "skip", "later"):
        raise WorkflowError(f"unknown decision {decision!r}")
    reason = " ".join((reason or "").split())[:SKIP_REASON_MAX] or None
    if decision != "skip":
        reason = None
    if conn.execute("SELECT 1 FROM postings WHERE id = ?", (posting_id,)).fetchone() is None:
        raise WorkflowError(f"no posting #{posting_id}")
    with conn:
        conn.execute(
            """INSERT INTO triage (posting_id, decision, reason, decided_at) VALUES (?, ?, ?, ?)
               ON CONFLICT (posting_id) DO UPDATE SET decision = excluded.decision,
               reason = excluded.reason, decided_at = excluded.decided_at""",
            (posting_id, decision, reason, now()),
        )
    return create_application(conn, posting_id) if decision == "apply" else None


def create_application(conn: sqlite3.Connection, posting_id: int) -> int:
    ts = now()
    with conn:
        conn.execute(
            "INSERT OR IGNORE INTO applications (posting_id, created_at, updated_at) "
            "VALUES (?, ?, ?)", (posting_id, ts, ts))
    return conn.execute("SELECT id FROM applications WHERE posting_id = ?",
                        (posting_id,)).fetchone()["id"]


def set_status(conn: sqlite3.Connection, app_id: int, status: str) -> None:
    if status not in APP_STATUS_KEYS:
        raise WorkflowError(f"unknown status {status!r}")
    with conn:
        cur = conn.execute("UPDATE applications SET status = ?, updated_at = ? WHERE id = ?",
                           (status, now(), app_id))
    if cur.rowcount == 0:
        raise WorkflowError(f"no application #{app_id}")


def set_deadline(conn: sqlite3.Connection, app_id: int, deadline: str | None) -> None:
    if deadline:
        try:
            deadline = date.fromisoformat(deadline).isoformat()
        except ValueError:
            raise WorkflowError(f"deadline must be YYYY-MM-DD, got {deadline!r}") from None
    with conn:
        conn.execute("UPDATE applications SET deadline = ?, updated_at = ? WHERE id = ?",
                     (deadline or None, now(), app_id))


def posting_names(conn: sqlite3.Connection, app_id: int) -> list[str]:
    """Names a proposal may swap in: company and role title from the posting."""
    r = conn.execute(
        """SELECT p.company, p.title FROM applications a JOIN postings p ON p.id = a.posting_id
           WHERE a.id = ?""", (app_id,)).fetchone()
    if r is None:
        raise WorkflowError(f"no application #{app_id}")
    return [r["company"], r["title"]]


def _sync_app_status(conn: sqlite3.Connection, app_id: int) -> None:
    """Move between Filling/Waiting on you/Ready to submit as questions change."""
    row = conn.execute("SELECT status FROM applications WHERE id = ?", (app_id,)).fetchone()
    counts = conn.execute(
        "SELECT COUNT(*) AS n, SUM(status = 'approved') AS done FROM questions "
        "WHERE application_id = ?", (app_id,)).fetchone()
    n, done = counts["n"], counts["done"] or 0
    status = row["status"]
    new = status
    if status in ("found", "filling", "ready") and n and done < n:
        new = "waiting"
    elif status == "waiting" and n and done == n:
        new = "ready"
    if new != status:
        conn.execute("UPDATE applications SET status = ?, updated_at = ? WHERE id = ?",
                     (new, now(), app_id))


# --- questions --------------------------------------------------------------------

def add_question(conn: sqlite3.Connection, app_id: int, prompt: str,
                 char_limit: int | None = None, field_hint: str | None = None) -> int:
    """Queue an open-ended question for Colin. Prompt text is untrusted page data."""
    prompt = (prompt or "").strip()[:PROMPT_MAX]
    if not prompt:
        raise WorkflowError("question prompt is empty")
    if char_limit is not None and char_limit <= 0:
        raise WorkflowError("char_limit must be positive")
    posting_names(conn, app_id)  # existence check
    with conn:
        cur = conn.execute(
            "INSERT INTO questions (application_id, prompt, char_limit, field_hint, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (app_id, prompt, char_limit, (field_hint or "").strip()[:FIELD_HINT_MAX] or None, now()))
        _sync_app_status(conn, app_id)
    return cur.lastrowid


def _prompt_key(prompt: str) -> str:
    return " ".join(prompt.split()).casefold()


def find_question(conn: sqlite3.Connection, app_id: int, prompt: str) -> sqlite3.Row | None:
    """The question already queued for this application with the same prompt text."""
    key = _prompt_key(prompt[:PROMPT_MAX])
    for q in conn.execute("SELECT * FROM questions WHERE application_id = ? ORDER BY id",
                          (app_id,)):
        if _prompt_key(q["prompt"]) == key:
            return q
    return None


def queue_question(conn: sqlite3.Connection, app_id: int, prompt: str,
                   char_limit: int | None = None,
                   field_hint: str | None = None) -> tuple[sqlite3.Row, bool]:
    """Find-or-add, so running pass 1 twice doesn't queue a question twice.
    Returns (question row, newly added)."""
    existing = find_question(conn, app_id, (prompt or "").strip())
    if existing is not None:
        return existing, False
    return get_question(conn, add_question(conn, app_id, prompt, char_limit, field_hint)), True


def get_question(conn: sqlite3.Connection, qid: int) -> sqlite3.Row:
    q = conn.execute("SELECT * FROM questions WHERE id = ?", (qid,)).fetchone()
    if q is None:
        raise WorkflowError(f"no question #{qid}")
    return q


def set_char_limit(conn: sqlite3.Connection, qid: int, char_limit: int | None) -> None:
    q = get_question(conn, qid)
    if q["status"] == "approved":
        raise WorkflowError("reopen the question before changing its limit")
    if char_limit is not None and char_limit <= 0:
        raise WorkflowError("char_limit must be positive")
    with conn:
        conn.execute("UPDATE questions SET char_limit = ? WHERE id = ?", (char_limit, qid))


def delete_question(conn: sqlite3.Connection, qid: int) -> None:
    q = get_question(conn, qid)
    with conn:
        conn.execute("UPDATE questions SET approved_use_id = NULL WHERE id = ?", (qid,))
        conn.execute("DELETE FROM answer_uses WHERE question_id = ?", (qid,))
        conn.execute("DELETE FROM questions WHERE id = ?", (qid,))
        _sync_app_status(conn, q["application_id"])


def record_proposal(conn: sqlite3.Connection, qid: int, source_ids: list[str], text: str,
                    guard: adapt_guard.GuardResult, cost_usd: float | None = None) -> int:
    """Store an adaptation and its guard verdict. Never approves anything."""
    q = get_question(conn, qid)
    if q["status"] == "approved":
        raise WorkflowError("question is already approved")
    with conn:
        cur = conn.execute(
            "INSERT INTO answer_uses (question_id, origin, source_ids, text, guard, accepted, "
            "cost_usd, created_at) VALUES (?, 'adapted', ?, ?, ?, ?, ?, ?)",
            (qid, json.dumps(source_ids), text, json.dumps(guard.to_dict()), int(guard.accepted),
             cost_usd, now()))
        if guard.accepted and q["status"] == "open":
            conn.execute("UPDATE questions SET status = 'proposed' WHERE id = ?", (qid,))
    return cur.lastrowid


def get_use(conn: sqlite3.Connection, qid: int, use_id: int) -> sqlite3.Row:
    u = conn.execute("SELECT * FROM answer_uses WHERE id = ? AND question_id = ?",
                     (use_id, qid)).fetchone()
    if u is None:
        raise WorkflowError(f"no proposal #{use_id} for question #{qid}")
    return u


def recheck_use(conn: sqlite3.Connection, lib: Library, qid: int,
                use: sqlite3.Row) -> adapt_guard.GuardResult:
    """Run adapt_guard again on a stored adaptation, against the sources as they are now."""
    q = get_question(conn, qid)
    sources = [lib.get(sid).body for sid in json.loads(use["source_ids"])]
    return adapt_guard.check(sources, use["text"], posting_names(conn, q["application_id"]))


def _passes(conn: sqlite3.Connection, lib: Library, qid: int, use: sqlite3.Row) -> bool:
    try:
        return recheck_use(conn, lib, qid, use).accepted
    except LibraryError:
        return False


def _check_limit(q: sqlite3.Row, text: str) -> None:
    if q["char_limit"] and len(text) > q["char_limit"]:
        raise WorkflowError(f"text is {len(text)} characters; the limit is {q['char_limit']}")


def _written_for(conn: sqlite3.Connection, app_id: int) -> str:
    company, title = posting_names(conn, app_id)
    return f"{company}, {title}, {date.today():%Y-%m}"


def _save_to_library(conn: sqlite3.Connection, lib: Library, q: sqlite3.Row, text: str,
                     *, source_ids: list[str]) -> tuple[str, bool]:
    existing = lib.find_by_body(text)
    if existing:
        return existing.id, False
    tags: list[str] = []
    for sid in source_ids:
        for t in lib.get(sid).meta.tags:
            if t not in tags:
                tags.append(t)
    company, _ = posting_names(conn, q["application_id"])
    answer_id = lib.create(
        base_id=f"{date.today().isoformat()}-{company}-q{q['id']}", body=text, prompt=q["prompt"],
        tags=tags, written_for=_written_for(conn, q["application_id"]),
        derived_from=source_ids[0] if source_ids else None,
    )
    return answer_id, True


def _set_approved(conn: sqlite3.Connection, qid: int, text: str, use_id: int,
                  answer_id: str) -> None:
    with conn:
        conn.execute(
            "UPDATE questions SET status = 'approved', approved_text = ?, approved_use_id = ?, "
            "answer_id = ?, approved_at = ? WHERE id = ?",
            (text, use_id, answer_id, now(), qid))
        app_id = conn.execute("SELECT application_id FROM questions WHERE id = ?",
                              (qid,)).fetchone()[0]
        _sync_app_status(conn, app_id)


def _check_talking_points(conn: sqlite3.Connection, q: sqlite3.Row, text: str) -> None:
    """Talking points are ideas, never answer text (PLAN §8): refuse a copied run."""
    company, _ = posting_names(conn, q["application_id"])
    points = [p["text"] for p in research.latest_points(conn, company)]
    copies = adapt_guard.talking_point_copies(text, points)
    if copies:
        raise WorkflowError(
            f"your text copies a talking point word for word (“{copies[0].text}”). "
            "Talking points are ideas to cover, not text to paste; put it in your own words.")


def approve_own_text(conn: sqlite3.Connection, lib: Library, qid: int, text: str,
                     *, based_on_use_id: int | None = None) -> Approval:
    """Approve text Colin wrote or edited himself in the writing box."""
    q = get_question(conn, qid)
    text = (text or "").strip()
    if not text:
        raise WorkflowError("answer is empty")
    _check_limit(q, text)
    # Model text that failed the guard must not slip in through the writing box.
    norm = " ".join(text.split())
    for u in conn.execute("SELECT * FROM answer_uses WHERE question_id = ? AND origin = 'adapted'",
                          (qid,)).fetchall():
        if " ".join(u["text"].split()) == norm and not _passes(conn, lib, qid, u):
            raise WorkflowError("this is a rejected proposal; edit it yourself first")
    _check_talking_points(conn, q, text)
    source_ids: list[str] = []
    if based_on_use_id is not None:
        source_ids = json.loads(get_use(conn, qid, based_on_use_id)["source_ids"])
    answer_id, new = _save_to_library(conn, lib, q, text, source_ids=source_ids)
    with conn:
        use_id = conn.execute(
            "INSERT INTO answer_uses (question_id, origin, source_ids, text, created_at) "
            "VALUES (?, 'colin', ?, ?, ?)", (qid, json.dumps(source_ids), text, now())).lastrowid
    _set_approved(conn, qid, text, use_id, answer_id)
    return Approval(qid, answer_id, new)


def approve_proposal(conn: sqlite3.Connection, lib: Library, qid: int, use_id: int) -> Approval:
    """Approve an adaptation after Colin reviewed its diff. Re-runs adapt_guard first."""
    q = get_question(conn, qid)
    use = get_use(conn, qid, use_id)
    if use["origin"] != "adapted":
        raise WorkflowError("not an adaptation")
    try:
        result = recheck_use(conn, lib, qid, use)
    except LibraryError as e:
        raise WorkflowError(f"can't re-check this proposal: {e}") from None
    if not result.accepted:
        raise WorkflowError("adapt_guard rejects this text: " + "; ".join(result.reasons))
    _check_limit(q, use["text"])
    source_ids = json.loads(use["source_ids"])
    answer_id, new = _save_to_library(conn, lib, q, use["text"], source_ids=source_ids)
    _set_approved(conn, qid, use["text"], use_id, answer_id)
    return Approval(qid, answer_id, new)


def reopen(conn: sqlite3.Connection, qid: int) -> None:
    q = get_question(conn, qid)
    has_proposal = conn.execute(
        "SELECT 1 FROM answer_uses WHERE question_id = ? AND origin = 'adapted' AND accepted = 1",
        (qid,)).fetchone()
    with conn:
        conn.execute(
            "UPDATE questions SET status = ?, approved_text = NULL, approved_use_id = NULL, "
            "answer_id = NULL, approved_at = NULL WHERE id = ?",
            ("proposed" if has_proposal else "open", qid))
        _sync_app_status(conn, q["application_id"])


def approved_answer(conn: sqlite3.Connection, qid: int) -> str | None:
    """What pass 2 may paste: approved text, or None ("not ready")."""
    q = get_question(conn, qid)
    return q["approved_text"] if q["status"] == "approved" else None
