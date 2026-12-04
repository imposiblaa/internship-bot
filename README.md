# internship-bot

Local-first internship search assistant. See [PLAN.md](PLAN.md) for the design and
[CLAUDE.md](CLAUDE.md) for the rules every Claude session follows.

**Built so far: Phase 0 (data files + schemas), Phase 1 (discovery), Phase 2 (Answer Studio),
Phase 3 (autofill tools; not yet tried on a real application), Phase 4 (automation: run
history, deadline reminders, weekly tuning, email → status, question families, company
research and talking points).**

## How discovery works

Once a day the app runs discovery:

1. **Fetch.** SimplifyJobs `listings.json` (skipped via ETag when unchanged) plus every
   Greenhouse / Lever / Ashby board in your `interests.yaml` watchlist (internships only).
2. **Diff.** New postings are added to `tracker.db`. Postings taken down are marked inactive.
3. **Prefilter (code, free).** Drops deal-breakers: title terms, excluded categories and
   companies, wrong season, degree levels you don't have, excluded locations, duplicates.
   Unknown facts are kept, not dropped.
4. **Score (`claude -p`).** One call per posting, tools disabled, strict JSON schema,
   re-validated in code. Highest keyword-match postings first, capped per run
   (`scoring.max_postings_per_run`); the rest wait for the next run.

Lanes (strong / stretch / skip) are computed from the score whenever you read them,
so changing `min_fit_score` / `stretch_min` takes effect immediately with no rescoring.

## Answer Studio (the web app)

`internbot serve` runs the web app and the daily discovery run in one process.
On the server it's `http://internships` over Tailscale. It has **no login**, so keep it
off any public proxy.

| Screen | What you do there |
| --- | --- |
| **Inbox** | Strong and Stretch lanes, plus a weekly "just missed" sample. Apply (adds to the tracker), Later, or Skip with an optional one-word reason |
| **Application workspace** | The posting, its status and deadline, and its open questions. For each question: up to 3 of your past answers (with the reason and what they *don't* mention), **Adapt**, a highlighted diff, and a writing box with a live counter |
| **Answers** | Browse, search, tag and edit `answers/*.md`; see where each answer was used |
| **Tracker** | Found → Filling → Waiting on you → Ready to submit → Submitted → Interview → Closed |

**Your words only, enforced in code:**

- **Adapt** asks Claude (tools off, schema-constrained) for a *minimal edit* of one or two
  of your answers. `adapt_guard.py` measures it against your text and rejects it if new
  words exceed 10%, any inserted run is over 6 words (posting names don't count), a number
  changes, or a negation is added or dropped. Claude gets one retry, then you see
  "needs your edit". Rejected text is never shown.
- **Approve** is the only way a question gets an answer. An adaptation is re-checked by
  `adapt_guard` at approval time. Your own typed text is approved as-is. Tests fail if any
  other code path sets `approved`.
- Approved answers are saved to `answers/` (with `derived_from`), so they're suggested for
  the rest of the batch right away.
- The app never submits anything. You click Submit on the real site.

Questions can be added by hand in the workspace, or queued by Claude in Chrome during
autofill pass 1 (below).

## Settings, Run now and the schedule (no command line needed)

- **Settings** edits `interests.yaml` (interests, deal-breakers, locations, seasons,
  scoring cap, watchlist boards, sources) and `profile.yaml` (identity, address,
  education, work authorization, logistics, links) with a form, plus a raw YAML editor
  for everything else (EEO answers, short answers). Every save is validated exactly like
  `internbot validate` (schema + the sensitive-data guard); an invalid file is never
  written. Form saves keep the file's comments and layout, and the previous version is
  kept as `<file>.yaml.bak`. On an empty data folder, **Create starter files** does what
  `internbot init` does.
- Saving preferences (or the profile) **re-applies the prefilter** to every unscored
  posting right away (same as `run --refilter`, no Claude calls) and says how many were
  queued or dropped. If a run is in progress, it happens as soon as that run ends.
- **Status > Run now** starts a discovery run in the background (optional max postings
  to score, or no scoring), shows its phase while it runs, and the last run's result
  afterwards. Only one run at a time: the app, the schedule and `internbot run` share a
  lock (`data/.run.lock`).
- **Settings > Re-score all** queues every active scored posting again (not ones you
  applied to or skipped) and starts a scoring run, after a confirm that says how many
  Claude calls it means. Each run scores up to the cap (or the max you set); later runs
  finish the rest, highest old scores first, and old scores stay up until replaced.
  CLI: `internbot run --rescore`. Each score remembers the profile/preferences it was made
  with, so the Inbox and Settings say when scores predate a change (scores made before
  this feature have no record, so they don't trigger that hint).
- **Inbox > In my preferred locations** shows only postings with a location matching
  `locations.preferred` (remote counts when `allow_remote` is on). Matching is in code and
  forgiving: case, punctuation, state codes vs names (`Seattle, WA` = `Seattle,
  Washington`), zip codes. It's a view filter only; the default view shows everything,
  with a "preferred location" tag on the ones that match.
- **Status > Schedule**: on/off, first run time and 1–4 runs a day (evenly spaced). Saved
  in `data/schedule.json`, so it survives container updates and overrides
  `INTERNBOT_RUN_AT`; the scheduler re-reads it every 30 seconds, no restart needed.

## Autofill (Claude Code + Chrome on the laptop)

Answer Studio also serves the app's tools over MCP at `http://internships/mcp`. Claude
Code on the laptop (`claude --chrome`, started in this repo) picks them up from
[.mcp.json](.mcp.json) and drives your own Chrome. Two slash commands run the passes:

| Command | What happens |
| --- | --- |
| `/apply-pass1 42 43` | Opens each application, reads every field, asks `fill_plan` what goes where, fills facts, uploads the resume, queues open-ended questions, stops before Submit, reports what was flagged |
| `/apply-pass2 42` | Reopens the form, pastes your **approved** answers word for word, re-checks every field against the profile, stops before Submit |

**What decides each field is code, not Claude** (`autofill/fields.py`): Claude sends the
field labels/options it reads, and `fill_plan` answers per field:

| Action | Meaning |
| --- | --- |
| `fill` / `choose` / `set_checkbox` | A value from `profile.yaml` (choices go through the EEO/choice matcher: exactly one confident option, or nothing) |
| `upload_resume` | The newest PDF in `data/resume/` (`/resume/latest.pdf`) |
| `queued` | Open-ended question, now in the workspace for you. Field stays empty |
| `paste_answer` | Pass 2: your approved answer, pasted verbatim |
| `leave_blank` | Missing from the profile, no matching option, or no rule. Flagged with a reason |
| `ask_colin` | Passwords, signatures, attestations, CAPTCHAs, SSN/bank/DOB, uploads other than the resume |

The workspace shows the last run's flags, and `/apply/<id>` is a plain "fill sheet"
(profile + approved answers) for when MCP isn't set up. Short factual questions with no
rule ("How did you hear about us?") are flagged; add an answer under `short_answers` in
`profile.yaml` (the slug's words must all appear in the label, e.g. `how_did_you_hear`).

Tools: `get_profile`, `get_resume`, `list_inbox`, `add_postings`, `list_applications`,
`get_application`, `fill_plan`, `queue_question`, `get_answer` (approved text or "not
ready"), `log_status`. None of them can approve an answer.

`/mcp` skips the HX-Request guard (Claude Code isn't htmx), so instead it requires a JSON
body (a web page can't send one cross-site without a CORS preflight) and rejects any
foreign `Origin`. The Host allow-list still applies.

## Phase 4 screens

| Screen | What you do there |
| --- | --- |
| **Questions** | Every open question across applications, grouped into families (project, why this company, teamwork, challenge...). The longest-limit question in each family is marked **answer first**; company-specific prompts are flagged |
| **Tuning** | Skip reasons as a chart, and Claude's proposed `interests.yaml` edits. **Accept** writes the one edit (comments kept, file re-validated); deal-breaker edits re-filter unscored postings |
| **Status** | Run history, failing sources, scoring backlog, Claude cost for the week, deadlines, and what's waiting on you. Same as `internbot status` |
| **Due soon** | A strip on the Inbox and Tracker for unsubmitted applications due within 7 days |

**Weekly tuning** runs after the daily run once a week when there are 3+ new skips (or
**Propose now**). Claude (tools off, schema-constrained, posting titles escaped) may only
propose `add`/`remove` on known list paths; code drops anything else (value already there,
not there to remove, evidence that isn't one of your skipped postings).

**Help me think** (when nothing in your library fits): up to 3 short questions from Claude,
checked in code (each ends in "?", at most 15 words, no first person). **Check typos** lists
misspelled words that are really in your text with a one-word fix; you make the fix.

**Deadline pushes (optional):** set `INTERNBOT_NTFY_URL` to an [ntfy](https://ntfy.sh)
topic URL (self-hosted, or `https://ntfy.sh/<long-random-topic>`). The daily run sends one
push per application at 3 days, 1 day and on the day: company, role, deadline and answer
count only.

**Re-scoring:** a posting scored from its title alone is re-scored once when a description
shows up later.

**Demo data:** `uv run python scripts/seed_demo.py /tmp/internbot-demo` fills a scratch dir
with made-up postings, applications, questions, emails and runs, so every screen has
something on it. Then `uv run internbot --data /tmp/internbot-demo serve --no-scheduler`.

## Email status updates (Phase 4)

Confirmation, rejection, interview, assessment and offer emails become **suggested** status
changes on the Tracker page. Nothing moves until you click **Apply** (or **Dismiss**).
The server never touches Gmail and holds no passwords; emails come in two ways:

- `/check-email [days]` in Claude Code on the laptop (default 14 days): Claude searches your
  Gmail with its Gmail connector and calls the `report_email` MCP tool once per application
  email. It only reads: never replies, deletes, labels, or clicks links, and never calls
  `log_status` itself.
- **Paste an email** on the Tracker page (sender, subject, body).

Everything is code (`emails.py`, no LLM). Fixed phrases pick the kind (a rejection that
also thanks you for applying is a rejection). The company name (ignoring Inc/LLC/Corp,
whole words only; short or common names only from the sender) picks the application; when
two match, you pick it in the Tracker. Suggestions never move an application backwards (a
late confirmation for an app in Interview suggests nothing). Only the sender, subject and
a 300-character snippet are stored, deduped by Gmail message id. Email text is untrusted:
shown escaped, links never rendered.

| Kind | Suggests |
| --- | --- |
| confirmation | Submitted |
| interview, assessment, offer | Interview |
| rejection | Closed |
| other | nothing |

## Company research and talking points

Each question in the workspace has a talking-points panel (PLAN §8) with three parts,
all fragments to think about, never text to paste (there's no copy or insert button):

- **Company research:** "Research <company>" starts one `claude -p` run with only
  `WebSearch,WebFetch` (no MCP servers, empty temp dir, `--max-turns` and
  `--max-budget-usd` per depth). Claude gets the company name, the role title and
  which of *your* interests.yaml keywords the posting mentions, matched in code; the
  posting text itself never goes in. It returns points (`team`/`news`/`tech`/`values`,
  each with a source link) that are re-checked in code: at most 10 words, no first
  person, not a sentence, http(s) source, max 12. Bad points are dropped.
  Depths: light (3-4 searches, 2-3 pages), standard (~8/5), deep (~15/10). The default
  is `scoring.research_depth_default`, or a watchlist entry's `research_depth`.
  Results are saved per company and reused for 30 days; "Dig deeper" reruns one depth up.
  `scoring.research_runs_per_day` (default 5) caps runs per rolling 24 hours.
- **Your own material:** which `## ` sections of `data/resume/projects.md` share words
  with the prompt (headings only), and matching tags in your answer library.
- **The prompt itself:** the prompt split into the parts it asks for.

Approving your own text is refused if it copies 8+ words in a row from the company's
latest research points.

## Data

Everything personal lives in `./data` (git-ignored here; make it its own private repo):

```
data/profile.yaml       facts for forms; blanks are flagged, never guessed
data/interests.yaml     what to look for, deal-breakers, watchlist, scoring settings
data/answers/*.md       your own long answers (source of truth for the library)
data/resume/
data/tracker.db         postings, scores, triage, applications, questions (SQLite)
```

## Commands

```
internbot init                    # create data/ with example files (never overwrites)
internbot validate                # check YAML + answers, list missing profile fields
internbot serve [--port 8000] [--no-scheduler]   # Answer Studio + scheduled runs
internbot run [--no-score] [--max N] [--refilter] [--rescore] [--no-fetch]
internbot inbox [--lane strong|stretch|skip] [-n 25]
internbot status [-n 10]                         # runs, failing sources, backlog, deadlines
internbot daemon [--at 07:00] [--run-now]        # scheduled runs only, no web app
internbot mcp                                    # app tools over stdio (local dev)
```

`--refilter` re-applies the prefilter to unscored postings after you edit `interests.yaml`
by hand (saving from Settings does it for you). `serve` and `daemon` run on the schedule
in `data/schedule.json` when it exists, else daily at `--at` / `INTERNBOT_RUN_AT`.

## Develop (laptop)

```
uv sync
uv run pytest
uv run internbot --data <scratch-dir> init
uv run internbot --data <scratch-dir> serve      # http://127.0.0.1:8000
```

On the Windows laptop, set `UV_PROJECT_ENVIRONMENT` to a folder outside OneDrive
(OneDrive locks files in `.venv`).

Try autofill locally without touching a real site: `tests/fixtures/application_form.html`
is a made-up application form (with a prompt-injection line and an SSN field). Serve it
with `python -m http.server` from `tests/fixtures/`, point a scratch posting's URL at it,
and run `/apply-pass1` against `http://127.0.0.1:8000/mcp` (`claude mcp add --transport
http internbot-dev http://127.0.0.1:8000/mcp`).

## Deploy (Ubuntu + Dockge)

CI publishes the image to `ghcr.io/imposiblaa/internship-bot` on every push to `main`
(after tests, smoke tests and an image audit pass), tagged `latest` and the full commit
SHA. The server pulls it; it never builds. The image holds only `pyproject.toml`,
`uv.lock`, `.python-version` and `src/`: `.dockerignore` is an allow-list and CI fails
if the image contains `/data` contents, databases, env files, PDFs, keys or stray YAML.
Your data stays in `./data` on the server, mounted at runtime.

One-time, in GitHub: after the first publish, open the package (your profile >
Packages > internship-bot > Package settings) and set its visibility to **Public**, so
the server can pull without credentials. To keep it private instead, create a classic
personal access token with only `read:packages` and on the server run
`echo <token> | docker login ghcr.io -u imposiblaa --password-stdin` (Watchtower then
needs that login too: mount its `~/.docker/config.json`, see below).

One-time, on the server:

```
cd /opt/stacks                                   # Dockge's stacks dir
git clone https://github.com/imposiblaa/internship-bot.git internbot   # for compose.yaml + .env.example
cd internbot
cp .env.example .env                             # fill in CLAUDE_CODE_OAUTH_TOKEN, TS_AUTHKEY
mkdir data && sudo chown -R 1000:1000 data       # the image runs as UID/GID 1000
docker compose pull
docker compose up -d                             # or press Start in Dockge
```

Then open `http://internships` > Settings > **Create starter files**, fill in your
preferences and profile there, and press **Run now** on the Status page. (The command-line
way still works: `docker compose run --rm app internbot init`, edit `data/*.yaml`,
`internbot validate`.)

Already running the stack from a local build? Pull the new `compose.yaml` (or paste it
into the stack in Dockge: the `app` service now has `image:
ghcr.io/imposiblaa/internship-bot:latest` instead of `build:`), make sure `./data` is
owned by 1000:1000, then `docker compose pull && docker compose up -d` (Dockge: Update).
`PUID`/`PGID` in `.env` now only matter for local builds: to run as another user, swap
the `image:` line for the commented `build:` block in `compose.yaml` and
`docker compose up -d --build`. (Don't use compose's `user:` to change the UID: the
app's home directory and the Claude CLI in it belong to UID 1000.)

The token comes from `claude setup-token` on your laptop. Open `http://internships` from
any device on your tailnet. First results: Status > Run now with max 25 (or
`docker compose run --rm app internbot run --max 25`).

The app listens on port 80 inside the Tailscale sidecar's network namespace
(`compose.yaml` sets `net.ipv4.ip_unprivileged_port_start=0` on the sidecar so the
non-root app user can bind it). If that sysctl is refused on your host, set
`INTERNBOT_PORT=8080` in `.env` and use `http://internships:8080`. Allowed `Host` headers
default to `internships`, `*.ts.net`, `100.*` and localhost; override with
`INTERNBOT_ALLOWED_HOSTS` (comma-separated globs).

Updating after a push: `docker compose pull && docker compose up -d` (Dockge: Update),
or let Watchtower do it. To roll back, pin `image:` to an older commit's SHA tag.

### Automatic updates with Watchtower

The `app` service carries the label `com.centurylinklabs.watchtower.enable=true`; the
Tailscale sidecar doesn't. Run Watchtower as its own Dockge stack with `--label-enable`
so it only touches labelled containers. Use the maintained fork `nickfedor/watchtower`:
the original `containrrr/watchtower` is archived and fails on Docker 29+ ("client version
1.25 is too old").

```yaml
# /opt/stacks/watchtower/compose.yaml
services:
  watchtower:
    image: nickfedor/watchtower:latest
    command: --label-enable --cleanup --interval 900   # check every 15 minutes
    environment:
      TZ: America/Los_Angeles
    volumes:
      - /var/run/docker.sock:/var/run/docker.sock
      # Only if the package is private: the config.json of the host user who ran
      # `docker login ghcr.io`, e.g.
      # - /home/<you>/.docker/config.json:/config.json:ro
    restart: unless-stopped
```

Watchtower then pulls each new `latest` within the interval and recreates only the app
container (`./data` and the sidecar are untouched).
