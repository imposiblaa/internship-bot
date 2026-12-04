"""SQLite tracker (tracker.db).

Posting lifecycle (`stage`):
  new -> filtered | duplicate | queued -> scored | score_failed
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from .models import Posting, dedup_key
from .schemas.score import PostingScore

MAX_SCORE_ATTEMPTS = 3

# Append-only. Each entry runs once; PRAGMA user_version records progress.
MIGRATIONS = [
    """
    CREATE TABLE postings (
        id INTEGER PRIMARY KEY,
        source TEXT NOT NULL,
        external_id TEXT NOT NULL,
        company TEXT NOT NULL,
        title TEXT NOT NULL,
        url TEXT NOT NULL,
        locations TEXT NOT NULL DEFAULT '[]',
        terms TEXT NOT NULL DEFAULT '[]',
        degrees TEXT NOT NULL DEFAULT '[]',
        sponsorship TEXT,
        category TEXT,
        description TEXT,
        posted_at TEXT,
        first_seen TEXT NOT NULL,
        last_seen TEXT NOT NULL,
        active INTEGER NOT NULL DEFAULT 1,
        dedup_key TEXT NOT NULL,
        stage TEXT NOT NULL DEFAULT 'new',
        filter_reason TEXT,
        priority INTEGER NOT NULL DEFAULT 0,
        score_attempts INTEGER NOT NULL DEFAULT 0,
        UNIQUE (source, external_id)
    );
    CREATE INDEX postings_stage ON postings (stage, active);
    CREATE INDEX postings_dedup ON postings (dedup_key);

    CREATE TABLE scores (
        posting_id INTEGER PRIMARY KEY REFERENCES postings (id) ON DELETE CASCADE,
        score INTEGER NOT NULL CHECK (score BETWEEN 0 AND 100),
        matched_interests TEXT NOT NULL,
        eligibility_flags TEXT NOT NULL,
        reason TEXT NOT NULL,
        model TEXT,
        cost_usd REAL,
        scored_at TEXT NOT NULL
    );

    CREATE TABLE fetch_state (
        source TEXT PRIMARY KEY,
        etag TEXT,
        last_success TEXT,
        last_error TEXT
    );
    """,
    # 2: Answer Studio (Phase 2). Question status changes only via workflow.py.
    """
    CREATE TABLE triage (
        posting_id INTEGER PRIMARY KEY REFERENCES postings (id) ON DELETE CASCADE,
        decision TEXT NOT NULL CHECK (decision IN ('apply', 'skip', 'later')),
        reason TEXT,
        decided_at TEXT NOT NULL
    );

    CREATE TABLE applications (
        id INTEGER PRIMARY KEY,
        posting_id INTEGER NOT NULL UNIQUE REFERENCES postings (id),
        status TEXT NOT NULL DEFAULT 'found' CHECK (status IN
            ('found', 'filling', 'waiting', 'ready', 'submitted', 'interview', 'closed')),
        deadline TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    );

    CREATE TABLE questions (
        id INTEGER PRIMARY KEY,
        application_id INTEGER NOT NULL REFERENCES applications (id) ON DELETE CASCADE,
        prompt TEXT NOT NULL,
        char_limit INTEGER CHECK (char_limit IS NULL OR char_limit > 0),
        field_hint TEXT,
        status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'proposed', 'approved')),
        approved_text TEXT,
        approved_use_id INTEGER REFERENCES answer_uses (id),
        answer_id TEXT,
        approved_at TEXT,
        created_at TEXT NOT NULL,
        CHECK ((status = 'approved') = (approved_text IS NOT NULL))
    );
    CREATE INDEX questions_app ON questions (application_id);

    -- Every text that was offered for a question: Colin's own, or an adaptation
    -- of his answers (origin 'adapted', with the adapt_guard verdict).
    CREATE TABLE answer_uses (
        id INTEGER PRIMARY KEY,
        question_id INTEGER NOT NULL REFERENCES questions (id) ON DELETE CASCADE,
        origin TEXT NOT NULL CHECK (origin IN ('colin', 'adapted')),
        source_ids TEXT NOT NULL DEFAULT '[]',
        text TEXT NOT NULL,
        guard TEXT,
        accepted INTEGER,
        cost_usd REAL,
        created_at TEXT NOT NULL
    );
    CREATE INDEX answer_uses_q ON answer_uses (question_id);
    """,
    # 3: autofill (Phase 3). One row per fill_plan call: what was filled, flagged, paused.
    # Holds field labels and actions only, never the typed values.
    """
    CREATE TABLE fill_runs (
        id INTEGER PRIMARY KEY,
        application_id INTEGER NOT NULL REFERENCES applications (id) ON DELETE CASCADE,
        pass INTEGER NOT NULL CHECK (pass IN (1, 2)),
        page_url TEXT,
        fields TEXT NOT NULL,
        created_at TEXT NOT NULL
    );
    CREATE INDEX fill_runs_app ON fill_runs (application_id, id);
    """,
    # 4: Phase 4 (automation). Run history, interests.yaml tuning proposals, email ->
    # status suggestions, company research (talking points), "nothing fits" helper
    # questions, reminders already sent, and re-scoring once a description shows up.
    """
    CREATE TABLE runs (
        id INTEGER PRIMARY KEY,
        started_at TEXT NOT NULL,
        finished_at TEXT,
        fetched TEXT NOT NULL DEFAULT '{}',
        new INTEGER NOT NULL DEFAULT 0,
        deactivated INTEGER NOT NULL DEFAULT 0,
        filtered INTEGER NOT NULL DEFAULT 0,
        duplicates INTEGER NOT NULL DEFAULT 0,
        queued INTEGER NOT NULL DEFAULT 0,
        scored INTEGER NOT NULL DEFAULT 0,
        score_failures INTEGER NOT NULL DEFAULT 0,
        rescored INTEGER NOT NULL DEFAULT 0,
        cost_usd REAL NOT NULL DEFAULT 0,
        backlog INTEGER,
        error TEXT
    );

    -- Claude proposes; Colin accepts (the change is written to interests.yaml) or rejects.
    CREATE TABLE tuning_proposals (
        id INTEGER PRIMARY KEY,
        batch TEXT NOT NULL,
        op TEXT NOT NULL CHECK (op IN ('add', 'remove')),
        path TEXT NOT NULL,
        value TEXT NOT NULL,
        why TEXT NOT NULL,
        evidence TEXT NOT NULL DEFAULT '[]',
        status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'accepted', 'rejected', 'stale')),
        cost_usd REAL,
        created_at TEXT NOT NULL,
        decided_at TEXT
    );

    -- Confirmation / rejection / interview emails, classified in code. Colin applies or
    -- dismisses each suggested status change. Email text is untrusted.
    CREATE TABLE email_events (
        id INTEGER PRIMARY KEY,
        message_id TEXT UNIQUE,
        received_at TEXT,
        sender TEXT NOT NULL,
        subject TEXT NOT NULL,
        snippet TEXT,
        kind TEXT NOT NULL CHECK (kind IN
            ('confirmation', 'rejection', 'interview', 'assessment', 'offer', 'other')),
        application_id INTEGER REFERENCES applications (id) ON DELETE SET NULL,
        suggested_status TEXT,
        status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'applied', 'dismissed')),
        created_at TEXT NOT NULL,
        decided_at TEXT
    );
    CREATE INDEX email_events_status ON email_events (status, id);

    -- One web research run per company (talking points), reused for 30 days.
    CREATE TABLE company_research (
        id INTEGER PRIMARY KEY,
        company_key TEXT NOT NULL,
        company TEXT NOT NULL,
        depth TEXT NOT NULL CHECK (depth IN ('light', 'standard', 'deep')),
        status TEXT NOT NULL DEFAULT 'running' CHECK (status IN ('running', 'done', 'failed')),
        points TEXT NOT NULL DEFAULT '[]',
        error TEXT,
        cost_usd REAL,
        created_at TEXT NOT NULL,
        finished_at TEXT
    );
    CREATE INDEX company_research_key ON company_research (company_key, id);

    -- "Nothing fits" helpers: up to 3 short questions to help Colin think, and typo flags.
    CREATE TABLE question_helpers (
        question_id INTEGER PRIMARY KEY REFERENCES questions (id) ON DELETE CASCADE,
        prompts TEXT NOT NULL DEFAULT '[]',
        cost_usd REAL,
        created_at TEXT NOT NULL
    );

    -- Reminders already sent (deadline pushes), so each goes out once.
    CREATE TABLE reminders_sent (
        key TEXT PRIMARY KEY,
        sent_at TEXT NOT NULL
    );

    ALTER TABLE scores ADD COLUMN with_description INTEGER;
    """,
    # 5: which student context (profile + interests, as sent to Claude) a score was made
    # with, so the app can say "your profile changed since these were scored".
    """
    ALTER TABLE scores ADD COLUMN context_hash TEXT;
    """,
]


def now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def connect(path: Path | str, *, check_same_thread: bool = True) -> sqlite3.Connection:
    conn = sqlite3.connect(path, check_same_thread=check_same_thread)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 5000")  # the web app and the daily run share the file
    conn.execute("PRAGMA journal_mode = WAL")
    migrate(conn)
    return conn


def migrate(conn: sqlite3.Connection) -> None:
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    for i, sql in enumerate(MIGRATIONS[version:], start=version + 1):
        with conn:
            conn.executescript(sql)
            conn.execute(f"PRAGMA user_version = {i}")


@dataclass
class UpsertResult:
    new: int = 0
    updated: int = 0
    deactivated: int = 0


def upsert_postings(
    conn: sqlite3.Connection, source: str, postings: list[Posting], *, full_snapshot: bool
) -> UpsertResult:
    """Diff a fetch against what's stored.

    New active postings are inserted with stage 'new'. Known ones get refreshed.
    Inactive postings we've never seen are not stored at all. With
    full_snapshot=True, stored active postings of this source that are absent
    from the fetch are marked inactive (they were taken down).
    """
    res = UpsertResult()
    ts = now()
    seen: set[str] = set()
    with conn:
        for p in postings:
            seen.add(p.external_id)
            row = conn.execute(
                "SELECT id, active FROM postings WHERE source = ? AND external_id = ?",
                (source, p.external_id),
            ).fetchone()
            cols = dict(
                company=p.company, title=p.title, url=p.url, locations=json.dumps(list(p.locations)),
                terms=json.dumps(list(p.terms)), degrees=json.dumps(list(p.degrees)),
                sponsorship=p.sponsorship, category=p.category, posted_at=p.posted_at,
                active=int(p.active), last_seen=ts,
            )
            if row is None:
                if not p.active:
                    continue
                conn.execute(
                    """INSERT INTO postings (source, external_id, description, first_seen, dedup_key,
                       company, title, url, locations, terms, degrees, sponsorship, category,
                       posted_at, active, last_seen)
                       VALUES (:source, :external_id, :description, :first_seen, :dedup_key,
                       :company, :title, :url, :locations, :terms, :degrees, :sponsorship,
                       :category, :posted_at, :active, :last_seen)""",
                    dict(cols, source=source, external_id=p.external_id, description=p.description,
                         first_seen=ts, dedup_key=dedup_key(p.company, p.title)),
                )
                res.new += 1
            else:
                if row["active"] and not p.active:
                    res.deactivated += 1
                sets = ", ".join(f"{k} = :{k}" for k in cols)
                conn.execute(
                    f"UPDATE postings SET {sets}, description = COALESCE(:description, description) "
                    "WHERE id = :id",
                    dict(cols, description=p.description, id=row["id"]),
                )
                res.updated += 1
        if full_snapshot:
            stale = [
                r["id"] for r in conn.execute(
                    "SELECT id, external_id FROM postings WHERE source = ? AND active = 1", (source,)
                )
                if r["external_id"] not in seen
            ]
            conn.executemany("UPDATE postings SET active = 0 WHERE id = ?", [(i,) for i in stale])
            res.deactivated += len(stale)
    return res


def get_etag(conn: sqlite3.Connection, source: str) -> str | None:
    row = conn.execute("SELECT etag FROM fetch_state WHERE source = ?", (source,)).fetchone()
    return row["etag"] if row else None


def record_fetch(conn: sqlite3.Connection, source: str, *, etag: str | None = None,
                 error: str | None = None) -> None:
    with conn:
        if error is None:
            conn.execute(
                """INSERT INTO fetch_state (source, etag, last_success, last_error)
                   VALUES (?, ?, ?, NULL)
                   ON CONFLICT (source) DO UPDATE SET
                     etag = COALESCE(excluded.etag, etag), last_success = excluded.last_success,
                     last_error = NULL""",
                (source, etag, now()),
            )
        else:
            conn.execute(
                """INSERT INTO fetch_state (source, last_error) VALUES (?, ?)
                   ON CONFLICT (source) DO UPDATE SET last_error = excluded.last_error""",
                (source, f"{now()} {error}"[:500]),
            )


def save_score(conn: sqlite3.Connection, posting_id: int, s: PostingScore,
               *, model: str | None, cost_usd: float | None,
               context_hash: str | None = None) -> None:
    with conn:
        conn.execute(
            """INSERT OR REPLACE INTO scores (posting_id, score, matched_interests,
               eligibility_flags, reason, model, cost_usd, scored_at, with_description,
               context_hash)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?,
                       (SELECT description IS NOT NULL AND description != ''
                        FROM postings WHERE id = ?), ?)""",
            (posting_id, s.score, json.dumps(s.matched_interests), json.dumps(s.eligibility_flags),
             s.reason, model, cost_usd, now(), posting_id, context_hash),
        )
        conn.execute(
            "UPDATE postings SET stage = 'scored', score_attempts = score_attempts + 1 WHERE id = ?",
            (posting_id,),
        )


def record_score_failure(conn: sqlite3.Connection, posting_id: int) -> None:
    with conn:
        conn.execute(
            """UPDATE postings SET score_attempts = score_attempts + 1,
               stage = CASE WHEN score_attempts + 1 >= ? THEN 'score_failed' ELSE stage END
               WHERE id = ?""",
            (MAX_SCORE_ATTEMPTS, posting_id),
        )


def row_to_posting(r: sqlite3.Row) -> Posting:
    return Posting(
        source=r["source"], external_id=r["external_id"], company=r["company"], title=r["title"],
        url=r["url"], active=bool(r["active"]), locations=tuple(json.loads(r["locations"])),
        terms=tuple(json.loads(r["terms"])), degrees=tuple(json.loads(r["degrees"])),
        sponsorship=r["sponsorship"], category=r["category"], description=r["description"],
        posted_at=r["posted_at"],
    )


# --- run history (migration #4) --------------------------------------------------

def start_run(conn: sqlite3.Connection) -> int:
    with conn:
        return conn.execute("INSERT INTO runs (started_at) VALUES (?)", (now(),)).lastrowid


def finish_run(conn: sqlite3.Connection, run_id: int, report, error: str | None = None) -> None:
    """Store a pipeline.RunReport (duck-typed to avoid an import cycle)."""
    with conn:
        conn.execute(
            """UPDATE runs SET finished_at = ?, fetched = ?, new = ?, deactivated = ?,
               filtered = ?, duplicates = ?, queued = ?, scored = ?, score_failures = ?,
               rescored = ?, cost_usd = ?, backlog = ?, error = ? WHERE id = ?""",
            (now(), json.dumps(report.fetched), report.new, report.deactivated, report.filtered,
             report.duplicates, report.queued, report.scored, report.score_failures,
             report.rescored, report.cost_usd, report.backlog,
             error[:500] if error else None, run_id),
        )
