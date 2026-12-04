"""Daily discovery run: fetch -> diff -> prefilter -> enrich -> score."""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field

import httpx

from . import db
from .fetchers import ats, simplify
from .fetchers._util import make_client
from .fetchers.enrich import Enricher
from .models import Posting
from .prefilter import check, priority
from .schemas.interests import Interests
from .schemas.profile import Profile
from .scoring import Runner, ScoreOutcome, _run, context_hash, score_posting

log = logging.getLogger(__name__)

# Called with a short human-readable phase ("fetching simplify", "scoring 3/40").
Progress = Callable[[str], None]


def _quiet(_: str) -> None:
    pass


@dataclass
class RunReport:
    fetched: dict[str, str] = field(default_factory=dict)
    new: int = 0
    deactivated: int = 0
    filtered: int = 0
    duplicates: int = 0
    queued: int = 0
    scored: int = 0
    score_failures: int = 0
    rescored: int = 0
    requeued_all: int = 0
    cost_usd: float = 0.0
    backlog: int = 0

    def lines(self) -> list[str]:
        out = [f"  {src}: {msg}" for src, msg in self.fetched.items()]
        out.append(f"new {self.new}, taken down {self.deactivated}; prefilter dropped "
                   f"{self.filtered} + {self.duplicates} duplicates, queued {self.queued}")
        out.append(f"scored {self.scored} (failed {self.score_failures}), "
                   f"cost ${self.cost_usd:.3f}, still queued {self.backlog}")
        if self.requeued_all:
            out.append(f"re-score all: queued {self.requeued_all} scored postings again")
        if self.rescored:
            out.append(f"re-queued {self.rescored} title-only scores now that a description exists")
        return out


def fetch_all(conn: sqlite3.Connection, client: httpx.Client, interests: Interests,
              report: RunReport, progress: Progress = _quiet) -> None:
    if interests.sources.simplify.enabled:
        progress(f"fetching {simplify.SOURCE}")
        try:
            res = simplify.fetch(client, interests.sources.simplify, db.get_etag(conn, simplify.SOURCE))
            if res.postings is None:
                report.fetched[simplify.SOURCE] = "unchanged since last run"
            else:
                u = db.upsert_postings(conn, simplify.SOURCE, res.postings, full_snapshot=True)
                report.new += u.new
                report.deactivated += u.deactivated
                report.fetched[simplify.SOURCE] = f"{len(res.postings)} listings, {u.new} new"
            db.record_fetch(conn, simplify.SOURCE, etag=res.etag)
        except (httpx.HTTPError, ValueError) as e:
            log.error("simplify fetch failed: %s", e)
            db.record_fetch(conn, simplify.SOURCE, error=str(e))
            report.fetched[simplify.SOURCE] = f"ERROR {e}"

    for entry in interests.watchlist:
        src = ats.source_name(entry)
        progress(f"fetching {src}")
        try:
            postings = ats.fetch_board(client, entry)
            u = db.upsert_postings(conn, src, postings, full_snapshot=True)
            report.new += u.new
            report.deactivated += u.deactivated
            report.fetched[src] = f"{len(postings)} internships, {u.new} new"
            db.record_fetch(conn, src)
        except (httpx.HTTPError, ValueError) as e:
            log.error("%s fetch failed: %s", src, e)
            db.record_fetch(conn, src, error=str(e))
            report.fetched[src] = f"ERROR {e}"


def prefilter_new(conn: sqlite3.Connection, interests: Interests, profile: Profile,
                  report: RunReport) -> None:
    rows = conn.execute("SELECT * FROM postings WHERE stage = 'new' ORDER BY id").fetchall()
    with conn:
        for r in rows:
            p = db.row_to_posting(r)
            reason = check(p, interests, profile)
            if reason is None:
                dup = conn.execute(
                    """SELECT id FROM postings WHERE dedup_key = ? AND id != ?
                       AND stage IN ('queued', 'scored', 'score_failed') LIMIT 1""",
                    (r["dedup_key"], r["id"]),
                ).fetchone()
                if dup:
                    conn.execute("UPDATE postings SET stage = 'duplicate', filter_reason = ? "
                                 "WHERE id = ?", (f"duplicate of #{dup['id']}", r["id"]))
                    report.duplicates += 1
                    continue
                conn.execute("UPDATE postings SET stage = 'queued', filter_reason = NULL, "
                             "priority = ? WHERE id = ?", (priority(p, interests), r["id"]))
                report.queued += 1
            else:
                conn.execute("UPDATE postings SET stage = 'filtered', filter_reason = ? "
                             "WHERE id = ?", (reason, r["id"]))
                report.filtered += 1


def reset_for_refilter(conn: sqlite3.Connection) -> int:
    """Re-run the prefilter on everything not yet scored (after editing interests.yaml)."""
    with conn:
        return conn.execute(
            "UPDATE postings SET stage = 'new' "
            "WHERE stage IN ('queued', 'filtered', 'duplicate') AND active = 1"
        ).rowcount


# Scored postings he's done with: applied to (an application exists) or skipped.
_DONE_WITH = """id NOT IN (SELECT posting_id FROM applications)
                 AND id NOT IN (SELECT posting_id FROM triage WHERE decision IN ('apply', 'skip'))"""


def rescore_candidates(conn: sqlite3.Connection, *, stale_hash: str | None = None) -> int:
    """How many postings "Re-score all" would queue. With stale_hash: only those whose
    score was made under a different student context (unknown/old scores don't count)."""
    q = f"SELECT COUNT(*) FROM postings WHERE stage = 'scored' AND active = 1 AND {_DONE_WITH}"
    args: tuple = ()
    if stale_hash is not None:
        q += (" AND id IN (SELECT posting_id FROM scores WHERE context_hash IS NOT NULL"
              " AND context_hash != ?)")
        args = (stale_hash,)
    return conn.execute(q, args).fetchone()[0]


def queue_rescore(conn: sqlite3.Connection) -> int:
    """Re-score all: put every active scored posting back in the queue, except ones he
    applied to or skipped. The old score stays visible until the new one replaces it.
    Highest current scores go first, ahead of new postings; failures get a fresh budget."""
    with conn:
        return conn.execute(
            f"""UPDATE postings SET stage = 'queued', score_attempts = 0,
                   priority = 1000 + COALESCE(
                       (SELECT score FROM scores WHERE posting_id = postings.id), 0)
               WHERE stage = 'scored' AND active = 1 AND {_DONE_WITH}"""
        ).rowcount


def requeue_with_description(conn: sqlite3.Connection) -> int:
    """Postings scored from the title alone get ONE re-score once a description shows up
    (scores.with_description = 0 -> rescoring sets it to 1, so it can't loop). Scores from
    before migration #4 have NULL there and are left alone."""
    with conn:
        return conn.execute(
            """UPDATE postings SET stage = 'queued', priority = priority + 1000
               WHERE stage = 'scored' AND active = 1
                 AND description IS NOT NULL AND description != ''
                 AND id IN (SELECT posting_id FROM scores WHERE with_description = 0)"""
        ).rowcount


def score_queued(conn: sqlite3.Connection, interests: Interests, profile: Profile,
                 report: RunReport, *, limit: int, client: httpx.Client | None,
                 runner: Runner = _run, progress: Progress = _quiet) -> None:
    rows = conn.execute(
        """SELECT * FROM postings WHERE stage = 'queued' AND active = 1
           ORDER BY priority DESC, posted_at DESC, id LIMIT ?""", (limit,),
    ).fetchall()
    batch: list[tuple[int, Posting]] = []
    enricher = Enricher(client) if client else None
    for i, r in enumerate(rows, 1):
        progress(f"getting descriptions {i}/{len(rows)}")
        p = db.row_to_posting(r)
        if enricher and not p.description and (desc := enricher.description(p)):
            with conn:
                conn.execute("UPDATE postings SET description = ? WHERE id = ?", (desc, r["id"]))
            p = db.row_to_posting(conn.execute("SELECT * FROM postings WHERE id = ?",
                                               (r["id"],)).fetchone())
        batch.append((r["id"], p))

    # Claude calls run in parallel; all DB writes stay on this thread.
    progress(f"scoring 0/{len(batch)}")
    ctx = context_hash(interests, profile)
    with ThreadPoolExecutor(max_workers=interests.scoring.concurrency) as pool:
        futures = {pool.submit(score_posting, p, interests, profile, runner): pid
                   for pid, p in batch}
        for fut in as_completed(futures):
            pid = futures[fut]
            outcome: ScoreOutcome = fut.result()
            report.cost_usd += outcome.cost_usd or 0.0
            if outcome.score is not None:
                db.save_score(conn, pid, outcome.score, model=interests.scoring.model,
                              cost_usd=outcome.cost_usd, context_hash=ctx)
                report.scored += 1
            else:
                log.warning("scoring posting #%d failed: %s", pid, outcome.error)
                db.record_score_failure(conn, pid)
                report.score_failures += 1
            progress(f"scoring {report.scored + report.score_failures}/{len(batch)}")


def run(conn: sqlite3.Connection, interests: Interests, profile: Profile, *,
        fetch: bool = True, score: bool = True, limit: int | None = None, refilter: bool = False,
        rescore: bool = False,
        client: httpx.Client | None = None, runner: Runner = _run,
        progress: Progress = _quiet) -> RunReport:
    report = RunReport()
    run_id = db.start_run(conn)
    own_client = client is None
    client = client or make_client()
    error: str | None = None
    try:
        if fetch:
            fetch_all(conn, client, interests, report, progress)
        progress("prefiltering")
        if refilter:
            log.info("refilter: %d postings reset", reset_for_refilter(conn))
        prefilter_new(conn, interests, profile, report)
        if rescore:
            report.requeued_all = queue_rescore(conn)
        report.rescored = requeue_with_description(conn)
        if score:
            score_queued(conn, interests, profile, report, client=client, runner=runner,
                         limit=limit or interests.scoring.max_postings_per_run,
                         progress=progress)
    except Exception as e:
        error = f"{type(e).__name__}: {e}"
        raise
    finally:
        if own_client:
            client.close()
        report.backlog = conn.execute(
            "SELECT COUNT(*) FROM postings WHERE stage = 'queued' AND active = 1").fetchone()[0]
        db.finish_run(conn, run_id, report, error)
    return report
