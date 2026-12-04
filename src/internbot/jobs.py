"""Discovery runs started from the app (Run now) and by the schedule, one at a time.

A run holds an exclusive lock on `data/.run.lock`, so a Run now click, the scheduler
and a `internbot run` in the container can't overlap. The schedule lives in
`data/schedule.json` (overrides INTERNBOT_RUN_AT) and is re-read by the scheduler
loop, so edits apply without a restart.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import logging
import os
import threading
from collections.abc import Callable, Iterator
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

from . import db, pipeline
from .config import ConfigError, load_interests, load_profile
from .scoring import Runner, _run

log = logging.getLogger(__name__)

LOCK_FILE = ".run.lock"
SCHEDULE_FILE = "schedule.json"
MAX_PER_DAY = 4


class RunBusy(Exception):
    """Another run (app, schedule or CLI) holds the lock."""


@contextlib.contextmanager
def run_lock(root: Path) -> Iterator[None]:
    """Exclusive, non-blocking, cross-process. Released when the process dies, too."""
    root.mkdir(parents=True, exist_ok=True)
    f = open(root / LOCK_FILE, "a+")
    try:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RunBusy("a discovery run is already in progress") from None
        try:
            yield
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)
    finally:
        f.close()


def refilter(root: Path) -> tuple[int, pipeline.RunReport]:
    """Re-apply the prefilter to every unscored posting now (same as `run --refilter`
    without fetching or scoring). Returns (postings reconsidered, report). No Claude calls."""
    profile, interests = load_profile(root), load_interests(root)
    conn = db.connect(root / "tracker.db")
    try:
        n = pipeline.reset_for_refilter(conn)
        report = pipeline.RunReport()
        pipeline.prefilter_new(conn, interests, profile, report)
        return n, report
    finally:
        conn.close()


# --- schedule -------------------------------------------------------------------------

@dataclass(frozen=True)
class Schedule:
    enabled: bool = True
    first: str = "07:00"      # HH:MM local time (TZ)
    per_day: int = 1          # 1-4 runs, evenly spaced from `first`
    from_file: bool = False   # False: the INTERNBOT_RUN_AT default, nothing saved yet

    def times(self) -> list[str]:
        hh, mm = parse_hhmm(self.first)
        start = hh * 60 + mm
        step = 24 * 60 // self.per_day
        return sorted(f"{(start + k * step) // 60 % 24:02d}:{(start + k * step) % 60:02d}"
                      for k in range(self.per_day))

    def next_after(self, now: datetime) -> datetime | None:
        if not self.enabled:
            return None
        cands = []
        for t in self.times():
            hh, mm = parse_hhmm(t)
            c = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
            cands.append(c if c > now else c + timedelta(days=1))
        return min(cands)


def parse_hhmm(s: str) -> tuple[int, int]:
    try:
        hh, mm = (int(x) for x in s.strip().split(":"))
    except ValueError:
        raise ValueError(f"time must be HH:MM, got {s!r}") from None
    if not (0 <= hh <= 23 and 0 <= mm <= 59):
        raise ValueError(f"time must be HH:MM, got {s!r}")
    return hh, mm


def make_schedule(enabled: bool, first: str, per_day: int) -> Schedule:
    hh, mm = parse_hhmm(first)
    if not 1 <= per_day <= MAX_PER_DAY:
        raise ValueError(f"runs per day must be 1 to {MAX_PER_DAY}")
    return Schedule(enabled=enabled, first=f"{hh:02d}:{mm:02d}", per_day=per_day, from_file=True)


def load_schedule(root: Path, default_at: str) -> Schedule:
    path = root / SCHEDULE_FILE
    try:
        d = json.loads(path.read_text(encoding="utf-8"))
        return make_schedule(bool(d["enabled"]), str(d["first"]), int(d["per_day"]))
    except FileNotFoundError:
        pass
    except (ValueError, KeyError, TypeError) as e:
        log.warning("%s is invalid (%s); using INTERNBOT_RUN_AT", path, e)
    try:
        hh, mm = parse_hhmm(default_at)
        return Schedule(first=f"{hh:02d}:{mm:02d}")
    except ValueError:
        return Schedule()


def save_schedule(root: Path, s: Schedule) -> None:
    root.mkdir(parents=True, exist_ok=True)
    d = asdict(s)
    d.pop("from_file")
    tmp = root / (SCHEDULE_FILE + ".tmp")
    tmp.write_text(json.dumps(d, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, root / SCHEDULE_FILE)


# --- runs ---------------------------------------------------------------------------

@dataclass
class RunState:
    trigger: str = ""                   # "manual" | "scheduled"
    options: dict = field(default_factory=dict)
    started_at: datetime | None = None
    finished_at: datetime | None = None
    phase: str = ""
    lines: list[str] = field(default_factory=list)
    error: str | None = None
    refiltered: str | None = None       # note when a save's refilter ran after this run


PipelineFn = Callable[..., pipeline.RunReport]


class RunManager:
    """At most one run per process (plus the file lock across processes)."""

    def __init__(self, root: Path, *, runner: Runner = _run,
                 pipeline_fn: PipelineFn = pipeline.run,
                 extras: Callable[[Path], None] | None = None) -> None:
        self.root = root
        self.runner = runner
        self.pipeline_fn = pipeline_fn
        self.extras = extras
        self._mu = threading.Lock()
        self._thread: threading.Thread | None = None
        self.current: RunState | None = None
        self.last: RunState | None = None
        self._refilter_pending = False

    @property
    def running(self) -> bool:
        return self.current is not None

    def start(self, *, max_score: int | None = None, score: bool = True,
              trigger: str = "manual", rescore: bool = False) -> RunState:
        """Start a run in a background thread. Raises RunBusy if one is going."""
        with self._mu:
            if self.current is not None:
                raise RunBusy("a discovery run is already in progress")
            # Re-score all skips the fetch: it's about the postings already here.
            state = RunState(trigger="re-score all" if rescore else trigger,
                             started_at=datetime.now().astimezone(),
                             options={"max": max_score, "score": score, "rescore": rescore,
                                      "fetch": not rescore}, phase="starting")
            self.current = state
            self._thread = threading.Thread(target=self._run, args=(state,), daemon=True,
                                            name="discovery-run")
            self._thread.start()
        return state

    def run_blocking(self, *, trigger: str = "scheduled") -> RunState | None:
        """For the scheduler: run now on this thread, or skip if one is going."""
        with self._mu:
            if self.current is not None:
                log.info("scheduled run skipped: a run is already in progress")
                return None
            state = RunState(trigger=trigger, started_at=datetime.now().astimezone(),
                             options={"max": None, "score": True}, phase="starting")
            self.current = state
        self._run(state)
        return state

    def wait(self, timeout: float | None = None) -> None:
        t = self._thread
        if t is not None:
            t.join(timeout)

    def request_refilter(self) -> str:
        """After interests/profile change: re-filter now, or right after the current run."""
        with self._mu:
            if self.current is None:
                try:
                    with run_lock(self.root):
                        return _refilter_note(*refilter(self.root))
                except RunBusy:
                    pass
            self._refilter_pending = True
        return ("A discovery run is in progress; unscored postings will be re-filtered "
                "with the new settings as soon as it finishes.")

    def _set_phase(self, state: RunState, phase: str) -> None:
        state.phase = phase

    def _run(self, state: RunState) -> None:
        refilter_first = False
        try:
            with run_lock(self.root):
                with self._mu:
                    refilter_first, self._refilter_pending = self._refilter_pending, False
                profile, interests = load_profile(self.root), load_interests(self.root)
                conn = db.connect(self.root / "tracker.db")
                try:
                    report = self.pipeline_fn(
                        conn, interests, profile, fetch=state.options.get("fetch", True),
                        score=state.options["score"], limit=state.options["max"],
                        refilter=refilter_first, runner=self.runner,
                        progress=lambda p: self._set_phase(state, p),
                        **({"rescore": True} if state.options.get("rescore") else {}))
                finally:
                    conn.close()
                state.lines = report.lines()
                if state.trigger == "scheduled" and self.extras:
                    state.phase = "reminders and weekly tuning"
                    try:
                        self.extras(self.root)
                    except Exception:  # noqa: BLE001 - extras never fail the run
                        log.exception("daily extras failed")
        except RunBusy as e:
            state.error = f"{e} (started outside the app)"
        except ConfigError as e:
            state.error = f"settings need fixing first:\n{e}"
        except Exception as e:  # noqa: BLE001 - shown on the Status page
            log.exception("discovery run failed")
            state.error = f"{type(e).__name__}: {e}"
        finally:
            state.finished_at = datetime.now().astimezone()
            state.phase = "done"
            with self._mu:
                self.last, self.current = state, None
                pending, self._refilter_pending = self._refilter_pending, False
            if pending or (refilter_first and state.error):
                try:
                    with run_lock(self.root):
                        state.refiltered = _refilter_note(*refilter(self.root))
                except (RunBusy, ConfigError) as e:
                    state.refiltered = f"re-filter didn't run: {e}"


def _refilter_note(n: int, report: pipeline.RunReport) -> str:
    if not n and not (report.queued + report.filtered + report.duplicates):
        return "No unscored postings to re-filter yet."
    return (f"Re-filtered {n} unscored posting{'s' if n != 1 else ''} with the new settings: "
            f"{report.queued} queued for scoring, {report.filtered} dropped by the prefilter"
            + (f", {report.duplicates} duplicates" if report.duplicates else "") + ".")
