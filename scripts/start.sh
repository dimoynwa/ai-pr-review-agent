#!/usr/bin/env bash
# Start what is not running yet: Postgres + Redis (docker compose), the ARQ
# worker (in the background, log in .worker.log) and the API.
# Unlike run-api.sh, a running API or worker is left alone instead of restarted;
# after changing worker code restart it: pkill -f "arq app.worker" && ./scripts/start.sh
#
#   ./scripts/start.sh
#   API_PORT=8080 ./scripts/start.sh
#
# Port: API_PORT from the shell, else API_PORT in .env, else 8000.
# Running containers are not recreated (`up -d` only starts what is missing).
set -euo pipefail
cd "$(dirname "$0")/.."

if [[ -z "${API_PORT:-}" && -f .env ]]; then
  API_PORT="$(sed -n 's/^API_PORT=[[:space:]]*//p' .env | tail -n 1 | tr -d "\"' \r")"
fi
export API_PORT="${API_PORT:-8000}"
[[ -f .env ]] || { echo "missing .env: cp .env.example .env and fill it in" >&2; exit 1; }

if docker compose version >/dev/null 2>&1; then compose=(docker compose); else compose=(docker-compose); fi
"${compose[@]}" up -d --wait db redis

if pgrep -f "arq app.worker.WorkerSettings" >/dev/null; then
  echo "worker already running (pid $(pgrep -f "arq app.worker.WorkerSettings" | tr '\n' ' '))"
else
  nohup uv run arq app.worker.WorkerSettings >>.worker.log 2>&1 &
  echo "worker started (pid $!): tail -f .worker.log; stop with pkill -f \"arq app.worker\""
fi

if curl -fsS --max-time 2 "http://127.0.0.1:${API_PORT}/health" 2>/dev/null | grep -q '"ok"'; then
  echo "API already running on http://127.0.0.1:${API_PORT}; db and redis are up"
  exit 0
fi

# Not running: run-api.sh starts db + redis and the API (fastapi dev, foreground).
exec ./scripts/run-api.sh
