# internship-bot

Local-first internship search assistant. See [PLAN.md](PLAN.md) for the design and
[CLAUDE.md](CLAUDE.md) for the rules every Claude session follows.

**Built so far: Phase 0 (data files + schemas), Phase 1 (discovery), Phase 2 (Answer Studio).**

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

Questions are added by hand in the workspace for now. Phase 3 adds tools so Claude in
Chrome can queue them during pass 1.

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
internbot serve [--port 8000] [--no-scheduler]   # Answer Studio + daily run
internbot run [--no-score] [--max N] [--refilter] [--no-fetch]
internbot inbox [--lane strong|stretch|skip] [-n 25]
internbot daemon [--at 07:00] [--run-now]        # daily run only, no web app
```

`--refilter` re-applies the prefilter to unscored postings after you edit `interests.yaml`.

## Develop (laptop)

```
uv sync
uv run pytest
uv run internbot --data <scratch-dir> init
uv run internbot --data <scratch-dir> serve      # http://127.0.0.1:8000
```

On the Windows laptop, set `UV_PROJECT_ENVIRONMENT` to a folder outside OneDrive
(OneDrive locks files in `.venv`).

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
docker compose run --rm app internbot init       # then edit data/*.yaml
docker compose run --rm app internbot validate
docker compose up -d                             # or press Start in Dockge
```

Already running the stack from a local build? Pull the new `compose.yaml` (or paste it
into the stack in Dockge: the `app` service now has `image:
ghcr.io/imposiblaa/internship-bot:latest` instead of `build:`), make sure `./data` is
owned by 1000:1000, then `docker compose pull && docker compose up -d` (Dockge: Update).
`PUID`/`PGID` in `.env` now only matter for local builds: to run as another user, swap
the `image:` line for the commented `build:` block in `compose.yaml` and
`docker compose up -d --build`. (Don't use compose's `user:` to change the UID: the
app's home directory and the Claude CLI in it belong to UID 1000.)

The token comes from `claude setup-token` on your laptop. Open `http://internships` from
any device on your tailnet. First results: `docker compose run --rm app internbot run --max 25`.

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
