#!/bin/sh
# Fail if a built image carries anything personal. Usage: check-image.sh IMAGE
# The image should hold only pyproject.toml, uv.lock, .python-version, src/ (and the venv
# built from them) in /app, and no data, databases, env files, resumes or keys anywhere.
set -eu
docker run --rm --user 0 --entrypoint sh "$1" -c '
  set -eu
  bad=0
  fail() { echo "FAIL: $1"; bad=1; }

  # /app must be exactly the allow-listed files plus the venv.
  extra=$(ls -A /app | grep -vxE "\.python-version|\.venv|pyproject\.toml|src|uv\.lock" || true)
  [ -z "$extra" ] || fail "unexpected entries in /app: $extra"

  # /data is a runtime volume: nothing may be baked into it.
  if [ -d /data ] && [ -n "$(ls -A /data)" ]; then fail "/data is not empty"; fi

  # Personal files anywhere on the image filesystem.
  hits=$(find / -xdev -type f \( -name "*.db" -o -name "*.db-*" -o -name "*.sqlite*" \
      -o -name ".env" -o -name ".env.*" -o -name "*.pdf" -o -name "*.docx" \
      -o -name "*.pem" -o -name "*.key" -o -name "id_rsa*" -o -name "id_ed25519*" \
      -o -name ".mcp.json" \) \
    -not -path "/usr/*" -not -path "/etc/ssl/*" -not -path "/app/.venv/*" 2>/dev/null || true)
  [ -z "$hits" ] || fail "personal-looking files: $hits"

  # YAML only as the packaged examples under /app/src.
  yaml=$(find / -xdev -type f \( -name "*.yaml" -o -name "*.yml" \) \
    -not -path "/app/src/*" -not -path "/app/.venv/*" -not -path "/usr/*" 2>/dev/null || true)
  [ -z "$yaml" ] || fail "YAML outside /app/src: $yaml"

  # Same checks inside the venv, minus what third-party packages legitimately ship.
  venv=$(find /app/.venv -type f \( -name "*.db" -o -name ".env" -o -name "*.pdf" -o -name "*.pem" \
      -o -name "*.key" -o -name "*.yaml" -o -name "*.yml" \) \
    -not -path "*/site-packages/*" 2>/dev/null || true)
  [ -z "$venv" ] || fail "unexpected files in /app/.venv: $venv"

  [ "$bad" = 0 ] && echo "image contents OK"
  exit "$bad"
'
