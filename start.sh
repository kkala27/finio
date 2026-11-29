#!/usr/bin/env bash
# Starts the Finio planner: checks Postgres, venv, .env and fund data, then runs the app and opens the browser.
# Usage: ./start.sh            start the app
#        ./start.sh --refresh  re-pull fund data from the source DB first
#        PORT=5600 ./start.sh  use another port
set -euo pipefail
cd "$(dirname "$0")"

say() { printf "\033[1m==> %s\033[0m\n" "$1"; }
die() { printf "\033[31mERROR: %s\033[0m\n" "$1" >&2; exit 1; }

[ -f .env ] || die ".env is missing. Create it (see README.md) with SOURCE_DATABASE_URL, ENGINE_DATABASE_URL, API_KEYS, APP_ENV."
PORT="${PORT:-$(grep -E '^PORT=' .env | cut -d= -f2 | tr -d '[:space:]')}"
PORT="${PORT:-5500}"

say "Checking virtual environment"
if ! .venv/bin/python -c 'import uvicorn' >/dev/null 2>&1; then
  rm -rf .venv
  PY="$(command -v python3.13 || command -v /opt/homebrew/bin/python3.13 || command -v python3 || true)"
  [ -n "$PY" ] || die "Python 3 not found. Install it with: brew install python@3.13"
  "$PY" -m venv .venv
  .venv/bin/pip install -q -r requirements.txt
fi

say "Checking Postgres"
if ! pg_isready -q 2>/dev/null; then
  command -v brew >/dev/null && brew services start postgresql@14 >/dev/null 2>&1 || true
  for _ in 1 2 3 4 5 6 7 8 9 10; do pg_isready -q 2>/dev/null && break; sleep 1; done
  pg_isready -q 2>/dev/null || die "Postgres is not running. Start it with: brew services start postgresql@14"
fi
for DB in finio finio_test; do
  psql -lqt postgres 2>/dev/null | cut -d'|' -f1 | grep -qw "$DB" || createdb "$DB"
done

say "Checking stored fund-data copy (fallback only; the app reads the source DB live)"
HAVE=$(.venv/bin/python - <<'EOF'
from finio import store
print("yes" if store.latest_snapshot(store.make_engine()) else "no")
EOF
)
if [ "${1:-}" = "--refresh" ] || [ "$HAVE" = "no" ]; then
  say "Pulling fund data from the source database (read-only), as a fallback copy"
  .venv/bin/python scripts/build_snapshot.py
fi

say "Checking optional local AI (Ollama)"
if curl -s --max-time 2 localhost:11434/api/tags >/dev/null 2>&1; then
  echo "Ollama is running: AI summaries and suggestions are on."
else
  echo "Ollama is not running: the app will use standard summaries and engine-solver suggestions."
  echo "(To enable AI: brew install ollama && brew services start ollama && ollama pull qwen2.5:7b-instruct)"
fi

if lsof -nP -iTCP:"$PORT" -sTCP:LISTEN >/dev/null 2>&1; then
  die "Port $PORT is already in use. Stop that process (kill \$(lsof -ti :$PORT)) or run: PORT=5501 ./start.sh"
fi

say "Starting on http://localhost:$PORT  (press Ctrl+C to stop)"
( for _ in $(seq 1 30); do
    curl -s -o /dev/null "localhost:$PORT/health" && { command -v open >/dev/null && open "http://localhost:$PORT/"; break; }
    sleep 1
  done ) &
exec .venv/bin/uvicorn finio.api:app --port "$PORT"
