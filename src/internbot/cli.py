"""Command-line entry point: `internbot <command>`."""

from __future__ import annotations

import argparse
import os
import json
import logging
import shutil
import sys
import time
from datetime import datetime, timedelta
from importlib import resources
from pathlib import Path

from . import db, pipeline
from .config import ConfigError, data_dir, load_interests, load_profile
from .schemas import parse_answer
from .schemas.score import lane_for

log = logging.getLogger("internbot")


def cmd_init(root: Path) -> int:
    """Create the data dir skeleton. Never overwrites existing files."""
    root.mkdir(parents=True, exist_ok=True)
    for sub in ("answers", "resume"):
        (root / sub).mkdir(exist_ok=True)
    examples = resources.files("internbot").joinpath("examples")
    for name in ("profile", "interests"):
        dest = root / f"{name}.yaml"
        if dest.exists():
            print(f"exists, left alone: {dest}")
        else:
            with resources.as_file(examples.joinpath(f"{name}.example.yaml")) as src:
                shutil.copyfile(src, dest)
            print(f"created: {dest}")
    print("Next: edit profile.yaml and interests.yaml, then `internbot validate`.")
    return 0


def cmd_validate(root: Path) -> int:
    ok = True
    try:
        profile = load_profile(root)
        print("profile.yaml: OK")
        for f in profile.missing_fields():
            print(f"  FLAG missing: {f} (will be left blank on forms)")
    except ConfigError as e:
        ok = False
        print(f"profile.yaml: ERROR\n{e}")
    try:
        interests = load_interests(root)
        print(f"interests.yaml: OK ({len(interests.interest_names())} interests, "
              f"{len(interests.watchlist)} watchlist boards)")
    except ConfigError as e:
        ok = False
        print(f"interests.yaml: ERROR\n{e}")
    answers = root / "answers"
    if answers.is_dir():
        for path in sorted(answers.glob("*.md")):
            try:
                for w in parse_answer(path).warnings:
                    print(f"answers/{path.name}: WARN {w}")
            except Exception as e:  # noqa: BLE001 - report every bad file
                ok = False
                print(f"answers/{path.name}: ERROR {e}")
    return 0 if ok else 1


def cmd_run(root: Path, *, fetch: bool, score: bool, limit: int | None, refilter: bool) -> int:
    try:
        profile, interests = load_profile(root), load_interests(root)
    except ConfigError as e:
        print(e, file=sys.stderr)
        return 1
    conn = db.connect(root / "tracker.db")
    try:
        report = pipeline.run(conn, interests, profile, fetch=fetch, score=score,
                              limit=limit, refilter=refilter)
    finally:
        conn.close()
    for line in report.lines():
        print(line)
    return 0


def cmd_inbox(root: Path, *, lanes: list[str], limit: int) -> int:
    interests = load_interests(root)
    sc = interests.scoring
    conn = db.connect(root / "tracker.db")
    rows = conn.execute(
        """SELECT p.id, p.company, p.title, p.url, p.locations, s.score,
                  s.matched_interests, s.eligibility_flags, s.reason
           FROM postings p JOIN scores s ON s.posting_id = p.id
           WHERE p.active = 1 ORDER BY s.score DESC, p.posted_at DESC"""
    ).fetchall()
    conn.close()
    for lane in lanes:
        group = [r for r in rows if lane_for(r["score"], sc.min_fit_score, sc.stretch_min) == lane]
        print(f"\n== {lane.upper()} ({len(group)})")
        for r in group[:limit]:
            flags = json.loads(r["eligibility_flags"])
            print(f"[{r['score']:3}] #{r['id']} {r['company']} | {r['title']}")
            print(f"      {', '.join(json.loads(r['locations'])) or '-'} | "
                  f"{', '.join(json.loads(r['matched_interests'])) or '-'}")
            print(f"      {r['reason']}")
            if flags:
                print(f"      FLAGS: {'; '.join(flags)}")
            print(f"      {r['url']}")
    return 0


def cmd_status(root: Path, runs: int) -> int:
    from . import status

    conn = db.connect(root / "tracker.db")
    try:
        for line in status.lines(status.gather(conn, runs=runs)):
            print(line)
    finally:
        conn.close()
    return 0


def next_run(now: datetime, hh: int, mm: int) -> datetime:
    target = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
    return target if target > now else target + timedelta(days=1)


def cmd_daemon(root: Path, at: str, run_now: bool) -> int:
    hh, mm = (int(x) for x in at.split(":"))
    if run_now:
        _safe_run(root)
    while True:
        target = next_run(datetime.now().astimezone(), hh, mm)
        log.info("next run at %s", target.isoformat(timespec="minutes"))
        while (remaining := (target - datetime.now().astimezone()).total_seconds()) > 0:
            time.sleep(min(remaining, 300))
        _safe_run(root)


def _safe_run(root: Path) -> None:
    try:
        cmd_run(root, fetch=True, score=True, limit=None, refilter=False)
    except Exception:  # noqa: BLE001 - the daemon must survive a bad day
        log.exception("run failed")
    try:
        daily_extras(root)
    except Exception:  # noqa: BLE001
        log.exception("daily extras failed")


def daily_extras(root: Path) -> None:
    """After the discovery run: deadline pushes, and the weekly interests.yaml proposals."""
    from . import reminders, tuning

    conn = db.connect(root / "tracker.db")
    try:
        n = reminders.send_due_pushes(conn)
        if n:
            log.info("sent %d deadline reminders", n)
        if tuning.due_for_weekly(conn):
            res = tuning.propose(conn, root)
            log.info("weekly tuning: %s", res.summary())
    finally:
        conn.close()


def cmd_serve(root: Path, host: str, port: int, at: str, scheduler: bool) -> int:
    import uvicorn

    from .web import create_app

    (root / "answers").mkdir(parents=True, exist_ok=True)
    app = create_app(root, scheduler=scheduler, run_at=at)
    uvicorn.run(app, host=host, port=port, log_level="info", proxy_headers=False)
    return 0


def cmd_mcp(root: Path) -> int:
    """MCP over stdio for local development (the server normally runs at /mcp)."""
    from .mcp_server import build_server

    logging.getLogger().handlers.clear()  # stdout is the protocol channel
    logging.basicConfig(level=logging.WARNING, stream=sys.stderr)
    build_server(root).run("stdio")
    return 0


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    p = argparse.ArgumentParser(prog="internbot")
    p.add_argument("--data", type=Path, default=None,
                   help="data dir (default $INTERNBOT_DATA or ./data)")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("init", help="create data dir with example profile/interests")
    sub.add_parser("validate", help="validate profile.yaml, interests.yaml and answers/")
    r = sub.add_parser("run", help="fetch, prefilter and score once")
    r.add_argument("--no-fetch", action="store_true")
    r.add_argument("--no-score", action="store_true", help="skip Claude calls")
    r.add_argument("--max", type=int, default=None, help="max postings to score this run")
    r.add_argument("--refilter", action="store_true",
                   help="re-apply the prefilter to unscored postings (after editing interests.yaml)")
    i = sub.add_parser("inbox", help="print scored postings by lane")
    i.add_argument("--lane", choices=["strong", "stretch", "skip"], action="append")
    i.add_argument("-n", type=int, default=25, help="max per lane")
    s = sub.add_parser("serve", help="Answer Studio web app + daily run (container entrypoint)")
    s.add_argument("--host", default=os.environ.get("INTERNBOT_HOST", "127.0.0.1"))
    s.add_argument("--port", type=int, default=int(os.environ.get("INTERNBOT_PORT", "8000")))
    s.add_argument("--at", default=os.environ.get("INTERNBOT_RUN_AT", "07:00"),
                   help="daily discovery run, HH:MM local time")
    s.add_argument("--no-scheduler", action="store_true", help="web app only, no daily run")
    d = sub.add_parser("daemon", help="daily discovery run only, no web app (headless)")
    d.add_argument("--at", default=os.environ.get("INTERNBOT_RUN_AT", "07:00"),
                   help="HH:MM local time (set TZ); default $INTERNBOT_RUN_AT or 07:00")
    d.add_argument("--run-now", action="store_true")
    st = sub.add_parser("status", help="run history, source errors, backlog, deadlines")
    st.add_argument("-n", type=int, default=10, help="runs to show")
    sub.add_parser("mcp", help="the app's tools for Claude Code, over stdio (local dev; "
                               "`serve` also serves them at /mcp)")
    args = p.parse_args(argv)
    root = (args.data or data_dir()).resolve()

    match args.cmd:
        case "init":
            return cmd_init(root)
        case "validate":
            return cmd_validate(root)
        case "run":
            return cmd_run(root, fetch=not args.no_fetch, score=not args.no_score,
                           limit=args.max, refilter=args.refilter)
        case "inbox":
            return cmd_inbox(root, lanes=args.lane or ["strong", "stretch"], limit=args.n)
        case "serve":
            return cmd_serve(root, args.host, args.port, args.at, not args.no_scheduler)
        case "mcp":
            return cmd_mcp(root)
        case "status":
            return cmd_status(root, args.n)
        case "daemon":
            return cmd_daemon(root, args.at, args.run_now)
    return 2


if __name__ == "__main__":
    sys.exit(main())
