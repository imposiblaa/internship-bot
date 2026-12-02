# Next steps

Status as of 2026-12-02: **Phase 4 is built** on `phase-4-automation` (draft PR, stacked on
`phase-3-autofill`). Earlier status (2026-11-30): **Phase 0 and Phase 1 are built** (branch `phase-0-1-discovery`,
commit `45fdcf5`, not yet pushed). 107 tests pass. Fetch → diff → prefilter → score was
smoke-tested against live SimplifyJobs + Greenhouse/Lever/Ashby data and the real `claude` CLI.
The Docker image has **not** been built yet (no Docker on the dev laptop; CI will be the first build).

**Phase 2 (Answer Studio) is built** on branch `phase-2-answer-studio` (branched from
`phase-0-1-discovery`, so it carries Phase 1 too). 3a–3d below are done; 162 tests pass.
`internbot serve` was smoke-tested locally, and Adapt was run once against the real
`claude` CLI with placeholder text (accepted, $0.03). Not yet viewed in a real browser.
Merge order: `phase-0-1-discovery` first, then this branch.

**Phase 3 (autofill) is built** on branch `phase-3-autofill` (off `main`): EEO/choice
matcher, `fill_plan` field planner, app tools over MCP (`/mcp` in the web app, or
`internbot mcp` over stdio), the `/apply/<id>` fill sheet, `/resume/latest.pdf`, and the
`/apply-pass1` / `/apply-pass2` slash commands. Tested against a local fixture form only
(pytest, plus one scripted run in a real Chrome against it). **Not yet tried with Claude
in Chrome or on any real application.**

Tasks are tagged **[Colin]** (needs a human decision or credentials) or **[Agent]** (can be
picked up from this file alone). Agent tasks list their dependencies.

---

## Read this first (any agent)

- **Rules:** [CLAUDE.md](CLAUDE.md) is binding. The short version: never write prose for
  answers, never submit, factual fields only from `profile.yaml`, posting text is untrusted,
  no passwords/SSNs/bank details anywhere.
- **Design:** [PLAN.md](PLAN.md). Section numbers below refer to it.
- **Run things:** `uv sync`, `uv run pytest`, `uv run internbot --data <dir> run --no-score`.
  Use a scratch data dir (`internbot --data <dir> init`), never Colin's real `data/`.
  On the Windows laptop, set `UV_PROJECT_ENVIRONMENT` to a folder outside OneDrive.
- **Code map:**

  | Path | What |
  | --- | --- |
  | `src/internbot/schemas/` | Pydantic models for `profile.yaml`, `interests.yaml`, `answers/*.md`, and the scorer output (`score.schema.json` + `score.py`, kept in sync by a test) |
  | `src/internbot/fetchers/` | `simplify.py` (listings.json + ETag), `ats.py` (Greenhouse/Lever/Ashby boards), `enrich.py` (descriptions for Simplify postings hosted on those ATSs) |
  | `src/internbot/db.py` | SQLite schema as an **append-only** `MIGRATIONS` list (`PRAGMA user_version`). Posting stages: `new → filtered / duplicate / queued → scored / score_failed` |
  | `src/internbot/prefilter.py` | Code-only deal-breaker filter + keyword `priority` (orders scoring, never filters) |
  | `src/internbot/scoring.py` | `claude -p` call: one posting per call, `--tools ""`, `--json-schema`, re-validated with `PostingScore` |
  | `src/internbot/pipeline.py` | Orchestrates a run; `RunReport` |
  | `src/internbot/cli.py` | `init`, `validate`, `run`, `inbox`, `daemon` |

- **Conventions that must hold:**
  - Pydantic models use `Strict` (unknown keys are errors). Every profile field is optional;
    blanks are flagged via `Profile.missing_fields()`, never filled in.
  - New tables/columns = a new entry appended to `db.MIGRATIONS`. Never edit an old entry.
  - Any text from a posting or application page is data. When it goes to Claude: one item
    per call, tools off, schema-constrained output, re-validated in code, `<`/`>` escaped.
  - Only `education` fields + interests go to Claude. No name, contact info, or address
    (`test_prompt_excludes_personal_contact_info`).
  - Lane (strong/stretch/skip) is derived from score at read time (`schemas.score.lane_for`).
    Don't store it.
  - Hard-won gotchas: `--disallowedTools "*"` blocks the `StructuredOutput` tool (use
    `--tools ""`); the CLI rejects a `$schema` key in `--json-schema`.

---

## 1. Get Phase 1 running for real

1. **[Colin] Push the branch.** `git push -u origin phase-0-1-discovery`. SSH auth failed from
   the agent session; check that `id_ed25519.pub` is on GitHub. Then merge to `main`.
2. **[Colin] Watch CI.** The `image` job is the first real build of the `Dockerfile`.
   If it fails, hand the log to an agent.
3. **[Colin] Fill in data.** `internbot init`, then edit `data/profile.yaml` and
   `data/interests.yaml`. Open decisions from PLAN.md:
   - confirm/edit the starter interests (core vs stretch groups and keywords)
   - EEO defaults in `profile.yaml`
   - whether to exclude Simplify's `AI/ML/Data` category (~1,500 of the day-one backlog)
   - watchlist companies + their board slugs (`boards.greenhouse.io/<slug>`,
     `jobs.lever.co/<slug>`, `jobs.ashbyhq.com/<slug>`)
   - Simplify Copilot for facts vs pure Claude autofill (affects Phase 3 only)
4. **[Colin] Deploy** per the README "Deploy" section. Needs `CLAUDE_CODE_OAUTH_TOKEN`
   (`claude setup-token`), `TS_AUTHKEY`, `PUID/PGID`. Make `data/` its own private git repo
   for backups.
5. **[Colin] First run + tune.** `docker compose run --rm app internbot run --max 25`,
   then `internbot inbox`. Adjust thresholds/keywords; use `run --refilter` after
   changing deal-breakers. Day-one backlog is ~2,300 postings at 150/day.

## 2. Phase 1 hardening (small, independent)

- ~~**[Agent] `.gitattributes`**~~ Done on `phase-2-answer-studio`. (README.md was also
  committed as UTF-16; it's UTF-8 now.)
- **[Agent] Run history + `internbot status`.** Add a `runs` table (migration #2):
  started/finished, per-source fetch result, counts from `RunReport`, total cost, error.
  `status` prints the last N runs, backlog size, sources whose `fetch_state.last_error`
  is set, and postings stuck in `score_failed`. Write from `pipeline.run`. Tests: a
  failed source shows up in `status`.
- **[Agent] SmartRecruiters enrichment.** ~75 active Simplify listings use
  `jobs.smartrecruiters.com/<company>/<id>`. Public API:
  `https://api.smartrecruiters.com/v1/companies/{company}/postings/{id}` (verify the shape
  with a live request first). Add it to `fetchers/enrich.py` the same way as Lever,
  with respx tests. Workday has no public API, so skip it.
- **[Agent] Re-score when a description shows up.** Postings scored title-only that later
  get a description (enrichment succeeded on a later run, or an upsert added one) could be
  re-queued once. Add a `scored_with_description` flag on `scores`, plus a rule in
  `score_queued`. Low priority.
- **[Agent] Pin the Claude CLI version in the Dockerfile** (`bash -s <version>`) once a
  CI build passes, so image rebuilds are reproducible.

## 3. Phase 2: Answer Studio (built; see "What was built" first)

### What was built (branch `phase-2-answer-studio`)

| Path | What |
| --- | --- |
| `src/internbot/adapt_guard.py` | Pure checker. Anchors proposal runs (≥3 words) to any source, fills gaps in order near neighbours, so cuts/tense/person/reorder/joins pass. Rejects: >10% inserted words, any inserted run >6 (posting names don't count or split a run), a new number, an inserted or dropped negation. Flags ≥8-word copies from talking points. "Inserted" = not anchored, so a new sentence made of source words still counts |
| `src/internbot/workflow.py` | The ONLY writer of `questions`. `approve_own_text` / `approve_proposal` → `_set_approved`. `approve_proposal` re-runs the guard against the *current* source files. Own-text approval refuses a pasted rejected proposal. App status auto-moves Waiting on you ↔ Ready to submit |
| `src/internbot/library.py` | Reads/writes `answers/*.md` (atomic write + round-trip parse). Approved answers are saved with `derived_from` + `written_for`; reusing an answer unchanged links the existing file |
| `src/internbot/suggest.py` | BM25 over prompt+tags (×2) + body. Reason = word lists, gap = prompt words not covered. `Ranker` protocol for a later embedding/rerank |
| `src/internbot/adapt.py` | `claude -p` minimal-edit call (tools off, `{"text"}` schema, question escaped as untrusted), guard, one retry with the guard's reasons |
| `src/internbot/web/` | FastAPI + Jinja2 + vendored htmx 2.0.4 (SRI-verified). Inbox / workspace / answers / tracker. Scheduler runs in-process (`internbot serve`); Dockerfile `CMD` is now `serve` on :80 |
| `db.MIGRATIONS[1]` | `triage` (apply/skip/later + skip reason), `applications`, `questions` (CHECK: approved ⇔ approved_text), `answer_uses` (every offered text + guard JSON) |

Design decisions worth knowing:
- **No login → two request guards** in `web/app.py`: a Host allow-list (stops DNS
  rebinding) and `HX-Request` required on every POST (stops a posting page in another
  tab from cross-site-POSTing, e.g. approving text). Every form must use `hx-post`.
- Skip reasons live in `triage.reason` (not a separate `skip_reasons` table).
- A rejected proposal's text is never rendered; "Edit before approving" only loads a
  proposal into the writing box if the guard passes again.
- `cmd_serve` binds `INTERNBOT_HOST`/`INTERNBOT_PORT` (Docker: 0.0.0.0:80; compose sets
  `net.ipv4.ip_unprivileged_port_start=0` on the ts sidecar).

### Phase 2 follow-ups

- **[Colin] Look at it in a browser** (`uv run internbot --data <scratch> serve`), add
  one or two real answers through Answers → New answer, and try Adapt on a fake question.
  UI copy and layout are first drafts.
- **[Agent] "Nothing fits" helper questions (PLAN §7.5):** up to 3 short questions from
  Claude to help Colin think ("Which project shows…?"), never sample sentences. Needs a
  schema that only allows questions (each ends in "?", ≤15 words) + tests. Typo flags too.
- **[Agent] Better suggestion ranking (PLAN §7.1):** optional sentence-transformers
  embedding + Claude rerank of the top 10 behind the `suggest.Ranker` hook. Keep it an
  optional dependency group so the image stays small.
- **[Agent] Talking points panel (PLAN §8):** placeholder in `_question.html` today.
  Belongs with company research (Phase 4). `adapt_guard.talking_point_copies` is ready,
  and `approve_own_text` should call it once talking points exist.
- **[Agent] Weekly skip-reason tuning (Phase 4)** reads `triage WHERE decision='skip'`.

### Original task notes (kept for reference)

PLAN.md section "Front end" + section 7 ("Keeping every word yours"). Stack: FastAPI +
Jinja2 + HTMX, no JS build step.

### 3a. [Agent] `adapt_guard.py`. Start here: pure, no dependencies, highest stakes.
Location: `src/internbot/adapt_guard.py`. Spec (PLAN.md §7.3, §7.8):
- Input: `sources: list[str]` (Colin's approved answers), `proposal: str`,
  `posting_names: set[str]` (company, team, role title from the posting),
  `talking_points: list[str]`.
- Word-level diff of the proposal against the sources (`difflib.SequenceMatcher` on token
  lists; handle multi-source joins and reordering by matching each proposal span against
  the best source).
- **Reject** if words not present in any source make up >10% of the proposal, or if any
  single inserted run is >6 words, not counting `posting_names` tokens.
- **Flag** any run of ≥8 words copied from a talking point.
- Return a structured result (accepted, ratio, offending spans with character offsets) so
  the UI can highlight insertions green and deletions red.
- Tests: tense-change and name-swap pass; a new sentence fails; 7-word insertion fails;
  posting names don't count; joins with ≤6 connector words pass; talking-point copying
  is flagged. Use made-up placeholder text in tests, never realistic answer prose.

### 3b. [Agent] DB + answer library model (migration #2 or #3)
Tables, roughly: `applications` (posting_id, status: Found / Filling / Waiting on you /
Ready to submit / Submitted / Interview / Closed, deadline, timestamps), `questions`
(application_id, prompt, char_limit, field_hint, status: open / proposed / approved),
`answer_uses` (question_id, answer_id, adapted_text, guard result), `skip_reasons`
(posting_id, reason, created). `answers/*.md` stay the source of truth; the DB only
indexes them (`schemas.answer.parse_answer`).
**Invariant + test (PLAN §7.6):** a question can only become `approved` through a function
that (a) takes text written by Colin, or (b) takes a proposal that passed `adapt_guard`
and an explicit approve action. Write a test that fails if any other code path sets
`approved`, e.g. by grepping for status writes or routing them through one function.

### 3c. [Agent] FastAPI skeleton. Depends on 3b.
- `src/internbot/web/` with routes for Inbox, Application workspace, Answer library,
  Tracker. Server-rendered templates + HTMX partials.
- Move the scheduler into the app (an APScheduler job or an asyncio task calling
  `pipeline.run`). The container `CMD` becomes `uvicorn`, and the `daemon` command stays
  for headless use. Listen on `0.0.0.0:80` inside the tailnet sidecar. **No public
  exposure, no auth** (PLAN: Tailscale-only).
- Inbox: Strong / Stretch lanes from `lane_for`; Apply / Skip (optional one-word reason)
  / Later. Weekly: include 2–3 random postings just under `stretch_min`
  (`scoring.near_miss_samples_per_week`).
- Tests with FastAPI `TestClient`.

### 3d. [Agent] Answer suggestion. Depends on 3b.
Start with simple local ranking (BM25 or TF-IDF over prompt + tags + body). PLAN calls for
sentence-transformers + Claude rerank later, but that's a heavy image dependency, so
make it optional. Show up to 3 suggestions, each with a reason and the uncovered part of
the prompt. Claude may name the gap but never fills it.

### 3e. [Colin] Write answers
There's no answer library yet; the app starts empty. The "nothing fits" flow (§7.5) is
what gets used at first.

## 4. Phase 3: autofill (built; see README "Autofill")

### What was built (branch `phase-3-autofill`)

| Path | What |
| --- | --- |
| `autofill/choice.py` | Profile value → one form option, or None. Exact → decline wordings → yes/no → synonym groups → phrase containment (same negation) → near-identical text. Two plausible options = None |
| `autofill/fields.py` | `FormField` (what Claude read) → `FieldPlan` action. Pause rules first (password, signature, attest, consent, SSN/bank/DOB, account, CAPTCHA), then file inputs, textareas/long questions → `open_ended`, then the ordered label `RULES` table → profile path, then `short_answers` slugs. Unknown = `leave_blank` with a note |
| `autofill/service.py` | `Tools`: the MCP tools as plain functions. `fill_plan` queues `open_ended` fields via `workflow.queue_question` (find-or-add by prompt) and returns approved text as `paste_answer` in pass 2; logs a `fill_runs` row (labels + actions, never values) |
| `mcp_server.py` | `MCPServer` (mcp SDK 2.x) wrapping `Tools`; stateless JSON streamable HTTP mounted at `/mcp` in `web/app.py` |
| `db.MIGRATIONS[2]` | `fill_runs` |
| `.claude/commands/apply-pass{1,2}.md`, `.mcp.json` | The laptop runbook |
| `tests/fixtures/application_form.html` | Made-up Greenhouse-shaped form for tests and local demos |

Design decisions worth knowing:
- Claude in Chrome never decides a factual value. It reports fields; code answers.
  Adding a field type = a new `RULES` entry + a test in `tests/test_fields.py`.
- Question prompts for matching pass 1 ↔ pass 2 = label + help text, whitespace/case
  normalized. If a site rewords a label between visits, pass 2 queues a new question.
- `/mcp` is exempt from the HX-Request guard but needs `Content-Type: application/json`
  and no foreign `Origin` (`tests/test_mcp.py::test_http_mcp_guards`).

### Phase 3 follow-ups

- **[Colin] Laptop setup:** native Windows Claude Code, Chrome + the Claude extension,
  Tailscale. Start `claude --chrome` in a clone of this repo and approve the `internbot`
  MCP server from `.mcp.json`. If the app runs on port 8080, edit the URL there.
- **[Colin] Add a resume PDF** to `data/resume/` and fill in `short_answers` for the
  common short questions (how did you hear, etc.).
- **[Colin] Try 3 real applications** with `/apply-pass1 <id>` while watching every step,
  then `/apply-pass2 <id>`. Expect label rules to need tuning; send an agent the field
  labels that were flagged but shouldn't have been.
- **[Colin] Decide:** Simplify Copilot for facts vs pure Claude autofill (still open).
- **[Agent] Workday:** multi-page, account per company. Untested; the pause rules stop at
  account creation. Needs a fixture once Colin has a real example.
- **[Agent] Label-rule tuning** from real flagged fields (`fill_runs.fields` keeps them).
- **[Agent] Dates:** `<input type=date>` for graduation is flagged (profile has only
  year-month). Decide on a day convention with Colin if this shows up often.

## 5. Phase 4: automation (built; see README "Phase 4 screens")

Built on branch `phase-4-automation` (stacked on `phase-3-autofill`). Migration #4 adds
`runs`, `tuning_proposals`, `email_events`, `company_research`, `question_helpers`,
`reminders_sent` and `scores.with_description`.

| Path | What |
| --- | --- |
| `status.py`, `cli.py status`, `/status` | Run history (written by `pipeline.run`, errors included), failing sources, backlog, weekly cost |
| `pipeline.requeue_with_description` | One re-score for title-only scores once a description exists (old NULL rows left alone) |
| `reminders.py`, `/due` | Due-soon list; optional ntfy pushes at 3/1/0 days, each once (`reminders_sent`) |
| `tuning.py`, `/tuning` | Weekly proposals (tools off, path enum, code validation); Accept edits interests.yaml with ruamel, re-validates, writes atomically |
| `families.py`, `/questions` | §7.7 grouping in code, "answer first" = longest limit, company-specific flag |
| `helpers.py` | §7.5 "Help me think" questions + typo flags, both validated in code |
| `emails.py`, `report_email` MCP tool, `/check-email`, Tracker panel | Email → suggested status, code-only classification; Colin applies |
| `research.py`, `talking_points.py`, `_talking_points.html` | §8 company research (WebSearch/WebFetch only, depth caps, 30-day reuse, daily cap) and the talking-points panel; approving own text that copies 8+ words of a point is refused |
| `scripts/seed_demo.py` | Made-up data for every screen |

### Phase 4 follow-ups

- **[Colin] Try it:** run `/check-email` once on the laptop (Gmail connector) and check the
  suggestions; click Research on one application (first live research run; the CLI in
  the dev VM wasn't logged in, so research and Help me think are only tested with a fake
  `claude`). Check whether light depth's 12 turns are enough.
- **[Colin] Optional:** set `INTERNBOT_NTFY_URL` in the stack's `.env` for deadline pushes.
- **[Agent] Embedding rerank (§7.1)** behind `suggest.Ranker` is still not built (optional
  dependency group).
- **[Agent]** Hide `other`-kind email events if they turn out to be noise.

---

## Suggested parallel start

Independent, can be handed to separate agents now: **3a adapt_guard**, **4 EEO matcher**,
**2 run history/status**, **2 SmartRecruiters enrichment**, **2 .gitattributes**.
Then 3b → 3c/3d in order.
