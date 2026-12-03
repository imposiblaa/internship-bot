"""Deadline reminders (Phase 4).

In the app: a "Due soon" strip on the Inbox and Tracker, and `internbot status`.
Optional push: set INTERNBOT_NTFY_URL to an ntfy topic URL (self-hosted or
https://ntfy.sh/<long-random-topic>) and the daily run sends one message per
application at 3 days, 1 day and on the day. A push holds only the company, role
title, deadline and answer count, never profile data.
"""

from __future__ import annotations

import logging
import os
import sqlite3
from dataclasses import dataclass
from datetime import date

import httpx

from .db import now

log = logging.getLogger(__name__)

OPEN_STATUSES = ("found", "filling", "waiting", "ready")
DUE_SOON_DAYS = 7
PUSH_AT_DAYS = (3, 1, 0)


@dataclass(frozen=True)
class Due:
    app_id: int
    company: str
    title: str
    status: str
    deadline: str
    days_left: int  # negative = overdue
    questions: int
    approved: int

    @property
    def when(self) -> str:
        d = self.days_left
        if d < 0:
            return f"overdue by {-d} day{'s' if d != -1 else ''}"
        if d == 0:
            return "due today"
        if d == 1:
            return "due tomorrow"
        return f"due in {d} days"


def due_soon(conn: sqlite3.Connection, *, days: int = DUE_SOON_DAYS,
             today: date | None = None) -> list[Due]:
    """Unsubmitted applications with a deadline within `days` (or past), soonest first."""
    today = today or date.today()
    rows = conn.execute(
        f"""SELECT a.id, a.status, a.deadline, p.company, p.title,
                   (SELECT COUNT(*) FROM questions q WHERE q.application_id = a.id) AS nq,
                   (SELECT COUNT(*) FROM questions q WHERE q.application_id = a.id
                      AND q.status = 'approved') AS nd
            FROM applications a JOIN postings p ON p.id = a.posting_id
            WHERE a.deadline IS NOT NULL
              AND a.status IN ({",".join("?" * len(OPEN_STATUSES))})
            ORDER BY a.deadline, a.id""", OPEN_STATUSES).fetchall()
    out = []
    for r in rows:
        left = (date.fromisoformat(r["deadline"]) - today).days
        if left <= days:
            out.append(Due(r["id"], r["company"], r["title"], r["status"], r["deadline"], left,
                           r["nq"], r["nd"]))
    return out


def push_message(d: Due) -> tuple[str, str]:
    title = f"{d.company}: {d.when}"
    body = f"{d.title} (deadline {d.deadline})"
    if d.questions:
        body += f" · {d.approved}/{d.questions} answers approved"
    return title, body


def send_due_pushes(conn: sqlite3.Connection, *, url: str | None = None,
                    client: httpx.Client | None = None, today: date | None = None) -> int:
    """Send each (application, deadline, 3/1/0-day mark) push once. Returns pushes sent."""
    url = url if url is not None else os.environ.get("INTERNBOT_NTFY_URL", "").strip()
    if not url:
        return 0
    if not url.lower().startswith(("https://", "http://")):
        log.warning("INTERNBOT_NTFY_URL must be an http(s) URL; reminders not sent")
        return 0
    sent = 0
    own = client is None
    client = client or httpx.Client(timeout=10)
    try:
        for d in due_soon(conn, days=max(PUSH_AT_DAYS), today=today):
            mark = min((m for m in PUSH_AT_DAYS if d.days_left <= m), default=None)
            if mark is None or d.days_left < 0:
                continue
            key = f"deadline:{d.app_id}:{d.deadline}:{mark}"
            if conn.execute("SELECT 1 FROM reminders_sent WHERE key = ?", (key,)).fetchone():
                continue
            title, body = push_message(d)
            try:
                client.post(url, content=body.encode(), headers={
                    "Title": title.encode("ascii", "replace").decode(),
                    "Tags": "calendar", "Priority": "high" if d.days_left <= 1 else "default",
                }).raise_for_status()
            except httpx.HTTPError as e:
                log.warning("deadline push failed: %s", e)
                continue
            with conn:
                conn.execute("INSERT INTO reminders_sent (key, sent_at) VALUES (?, ?)", (key, now()))
            sent += 1
    finally:
        if own:
            client.close()
    return sent
