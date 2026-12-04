"""Answer Studio: FastAPI + Jinja2 + HTMX. Tailnet-only, no login (PLAN "Front end").

Because there is no login, two request guards stand in for one:
- Host allow-list (INTERNBOT_ALLOWED_HOSTS): blocks DNS-rebinding pages.
- Every state-changing request must carry the `HX-Request` header that htmx
  sends. A cross-site <form> can't set custom headers, so a job posting page
  open in another tab can't POST here (e.g. to approve text). A foreign Origin
  header on a state change is refused as well.
  The one exception is /mcp (Claude Code's tools), which instead requires a JSON
  body (a cross-site page can't send one without a CORS preflight) and rejects
  any foreign Origin.

Posting and question text is untrusted: Jinja autoescaping stays on, and links
are only rendered for http(s) URLs.
"""

from __future__ import annotations

import asyncio
import contextlib
import fnmatch
import html
import json
import logging
import os
import random
import sqlite3
import threading
from datetime import date, datetime
from pathlib import Path
from typing import Annotated
from urllib.parse import urlsplit

from fastapi import Depends, FastAPI, Form, Request
from fastapi.responses import (FileResponse, HTMLResponse, PlainTextResponse, RedirectResponse,
                               Response)
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from mcp.server.transport_security import TransportSecuritySettings

from .. import (adapt, adapt_guard, db, families, helpers, jobs, locations, pipeline, reminders,
               research, settings, talking_points, tuning, workflow)
from .. import status as status_mod
from ..autofill.service import latest_resume
from ..mcp_server import build_server
from ..config import ConfigError, load_interests, load_profile
from ..library import Library, LibraryError
from ..schemas.answer import word_count
from ..schemas.score import lane_for
from ..scoring import Runner, _run, context_hash
from ..suggest import suggest

log = logging.getLogger(__name__)
HERE = Path(__file__).parent
DEFAULT_ALLOWED_HOSTS = "internships,*.ts.net,localhost,127.0.0.1,100.*,testserver"
LANE_LIMIT = 50
MCP_PATH = "/mcp"


def _host_allowed(host: str, patterns: list[str]) -> bool:
    host = host.rsplit(":", 1)[0] if host.count(":") == 1 else host
    return any(fnmatch.fnmatch(host.lower(), p) for p in patterns)


def _http_url(u: str | None) -> str | None:
    return u if u and u.lower().startswith(("http://", "https://")) else None


def get_conn(request: Request):
    conn = db.connect(request.app.state.root / "tracker.db", check_same_thread=False)
    try:
        yield conn
    finally:
        conn.close()


Conn = Annotated[sqlite3.Connection, Depends(get_conn)]


def create_app(root: Path, *, scheduler: bool = False, run_at: str = "07:00",
               runner: Runner = _run) -> FastAPI:
    root = root.resolve()
    allowed = [p.strip().lower() for p in
               os.environ.get("INTERNBOT_ALLOWED_HOSTS", DEFAULT_ALLOWED_HOSTS).split(",")
               if p.strip()]

    from ..cli import daily_extras
    app_jobs = jobs.RunManager(root, runner=runner, extras=daily_extras)

    mcp = build_server(root)
    mcp_routes = mcp.streamable_http_app(
        streamable_http_path=MCP_PATH, stateless_http=True, json_response=True,
        # Host/Origin are checked by our own guards middleware below.
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    ).routes

    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI):
        task = asyncio.create_task(_scheduler(root, run_at, app_jobs)) if scheduler else None
        async with mcp.session_manager.run():
            yield
        if task:
            task.cancel()

    app = FastAPI(title="Answer Studio", lifespan=lifespan, docs_url=None, redoc_url=None,
                  openapi_url=None)
    app.state.root = root
    app.state.runner = runner
    app.state.jobs = app_jobs
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
    templates = Jinja2Templates(directory=HERE / "templates")
    templates.env.filters["fromjson"] = json.loads
    templates.env.globals["http_url"] = _http_url
    templates.env.globals["APP_STATUSES"] = workflow.APP_STATUSES

    app.router.routes.extend(mcp_routes)

    @app.middleware("http")
    async def guards(request: Request, call_next):
        if not _host_allowed(request.headers.get("host", ""), allowed):
            return PlainTextResponse("host not allowed", status_code=400)
        if request.url.path == MCP_PATH:
            # The MCP endpoint takes JSON POSTs from Claude Code, not htmx. A web page
            # can't send a cross-site application/json POST without a CORS preflight
            # (which gets no CORS headers here), and browsers always send Origin.
            origin = request.headers.get("origin")
            if origin and not _host_allowed(urlsplit(origin).netloc, allowed):
                return PlainTextResponse("origin not allowed", status_code=403)
            ctype = request.headers.get("content-type", "").split(";")[0].strip().lower()
            if request.method == "POST" and ctype != "application/json":
                return PlainTextResponse("MCP requests must be application/json", status_code=415)
            return await call_next(request)
        if request.method not in ("GET", "HEAD", "OPTIONS"):
            if request.headers.get("hx-request") != "true":
                return PlainTextResponse("state changes must come from the app (HX-Request)",
                                         status_code=403)
            origin = request.headers.get("origin")
            if origin and not _host_allowed(urlsplit(origin).netloc, allowed):
                return PlainTextResponse("origin not allowed", status_code=403)
        return await call_next(request)

    lib = Library(root / "answers")

    def nav_counts() -> dict[str, int]:
        """Little badges in the top bar: what's waiting on Colin."""
        try:
            c = db.connect(root / "tracker.db")
        except sqlite3.Error:
            return {}
        try:
            one = lambda q: c.execute(q).fetchone()[0]  # noqa: E731
            return {"questions": one("SELECT COUNT(*) FROM questions WHERE status != 'approved'"),
                    "emails": one("SELECT COUNT(*) FROM email_events WHERE status = 'open'"),
                    "tuning": one("SELECT COUNT(*) FROM tuning_proposals WHERE status = 'open'"),
                    "errors": one("SELECT COUNT(*) FROM fetch_state WHERE last_error IS NOT NULL")}
        finally:
            c.close()

    def render(request: Request, name: str, **ctx) -> HTMLResponse:
        if not name.startswith("_"):
            ctx.setdefault("nav_counts", nav_counts())
        return templates.TemplateResponse(request, name, ctx)

    def interests_or_none():
        try:
            return load_interests(root), None
        except ConfigError as e:
            return None, str(e)

    # --- views shared by several routes ------------------------------------

    def question_ctx(conn: sqlite3.Connection, qid: int, *, error: str | None = None,
                     box_text: str | None = None, based_on: int | None = None) -> dict:
        q = workflow.get_question(conn, qid)
        names = workflow.posting_names(conn, q["application_id"])
        ctx: dict = {"q": q, "error": error, "box_text": box_text or "", "based_on": based_on,
                     "suggestions": [], "proposal": None}
        if q["status"] != "approved":
            answers, _ = lib.load()
            ctx["suggestions"] = suggest(q["prompt"], answers, q["char_limit"])
            use = conn.execute(
                "SELECT * FROM answer_uses WHERE question_id = ? AND origin = 'adapted' "
                "ORDER BY id DESC LIMIT 1", (qid,)).fetchone()
            if use is not None:
                ids = json.loads(use["source_ids"])
                try:
                    srcs = [(i, lib.get(i).body) for i in ids]
                    g = adapt_guard.check([b for _, b in srcs], use["text"], names)
                except LibraryError as e:
                    srcs, g = [], None
                    ctx["error"] = ctx["error"] or f"source missing: {e}"
                ctx["proposal"] = {
                    "use": use, "guard": g,
                    "segs": adapt_guard.proposal_segments(use["text"], g) if g else [],
                    "sources": [(i, adapt_guard.source_segments(b, k, g))
                                for k, (i, b) in enumerate(srcs)] if g else [],
                    "chars": len(use["text"]),
                }
        return ctx

    def render_question(request: Request, conn: sqlite3.Connection, qid: int, **kw):
        return render(request, "_question.html", **question_ctx(conn, qid, **kw))

    def board_ctx(conn: sqlite3.Connection) -> dict:
        rows = conn.execute(
            """SELECT a.*, p.company, p.title, p.url,
                      (SELECT COUNT(*) FROM questions q WHERE q.application_id = a.id) AS nq,
                      (SELECT COUNT(*) FROM questions q WHERE q.application_id = a.id
                         AND q.status = 'approved') AS nq_done
               FROM applications a JOIN postings p ON p.id = a.posting_id
               ORDER BY a.deadline IS NULL, a.deadline, a.updated_at DESC""").fetchall()
        cols = {k: [] for k in workflow.APP_STATUS_KEYS}
        for r in rows:
            cols[r["status"]].append(r)
        return {"columns": cols, "today": date.today().isoformat()}

    # --- routes ----------------------------------------------------------------

    @app.get("/healthz")
    def healthz():
        return {"ok": True}

    @app.get("/")
    def home():
        return RedirectResponse("/inbox")

    @app.get("/inbox")
    def inbox(request: Request, conn: Conn, limit: int = LANE_LIMIT, place: str = ""):
        interests, err = interests_or_none()
        if interests is None:
            return render(request, "error.html", message=err,
                          setup=bool(settings.missing(root)))
        sc = interests.scoring
        loc = interests.locations
        preferred_only = place == "preferred"

        def is_preferred(r) -> bool:
            return locations.matches(json.loads(r["locations"]), loc.preferred, loc.allow_remote)
        rows = conn.execute(
            """SELECT p.*, s.score, s.matched_interests, s.eligibility_flags, s.reason,
                      t.decision
               FROM postings p JOIN scores s ON s.posting_id = p.id
               LEFT JOIN triage t ON t.posting_id = p.id
               WHERE p.active = 1 AND (t.decision IS NULL OR t.decision = 'later')
               ORDER BY s.score DESC, p.posted_at DESC, p.id""").fetchall()
        lanes = {"strong": [], "stretch": [], "later": []}
        near = []
        preferred_ids: set[int] = set()
        hidden = 0
        for r in rows:
            if is_preferred(r):
                preferred_ids.add(r["id"])
            elif preferred_only:
                hidden += 1
                continue
            if r["decision"] == "later":
                lanes["later"].append(r)
                continue
            lane = lane_for(r["score"], sc.min_fit_score, sc.stretch_min)
            if lane == "skip":
                if r["score"] >= sc.stretch_min - 15:
                    near.append(r)
            else:
                lanes[lane].append(r)
        # Weekly near-miss sample: the same few all week, new ones next week.
        y, w, _ = date.today().isocalendar()
        k = min(sc.near_miss_samples_per_week, len(near))
        near_sample = random.Random(f"{y}-W{w}").sample(near, k) if k else []
        h = current_hash()
        return render(request, "inbox.html", lanes=lanes, near=near_sample, limit=limit,
                      counts={k2: len(v) for k2, v in lanes.items()}, scoring=sc,
                      place="preferred" if preferred_only else "", hidden=hidden,
                      preferred_ids=preferred_ids, preferred=loc.preferred,
                      allow_remote=loc.allow_remote
                      and not any(locations.is_remote(x) for x in loc.preferred),
                      stale=pipeline.rescore_candidates(conn, stale_hash=h) if h else 0)

    @app.post("/postings/{pid}/triage")
    def do_triage(request: Request, conn: Conn, pid: int,
                  decision: Annotated[str, Form()], reason: Annotated[str, Form()] = ""):
        try:
            app_id = workflow.triage(conn, pid, decision, reason)
        except workflow.WorkflowError as e:
            return PlainTextResponse(str(e), status_code=400)
        return render(request, "_triaged.html", decision=decision, app_id=app_id)

    @app.get("/tracker")
    def tracker(request: Request, conn: Conn):
        return render(request, "tracker.html", **board_ctx(conn))

    @app.post("/applications/{aid}/status")
    def app_status(request: Request, conn: Conn, aid: int, status: Annotated[str, Form()],
                   view: Annotated[str, Form()] = "board"):
        try:
            workflow.set_status(conn, aid, status)
        except workflow.WorkflowError as e:
            return PlainTextResponse(str(e), status_code=400)
        if view == "board":
            return render(request, "_board.html", **board_ctx(conn))
        return HTMLResponse('<span class="ok">saved</span>')

    @app.post("/applications/{aid}/deadline")
    def app_deadline(conn: Conn, aid: int, deadline: Annotated[str, Form()] = ""):
        try:
            workflow.set_deadline(conn, aid, deadline.strip() or None)
        except workflow.WorkflowError as e:
            return HTMLResponse(f'<span class="err">{_esc(str(e))}</span>')
        return HTMLResponse('<span class="ok">saved</span>')

    @app.get("/applications/{aid}")
    def workspace(request: Request, conn: Conn, aid: int):
        a = conn.execute(
            """SELECT a.*, p.company, p.title, p.url, p.locations, p.description, p.terms,
                      s.score, s.reason, s.eligibility_flags, s.matched_interests
               FROM applications a JOIN postings p ON p.id = a.posting_id
               LEFT JOIN scores s ON s.posting_id = p.id WHERE a.id = ?""", (aid,)).fetchone()
        if a is None:
            return render(request, "error.html", message=f"No application #{aid}")
        qids = [r["id"] for r in conn.execute(
            "SELECT id FROM questions WHERE application_id = ? ORDER BY id", (aid,))]
        run = conn.execute("SELECT * FROM fill_runs WHERE application_id = ? ORDER BY id DESC "
                           "LIMIT 1", (aid,)).fetchone()
        fill = None
        if run is not None:
            fields = json.loads(run["fields"])
            fill = {"run": run, "count": len(fields),
                    "flagged": [f for f in fields if f["action"] == "leave_blank"],
                    "paused": [f for f in fields if f["action"] == "ask_colin"],
                    "mismatched": [f for f in fields if f.get("check") == "mismatch"],
                    "filled": sum(f["action"] in ("fill", "choose", "set_checkbox",
                                                  "upload_resume", "paste_answer")
                                  for f in fields)}
        return render(request, "workspace.html", a=a, fill=fill,
                      questions=[question_ctx(conn, qid) for qid in qids])

    @app.post("/applications/{aid}/questions")
    def add_question(request: Request, conn: Conn, aid: int, prompt: Annotated[str, Form()],
                     char_limit: Annotated[str, Form()] = "",
                     field_hint: Annotated[str, Form()] = ""):
        try:
            limit = int(char_limit) if char_limit.strip() else None
            qid = workflow.add_question(conn, aid, prompt, limit, field_hint)
        except (ValueError, workflow.WorkflowError) as e:
            return HTMLResponse(f'<p class="err">{_esc(str(e))}</p>')
        return render_question(request, conn, qid)

    @app.get("/questions/{qid}")
    def question(request: Request, conn: Conn, qid: int):
        return render_question(request, conn, qid)

    @app.post("/questions/{qid}/adapt")
    def do_adapt(request: Request, conn: Conn, qid: int,
                 source_ids: Annotated[list[str], Form()] = []):  # noqa: B006
        q = workflow.get_question(conn, qid)
        if q["status"] == "approved":
            return render_question(request, conn, qid, error="Already approved. Reopen first.")
        ids = list(dict.fromkeys(source_ids))[:2]
        if not ids:
            return render_question(request, conn, qid, error="Pick one or two answers to adapt.")
        try:
            sources = [(i, lib.get(i).body) for i in ids]
        except LibraryError as e:
            return render_question(request, conn, qid, error=str(e))
        interests, _ = interests_or_none()
        names = workflow.posting_names(conn, q["application_id"])
        out = adapt.adapt(sources, q["prompt"], q["char_limit"], names,
                          model=interests.scoring.model if interests else None,
                          runner=app.state.runner)
        if out.text is None or out.guard is None:
            return render_question(request, conn, qid,
                                   error="Adapt failed: " + "; ".join(out.errors or ["no output"]))
        workflow.record_proposal(conn, qid, ids, out.text, out.guard, out.cost_usd)
        return render_question(request, conn, qid)

    @app.post("/questions/{qid}/approve-proposal/{use_id}")
    def approve_proposal(request: Request, conn: Conn, qid: int, use_id: int):
        try:
            workflow.approve_proposal(conn, lib, qid, use_id)
        except (workflow.WorkflowError, LibraryError) as e:
            return render_question(request, conn, qid, error=str(e))
        return render_question(request, conn, qid)

    @app.post("/questions/{qid}/approve")
    def approve_own(request: Request, conn: Conn, qid: int, text: Annotated[str, Form()] = "",
                    based_on: Annotated[str, Form()] = ""):
        based = int(based_on) if based_on.strip().isdigit() else None
        try:
            workflow.approve_own_text(conn, lib, qid, text, based_on_use_id=based)
        except (workflow.WorkflowError, LibraryError) as e:
            return render_question(request, conn, qid, error=str(e), box_text=text,
                                   based_on=based)
        return render_question(request, conn, qid)

    @app.post("/questions/{qid}/use/{answer_id}")
    def use_unchanged(request: Request, conn: Conn, qid: int, answer_id: str):
        try:
            body = lib.get(answer_id).body
            workflow.approve_own_text(conn, lib, qid, body)
        except (workflow.WorkflowError, LibraryError) as e:
            return render_question(request, conn, qid, error=str(e))
        return render_question(request, conn, qid)

    @app.get("/questions/{qid}/box")
    def load_box(request: Request, conn: Conn, qid: int, from_use: int | None = None,
                 from_answer: str | None = None):
        """Prefill the writing box with Colin's own answer, or a proposal that passes."""
        if from_answer:
            try:
                return render_question(request, conn, qid, box_text=lib.get(from_answer).body)
            except LibraryError as e:
                return render_question(request, conn, qid, error=str(e))
        if from_use is not None:
            try:
                use = workflow.get_use(conn, qid, from_use)
                ok = use["origin"] == "adapted" and \
                    workflow.recheck_use(conn, lib, qid, use).accepted
            except (workflow.WorkflowError, LibraryError) as e:
                return render_question(request, conn, qid, error=str(e))
            if not ok:
                return render_question(request, conn, qid,
                                       error="That proposal failed the check; start from your own text.")
            return render_question(request, conn, qid, box_text=use["text"], based_on=from_use)
        return render_question(request, conn, qid)

    @app.post("/questions/{qid}/reopen")
    def reopen(request: Request, conn: Conn, qid: int):
        workflow.reopen(conn, qid)
        return render_question(request, conn, qid)

    @app.post("/questions/{qid}/limit")
    def set_limit(request: Request, conn: Conn, qid: int, char_limit: Annotated[str, Form()] = ""):
        try:
            workflow.set_char_limit(conn, qid, int(char_limit) if char_limit.strip() else None)
        except (ValueError, workflow.WorkflowError) as e:
            return render_question(request, conn, qid, error=str(e))
        return render_question(request, conn, qid)

    @app.post("/questions/{qid}/delete")
    def delete_question(conn: Conn, qid: int):
        workflow.delete_question(conn, qid)
        return HTMLResponse("")

    # --- autofill (Phase 3) -----------------------------------------------------

    @app.get("/resume/latest.pdf")
    def resume_latest():
        r = latest_resume(root)
        if r is None:
            return PlainTextResponse("no resume PDF in data/resume/", status_code=404)
        return FileResponse(r.path, media_type="application/pdf", filename=r.filename,
                            headers={"X-Resume-SHA256": r.sha256, "Cache-Control": "no-store"})

    @app.get("/apply/{aid}")
    def apply_page(request: Request, conn: Conn, aid: int):
        """Fallback with no MCP: profile facts and approved answers on one plain page,
        for Claude in Chrome's side panel to read while filling the application tab."""
        a = conn.execute(
            """SELECT a.*, p.company, p.title, p.url FROM applications a
               JOIN postings p ON p.id = a.posting_id WHERE a.id = ?""", (aid,)).fetchone()
        if a is None:
            return render(request, "error.html", message=f"No application #{aid}")
        try:
            profile, perr = load_profile(root), None
        except ConfigError as e:
            profile, perr = None, str(e)
        facts = _profile_rows(profile) if profile else []
        questions = conn.execute("SELECT id, prompt, char_limit, status, approved_text "
                                 "FROM questions WHERE application_id = ? ORDER BY id",
                                 (aid,)).fetchall()
        return render(request, "apply.html", a=a, facts=facts, profile_error=perr,
                      missing=profile.missing_fields() if profile else [],
                      questions=questions, resume=latest_resume(root))

    # --- answer library ---------------------------------------------------------

    def uses_by_answer(conn: sqlite3.Connection) -> dict[str, list[dict]]:
        out: dict[str, list[dict]] = {}
        rows = conn.execute(
            """SELECT q.id AS qid, q.answer_id, q.application_id, u.source_ids, p.company, p.title
               FROM questions q JOIN applications a ON a.id = q.application_id
               JOIN postings p ON p.id = a.posting_id
               LEFT JOIN answer_uses u ON u.id = q.approved_use_id
               WHERE q.status = 'approved'""").fetchall()
        for r in rows:
            ids = {r["answer_id"], *json.loads(r["source_ids"] or "[]")}
            for i in ids - {None}:
                out.setdefault(i, []).append(dict(r))
        return out

    @app.get("/answers")
    def answers(request: Request, conn: Conn, q: str = "", tag: str = ""):
        items, errors = lib.load()
        if tag:
            items = [a for a in items if tag in a.meta.tags]
        if q.strip():
            items = [s.answer for s in suggest(q, items, k=len(items))]
        tags = sorted({t for a in lib.load()[0] for t in a.meta.tags})
        return render(request, "answers.html", items=items, errors=errors, q=q, tag=tag,
                      tags=tags, uses=uses_by_answer(conn))

    @app.get("/answers/new")
    def answer_new(request: Request):
        return render(request, "answer_edit.html", a=None, error=None, form={})

    @app.post("/answers/new")
    def answer_create(request: Request, body: Annotated[str, Form()] = "",
                      prompt: Annotated[str, Form()] = "", tags: Annotated[str, Form()] = "",
                      written_for: Annotated[str, Form()] = ""):
        form = {"body": body, "prompt": prompt, "tags": tags, "written_for": written_for}
        try:
            aid = lib.create(base_id=prompt[:40] or "answer", body=body, prompt=prompt,
                             tags=_tags(tags), written_for=written_for.strip() or None)
        except (LibraryError, ValueError) as e:
            return render(request, "answer_edit.html", a=None, error=str(e), form=form)
        return Response(headers={"HX-Redirect": f"/answers/{aid}"})

    @app.get("/answers/{answer_id}")
    def answer_view(request: Request, conn: Conn, answer_id: str):
        try:
            a = lib.get(answer_id)
        except (LibraryError, ValueError) as e:
            return render(request, "error.html", message=str(e))
        return render(request, "answer_edit.html", a=a, error=None, saved=False,
                      form={"body": a.body, "prompt": a.meta.prompt,
                            "tags": ", ".join(a.meta.tags),
                            "written_for": a.meta.written_for or ""},
                      uses=uses_by_answer(conn).get(answer_id, []))

    @app.post("/answers/{answer_id}")
    def answer_save(request: Request, conn: Conn, answer_id: str,
                    body: Annotated[str, Form()] = "", prompt: Annotated[str, Form()] = "",
                    tags: Annotated[str, Form()] = "", written_for: Annotated[str, Form()] = ""):
        form = {"body": body, "prompt": prompt, "tags": tags, "written_for": written_for}
        error = None
        try:
            lib.update(answer_id, body=body, prompt=prompt, tags=_tags(tags),
                       written_for=written_for.strip() or None)
            a = lib.get(answer_id)
        except (LibraryError, ValueError) as e:
            error, a = str(e), None
            with contextlib.suppress(Exception):
                a = lib.get(answer_id)
        return render(request, "answer_edit.html", a=a, error=error, saved=error is None,
                      form=form, uses=uses_by_answer(conn).get(answer_id, []))

    # --- Phase 4: company research + talking points (research.py) ---------------
    # Research runs in a background thread; the panel polls until it's done.
    # Tests swap research_spawn for a synchronous call and research_runner for a fake.
    app.state.research_runner = runner
    app.state.research_spawn = lambda fn: threading.Thread(target=fn, daemon=True).start()

    def app_posting(conn: sqlite3.Connection, aid: int) -> sqlite3.Row | None:
        return conn.execute(
            """SELECT a.id, p.company, p.title, p.description FROM applications a
               JOIN postings p ON p.id = a.posting_id WHERE a.id = ?""", (aid,)).fetchone()

    def research_ctx(conn: sqlite3.Connection, a: sqlite3.Row, *, view: str = "panel",
                     error: str | None = None) -> dict:
        interests, _ = interests_or_none()
        view = "line" if view == "line" else "panel"
        company = a["company"]
        cur = research.latest(conn, company)
        done = research.latest_done(conn, company)
        points = []
        for p in json.loads(done["points"]) if done else []:
            url = _http_url(p.get("source_url"))
            points.append({**p, "url": url, "host": urlsplit(url).hostname if url else None})
        age = research.age_days(done) if done else None
        return {
            "aid": a["id"], "company": company, "view": view, "error": error,
            "running": cur is not None and cur["status"] == "running",
            "run_depth": cur["depth"] if cur is not None else None,
            "failed": cur if cur is not None and cur["status"] == "failed" else None,
            "done": done, "points": points, "age_days": age,
            "stale": age is not None and age >= research.REUSE_DAYS,
            "next_depth": research.next_depth(done["depth"]) if done else None,
            "depth": research.default_depth(interests, company),
        }

    @app.get("/applications/{aid}/research")
    def research_panel(request: Request, conn: Conn, aid: int, view: str = "panel"):
        a = app_posting(conn, aid)
        if a is None:
            return PlainTextResponse(f"no application #{aid}", status_code=404)
        return render(request, "_research.html", **research_ctx(conn, a, view=view))

    @app.post("/applications/{aid}/research")
    def research_start(request: Request, conn: Conn, aid: int,
                       deeper: Annotated[str, Form()] = "", view: Annotated[str, Form()] = "panel"):
        a = app_posting(conn, aid)
        if a is None:
            return PlainTextResponse(f"no application #{aid}", status_code=404)
        interests, _ = interests_or_none()
        try:
            st = research.start(conn, a["company"], deeper=bool(deeper.strip()),
                                interests=interests)
        except research.ResearchError as e:
            return render(request, "_research.html",
                          **research_ctx(conn, a, view=view, error=str(e)))
        if st.started:
            # Only Colin's keywords that the posting mentions go to the run, never its text.
            keywords = research.posting_keywords(a["title"], a["description"], interests)
            model = interests.scoring.model if interests else None
            title, rid, run = a["title"], st.row_id, app.state.research_runner

            def job() -> None:
                c = db.connect(root / "tracker.db", check_same_thread=False)
                try:
                    research.execute(c, rid, title, keywords, model=model, runner=run)
                finally:
                    c.close()
            app.state.research_spawn(job)
        resp = render(request, "_research.html", **research_ctx(conn, a, view=view))
        resp.headers["HX-Trigger"] = "research-started"
        return resp

    @app.get("/questions/{qid}/talking-points")
    def question_talking_points(request: Request, conn: Conn, qid: int):
        try:
            q = workflow.get_question(conn, qid)
        except workflow.WorkflowError as e:
            return PlainTextResponse(str(e), status_code=404)
        a = app_posting(conn, q["application_id"])
        answers, _ = lib.load()
        return render(request, "_talking_points.html", q=q,
                      parts=talking_points.prompt_parts(q["prompt"]),
                      own=talking_points.own_material(root, q["prompt"], answers),
                      **research_ctx(conn, a))

    # --- Phase 4: email -> status suggestions (emails.py) -----------------------
    # The Tracker includes _email_suggestions.html, which loads itself from
    # /emails/panel. Apply/Dismiss re-render the panel and swap #board out of band.

    from .. import emails

    def email_panel(request: Request, conn: sqlite3.Connection, *, error: str | None = None,
                    notice: str | None = None, board: bool = False) -> HTMLResponse:
        apps = conn.execute(
            """SELECT a.id, a.status, p.company, p.title FROM applications a
               JOIN postings p ON p.id = a.posting_id
               ORDER BY p.company COLLATE NOCASE, p.title, a.id""").fetchall()
        resp = render(request, "_email_suggestions.html", email_loaded=True,
                      email_events=emails.open_events(conn), email_apps=apps,
                      email_error=error, email_notice=notice,
                      status_labels=dict(workflow.APP_STATUSES))
        if board:
            html_ = templates.get_template("_board.html").render(request=request,
                                                                **board_ctx(conn))
            html_ = html_.replace('<div id="board"', '<div id="board" hx-swap-oob="true"', 1)
            resp = HTMLResponse(resp.body.decode() + html_)
        return resp

    @app.get("/emails/panel")
    def email_panel_get(request: Request, conn: Conn):
        return email_panel(request, conn)

    @app.post("/emails/paste")
    def email_paste(request: Request, conn: Conn, sender: Annotated[str, Form()] = "",
                    subject: Annotated[str, Form()] = "", body: Annotated[str, Form()] = ""):
        try:
            e, new = emails.report(conn, sender, subject, body,
                                   received_at=None, message_id=None)
        except emails.EmailError as err:
            return email_panel(request, conn, error=str(err))
        return email_panel(request, conn, notice=None if new else "Already added.")

    @app.post("/emails/{eid}/application")
    def email_application(request: Request, conn: Conn, eid: int,
                          application_id: Annotated[str, Form()] = ""):
        aid = int(application_id) if application_id.strip().isdigit() else None
        try:
            emails.set_application(conn, eid, aid)
        except emails.EmailError as err:
            return email_panel(request, conn, error=str(err))
        return email_panel(request, conn)

    @app.post("/emails/{eid}/apply")
    def email_apply(request: Request, conn: Conn, eid: int):
        try:
            emails.apply(conn, eid)
        except emails.EmailError as err:
            return email_panel(request, conn, error=str(err))
        return email_panel(request, conn, board=True)

    @app.post("/emails/{eid}/dismiss")
    def email_dismiss(request: Request, conn: Conn, eid: int):
        try:
            emails.dismiss(conn, eid)
        except emails.EmailError as err:
            return email_panel(request, conn, error=str(err))
        return email_panel(request, conn)

    # --- Phase 4: run history, deadlines, tuning, question families -------------
    def model_or_none() -> str | None:
        interests, _ = interests_or_none()
        return interests.scoring.model if interests else None

    @app.get("/status")
    def status_page(request: Request, conn: Conn):
        return render(request, "status.html", s=status_mod.gather(conn, runs=20),
                      ntfy=bool(os.environ.get("INTERNBOT_NTFY_URL", "").strip()),
                      **run_ctx(conn), **schedule_ctx())

    # --- Run now + schedule ------------------------------------------------------------
    def run_ctx(conn: sqlite3.Connection, **kw) -> dict:
        interests, _ = interests_or_none()
        last_row = conn.execute("SELECT * FROM runs ORDER BY id DESC LIMIT 1").fetchone()
        return {"job": app_jobs.current, "last": app_jobs.last, "last_row": last_row,
                "cap": interests.scoring.max_postings_per_run if interests else None,
                "needs_setup": bool(settings.missing(root)), "now": datetime.now().astimezone(),
                **kw}

    def schedule_ctx(**kw) -> dict:
        sched = jobs.load_schedule(root, run_at)
        return {"sched": sched, "sched_next": sched.next_after(datetime.now().astimezone()),
                "scheduler_on": scheduler, "env_at": run_at,
                "tz": datetime.now().astimezone().tzname(), "per_day_max": jobs.MAX_PER_DAY, **kw}

    @app.get("/runs/panel")
    def run_panel(request: Request, conn: Conn, was_running: int = 0):
        resp = render(request, "_run_panel.html", **run_ctx(conn))
        if was_running and app_jobs.current is None:
            resp.headers["HX-Refresh"] = "true"   # the run finished: reload the run table
        return resp

    @app.post("/runs")
    def run_now(request: Request, conn: Conn, max_: Annotated[str, Form(alias="max")] = "",
                no_score: Annotated[str, Form()] = ""):
        error = None
        try:
            limit = int(max_) if max_.strip() else None
            if limit is not None and not 1 <= limit <= 1000:
                raise ValueError
        except ValueError:
            return render(request, "_run_panel.html",
                          **run_ctx(conn, error="Max postings must be a number from 1 to 1000."))
        try:
            app_jobs.start(max_score=limit, score=not no_score, trigger="manual")
        except jobs.RunBusy as e:
            error = f"{e}; wait for it to finish."
        return render(request, "_run_panel.html", **run_ctx(conn, error=error))

    @app.post("/schedule")
    def schedule_save(request: Request, enabled: Annotated[str, Form()] = "",
                      first: Annotated[str, Form()] = "", per_day: Annotated[str, Form()] = "1"):
        try:
            sched = jobs.make_schedule(bool(enabled), first, int(per_day or 1))
            jobs.save_schedule(root, sched)
        except ValueError as e:
            return render(request, "_schedule.html", **schedule_ctx(error=str(e)))
        except OSError as e:
            return render(request, "_schedule.html", **schedule_ctx(
                error=f"couldn't save to the data folder ({e.strerror})"))
        return render(request, "_schedule.html", **schedule_ctx(note="Saved."))

    # --- Settings: interests.yaml and profile.yaml ---------------------------------------
    def settings_ctx(**override) -> dict:
        ctx: dict = {"missing": settings.missing(root), "sections": settings.SECTIONS, "files": {},
                     "note": None, "init_note": None, "init_error": None}
        for name in settings.MODELS:
            if name in ctx["missing"]:
                continue
            text = settings.read_text(root, name)
            errors = settings.validate_text(name, text)
            ctx["files"][name] = {
                "text": text, "vals": settings.form_values(name, text),
                "file_errors": [f"{p}: {m}" if p else m for p, m in errors],
                "field_errors": {}, "form_general": [], "raw_errors": [], "note": None,
                "missing_fields": settings.missing_profile_fields(text)
                if name == "profile" else [],
            }
        for name, o in override.pop("files", {}).items():
            ctx["files"].setdefault(name, {}).update(o)
        ctx.update(override)
        return ctx

    def after_save(name: str) -> str:
        msg = f"Saved {name}.yaml."
        if settings.missing(root):
            return msg
        try:
            return f"{msg} {app_jobs.request_refilter()}"
        except ConfigError as e:
            return f"{msg} Re-filter skipped until the other file is fixed: {e}"

    @app.get("/settings")
    def settings_page(request: Request, conn: Conn):
        return render(request, "settings.html", **settings_ctx(), **rescore_ctx(conn))

    # --- Re-score all ----------------------------------------------------------------------
    def current_hash() -> str | None:
        try:
            return context_hash(load_interests(root), load_profile(root))
        except ConfigError:
            return None

    def rescore_ctx(conn: sqlite3.Connection, **kw) -> dict:
        interests, _ = interests_or_none()
        h = current_hash()
        return {"rescore_n": pipeline.rescore_candidates(conn),
                "rescore_stale": pipeline.rescore_candidates(conn, stale_hash=h) if h else 0,
                "rescore_ok": h is not None,
                "cap": interests.scoring.max_postings_per_run if interests else None,
                "job": app_jobs.current, **kw}

    @app.post("/rescore")
    def rescore_all(request: Request, conn: Conn,
                    max_: Annotated[str, Form(alias="max")] = ""):
        try:
            limit = int(max_) if max_.strip() else None
            if limit is not None and not 1 <= limit <= 1000:
                raise ValueError
        except ValueError:
            return render(request, "_rescore.html", **rescore_ctx(
                conn, error="Max postings must be a number from 1 to 1000."))
        if current_hash() is None:
            return render(request, "_rescore.html", **rescore_ctx(
                conn, error="Fix the settings files first."))
        n = pipeline.rescore_candidates(conn)
        try:
            app_jobs.start(max_score=limit, rescore=True)
        except jobs.RunBusy as e:
            return render(request, "_rescore.html", **rescore_ctx(
                conn, error=f"{e}; try again when it's done."))
        return render(request, "_rescore.html", **rescore_ctx(conn, note=(
            f"Started: {n} posting{'s' if n != 1 else ''} queued for re-scoring. Old scores stay "
            "up until each new one lands; whatever this run doesn't reach is scored by the "
            "next runs.")))

    @app.post("/settings/init")
    def settings_init(request: Request):
        try:
            made = settings.init_data(root)
        except OSError as e:
            return render(request, "_settings.html", **settings_ctx(
                init_error=f"Couldn't write to the data folder ({e.strerror}). It must be "
                           "owned by UID/GID 1000 on the server."))
        created = [n for n, c in made if c]
        note = (f"Created {' and '.join(created)} from the examples. Fill them in below."
                if created else "Both files already exist; nothing was changed.")
        return render(request, "_settings.html", **settings_ctx(init_note=note))

    @app.post("/settings/{name}/form")
    async def settings_form(request: Request, name: str):
        if name not in settings.MODELS or name in settings.missing(root):
            return PlainTextResponse("unknown settings file", status_code=404)
        form = await request.form()
        posted = settings.posted_values(name, form)
        text = settings.read_text(root, name)
        try:
            new_text = settings.apply_form(name, text, form)
        except settings.FormError as e:
            general = [v for k, v in e.errors.items() if not k]
            fe = {k: v for k, v in e.errors.items() if k}
            return render(request, "_settings.html", **settings_ctx(files={name: {
                "vals": posted, "field_errors": fe, "form_general": general,
                "form_open": True}}))
        try:
            errors = settings.save_text(root, name, new_text) if new_text != text else []
        except OSError as e:
            errors = [("", f"couldn't write the file ({e.strerror}); the data folder must be "
                           "owned by UID/GID 1000 on the server")]
        if errors:
            fe, general = settings.field_errors(name, errors)
            return render(request, "_settings.html", **settings_ctx(files={name: {
                "vals": posted, "field_errors": fe, "form_general": general,
                "form_open": True}}))
        note = after_save(name) if new_text != text else "No changes."
        return render(request, "_settings.html",
                      **settings_ctx(files={name: {"note": note, "form_open": True}}))

    @app.post("/settings/{name}/raw")
    def settings_raw(request: Request, name: str, text: Annotated[str, Form()] = ""):
        if name not in settings.MODELS:
            return PlainTextResponse("unknown settings file", status_code=404)
        text = text.replace("\r\n", "\n")
        old = None if name in settings.missing(root) else settings.read_text(root, name)
        if text == old:
            return render(request, "_settings.html", **settings_ctx(files={name: {
                "raw_note": "No changes.", "raw_open": True}}))
        try:
            errors = settings.save_text(root, name, text)
        except OSError as e:
            errors = [("", f"couldn't write the file ({e.strerror}); the data folder must be "
                           "owned by UID/GID 1000 on the server")]
        if errors:
            return render(request, "_settings.html", **settings_ctx(files={name: {
                "text": text, "raw_errors": [f"{p}: {m}" if p else m for p, m in errors],
                "raw_open": True}}))
        return render(request, "_settings.html", **settings_ctx(files={name: {
            "raw_note": after_save(name), "raw_open": True}}))

    @app.get("/due")
    def due_strip(request: Request, conn: Conn):
        return render(request, "_due.html", due=reminders.due_soon(conn))

    def tuning_ctx(conn: sqlite3.Connection, **kw) -> dict:
        rows = conn.execute("SELECT * FROM tuning_proposals WHERE path != '' "
                            "ORDER BY status = 'open' DESC, id DESC LIMIT 60").fetchall()
        props = []
        for r in rows:
            ev = json.loads(r["evidence"] or "[]")
            postings = conn.execute(
                f"SELECT id, company, title FROM postings WHERE id IN ({','.join('?' * len(ev))})",
                ev).fetchall() if ev else []
            props.append({"r": r, "postings": postings})
        last = conn.execute("SELECT MAX(batch) FROM tuning_proposals").fetchone()[0]
        return {"props": props, "reasons": tuning.reason_counts(conn), "last": last,
                "skips": len(tuning.skipped(conn)), "min_skips": tuning.MIN_SKIPS,
                "paths": tuning.FIXED_PATHS, **kw}

    @app.get("/tuning")
    def tuning_page(request: Request, conn: Conn):
        return render(request, "tuning.html", **tuning_ctx(conn))

    @app.post("/tuning/propose")
    def tuning_propose(request: Request, conn: Conn):
        res = tuning.propose(conn, root, runner=app.state.runner)
        return render(request, "_tuning.html", **tuning_ctx(
            conn, note=None if res.error else res.summary(), error=res.error))

    @app.post("/tuning/{pid}/{decision}")
    def tuning_decide(request: Request, conn: Conn, pid: int, decision: str):
        note = error = None
        try:
            if decision == "accept":
                note = tuning.accept(conn, root, pid)
            elif decision == "reject":
                tuning.reject(conn, pid)
            else:
                error = "unknown decision"
        except tuning.TuningError as e:
            error = str(e)
        return render(request, "_tuning.html", **tuning_ctx(conn, note=note, error=error))

    @app.get("/questions")
    def questions_page(request: Request, conn: Conn):
        return render(request, "questions.html", families=families.group(conn))

    @app.post("/questions/{qid}/helpers")
    def question_helpers(request: Request, conn: Conn, qid: int,
                         refresh: Annotated[str, Form()] = ""):
        q = workflow.get_question(conn, qid)
        qs, err = helpers.get_or_make(conn, qid, q["prompt"], q["char_limit"],
                                      helpers.project_names(root), model=model_or_none(),
                                      runner=app.state.runner, refresh=bool(refresh))
        return render(request, "_helpers.html", q=q, helper_qs=qs, error=err)

    @app.post("/questions/{qid}/typos")
    def question_typos(request: Request, conn: Conn, qid: int, text: Annotated[str, Form()] = ""):
        found, err = helpers.typos(text, model=model_or_none(), runner=app.state.runner)
        return render(request, "_typos.html", typos=found, error=err, checked=bool(text.strip()))

    templates.env.globals["word_count"] = word_count
    return app


def _profile_rows(profile) -> list[tuple[str, str, str]]:
    """(section, field path, value) for every set profile field, in file order."""
    rows: list[tuple[str, str, str]] = []

    def walk(obj, prefix: str, section: str) -> None:
        data = obj.model_dump(mode="json") if hasattr(obj, "model_dump") else obj
        for k, v in data.items():
            path = f"{prefix}{k}"
            if isinstance(v, dict):
                walk(v, path + ".", section or k)
            elif v is not None and k != "version":
                shown = "Yes" if v is True else "No" if v is False else str(v)
                rows.append((section or k, path, shown))

    walk(profile, "", "")
    return rows


def _tags(s: str) -> list[str]:
    return [t.strip().lower().replace(" ", "-") for t in s.split(",") if t.strip()]


def _esc(s: str) -> str:
    return html.escape(s)


SCHEDULER_TICK = 30  # seconds: how soon a schedule edit in data/schedule.json is noticed


async def _scheduler(root: Path, default_at: str, manager: jobs.RunManager) -> None:
    """Discovery runs on data/schedule.json (or INTERNBOT_RUN_AT), inside the web process.
    The schedule is re-read every tick, so edits from the app apply without a restart."""
    sched: jobs.Schedule | None = None
    target: datetime | None = None
    while True:
        now = datetime.now().astimezone()
        current = jobs.load_schedule(root, default_at)
        if current != sched:
            sched, target = current, current.next_after(now)
            log.info("next discovery run: %s",
                     target.isoformat(timespec="minutes") if target else "schedule off")
        if target is not None and now >= target:
            await asyncio.to_thread(manager.run_blocking, trigger="scheduled")
            target = sched.next_after(datetime.now().astimezone())
            log.info("next discovery run: %s",
                     target.isoformat(timespec="minutes") if target else "schedule off")
            continue
        wait = (target - now).total_seconds() if target else SCHEDULER_TICK
        await asyncio.sleep(max(min(0.5, SCHEDULER_TICK), min(wait, SCHEDULER_TICK)))
