"""What `internbot status` and the web Status page show: run history, source errors,
the scoring backlog, stuck postings, deadlines and things waiting on Colin."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, field

from . import reminders


@dataclass
class Status:
    runs: list[dict] = field(default_factory=list)
    source_errors: list[dict] = field(default_factory=list)
    backlog: int = 0
    score_failed: int = 0
    postings_active: int = 0
    scored: int = 0
    due: list[reminders.Due] = field(default_factory=list)
    open_questions: int = 0
    open_tuning: int = 0
    open_emails: int = 0
    week_cost_usd: float = 0.0


def gather(conn: sqlite3.Connection, *, runs: int = 10) -> Status:
    s = Status()
    for r in conn.execute("SELECT * FROM runs ORDER BY id DESC LIMIT ?", (runs,)):
        d = dict(r)
        d["fetched"] = json.loads(d["fetched"] or "{}")
        s.runs.append(d)
    s.source_errors = [dict(r) for r in conn.execute(
        "SELECT source, last_success, last_error FROM fetch_state "
        "WHERE last_error IS NOT NULL ORDER BY source")]
    one = lambda q: conn.execute(q).fetchone()[0]  # noqa: E731
    s.backlog = one("SELECT COUNT(*) FROM postings WHERE stage = 'queued' AND active = 1")
    s.score_failed = one("SELECT COUNT(*) FROM postings WHERE stage = 'score_failed' AND active = 1")
    s.postings_active = one("SELECT COUNT(*) FROM postings WHERE active = 1")
    s.scored = one("SELECT COUNT(*) FROM scores")
    s.open_questions = one("SELECT COUNT(*) FROM questions WHERE status != 'approved'")
    s.open_tuning = one("SELECT COUNT(*) FROM tuning_proposals WHERE status = 'open'")
    s.open_emails = one("SELECT COUNT(*) FROM email_events WHERE status = 'open'")
    s.week_cost_usd = conn.execute(
        "SELECT COALESCE(SUM(cost_usd), 0) FROM runs WHERE started_at >= datetime('now', '-7 days')"
    ).fetchone()[0]
    s.due = reminders.due_soon(conn)
    return s


def lines(s: Status) -> list[str]:
    out = [f"postings: {s.postings_active} active, {s.scored} scored, {s.backlog} waiting to be "
           f"scored, {s.score_failed} failed scoring 3 times",
           f"Claude cost of discovery runs, last 7 days: ${s.week_cost_usd:.2f}"]
    if s.due:
        out.append("\nDeadlines:")
        out += [f"  #{d.app_id} {d.company} | {d.title}: {d.when} ({d.deadline}), "
                f"{d.approved}/{d.questions} answers approved" for d in s.due]
    waiting = [f"{n} {what}" for n, what in (
        (s.open_questions, "questions to answer"), (s.open_tuning, "interests.yaml proposals"),
        (s.open_emails, "email status suggestions")) if n]
    if waiting:
        out.append("\nWaiting on you: " + ", ".join(waiting))
    if s.source_errors:
        out.append("\nSources with errors (last fetch failed):")
        out += [f"  {e['source']}: {e['last_error']} (last success {e['last_success'] or 'never'})"
                for e in s.source_errors]
    out.append("\nRecent runs:")
    if not s.runs:
        out.append("  none yet")
    for r in s.runs:
        state = "ERROR " + r["error"] if r["error"] else (
            "running" if not r["finished_at"] else "ok")
        bad = [k for k, v in r["fetched"].items() if str(v).startswith("ERROR")]
        out.append(f"  {r['started_at'][:16].replace('T', ' ')} {state}: new {r['new']}, "
                   f"queued {r['queued']}, scored {r['scored']} (failed {r['score_failures']}), "
                   f"${r['cost_usd']:.3f}" + (f"; fetch failed: {', '.join(bad)}" if bad else ""))
    return out
