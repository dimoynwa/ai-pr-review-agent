#!/usr/bin/env bash
# Start what is not running yet: Postgres + Redis (docker compose) and the API.
# Unlike run-api.sh, a running API is left alone instead of restarted.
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

if curl -fsS --max-time 2 "http://127.0.0.1:${API_PORT}/health" 2>/dev/null | grep -q '"ok"'; then
  if docker compose version >/dev/null 2>&1; then compose=(docker compose); else compose=(docker-compose); fi
  "${compose[@]}" up -d --wait db redis
  echo "API already running on http://127.0.0.1:${API_PORT}; db and redis are up"
  exit 0
fi

# Not running: run-api.sh starts db + redis and the API (fastapi dev, foreground).
exec ./scripts/run-api.sh
