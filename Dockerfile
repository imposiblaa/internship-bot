# internbot: Answer Studio web app + daily discovery job.
FROM python:3.12-slim
LABEL org.opencontainers.image.source="https://github.com/imposiblaa/internship-bot" \
      org.opencontainers.image.description="internbot: Answer Studio web app + daily discovery job"

COPY --from=ghcr.io/astral-sh/uv:0.13.10 /uv /bin/uv

# CI passes the date here so apt packages and Claude Code (below) are refreshed daily
# instead of being frozen in the build cache. Any value works for local builds.
ARG REFRESH=local
# tzdata: so TZ=America/Los_Angeles actually applies to the daily run time.
RUN apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates curl tzdata \
 && rm -rf /var/lib/apt/lists/*

# Run as the host user that owns ./data. The published image (ghcr.io) uses 1000:1000;
# for another UID/GID, build locally with PUID/PGID in .env (see compose.yaml).
ARG UID=1000
ARG GID=1000
RUN groupadd -g "${GID}" app && useradd -m -u "${UID}" -g "${GID}" app \
 && mkdir /app && chown app:app /app
USER app
ENV HOME=/home/app \
    PATH=/app/.venv/bin:/home/app/.local/bin:$PATH

# Claude Code CLI for `claude -p` scoring. Auth: CLAUDE_CODE_OAUTH_TOKEN at runtime.
RUN curl -fsSL https://claude.ai/install.sh | bash && claude --version
ENV DISABLE_AUTOUPDATER=1

WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
COPY --chown=app:app pyproject.toml uv.lock .python-version ./
RUN uv sync --locked --no-dev --no-cache --no-install-project
COPY --chown=app:app src ./src
RUN uv sync --locked --no-dev --no-cache

ENV INTERNBOT_DATA=/data PYTHONUNBUFFERED=1 \
    INTERNBOT_HOST=0.0.0.0 INTERNBOT_PORT=80
EXPOSE 80
HEALTHCHECK --interval=60s --timeout=5s CMD curl -fsS -H "Host: localhost" "http://127.0.0.1:${INTERNBOT_PORT}/healthz" || exit 1
# Web app + in-process daily run. `internbot daemon` still works for headless use.
CMD ["internbot", "serve"]
