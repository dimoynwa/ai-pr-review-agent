#!/usr/bin/env bash
# Build the images and start the whole stack in Docker: Postgres, Redis, the API,
# the worker and the dashboard (docker-compose.yml, FR-25, FR-30). Idempotent: unchanged services keep
# running, changed code is rebuilt and its containers recreated.
#
#   ./scripts/start.sh
#   API_PORT=8080 ./scripts/start.sh
#
# Port: API_PORT from the shell, else API_PORT in .env, else 8000.
# Dashboard port: DASHBOARD_PORT from the shell or .env, else 3000.
# Logs: docker compose logs -f api worker dashboard. Stop: docker compose stop.
# For local development with auto-reload use ./scripts/run-api.sh instead (it
# runs the API outside Docker and needs the port, so stop one to use the other).
set -euo pipefail
cd "$(dirname "$0")/.."

[[ -f .env ]] || { echo "missing .env: cp .env.example .env and fill it in" >&2; exit 1; }
if [[ -z "${API_PORT:-}" ]]; then
  API_PORT="$(sed -n 's/^API_PORT=[[:space:]]*//p' .env | tail -n 1 | tr -d "\"' \r")"
fi
export API_PORT="${API_PORT:-8000}"

if docker compose version >/dev/null 2>&1; then compose=(docker compose); else compose=(docker-compose); fi

# A dashboard `next dev` from an earlier start.sh would hold the dashboard's port.
dev="$(lsof -tiTCP:"${DASHBOARD_PORT:-3000}" -sTCP:LISTEN 2>/dev/null || true)"
if [[ -n "$dev" ]] && ps -o command= -p "$dev" | grep -q next-server; then
  kill "$dev"; pkill -f "dashboard/node_modules/.bin/next dev" 2>/dev/null || true
  echo "stopped the dashboard running outside Docker"
fi

# A worker started outside Docker (earlier start.sh) would compete for the same queue.
pkill -f "uv run arq app.worker" 2>/dev/null && echo "stopped the worker running outside Docker" || true

# Another program on the port (e.g. ./scripts/run-api.sh on 127.0.0.1) can share it
# with Docker's 0.0.0.0 binding on macOS, and then it is unclear which API answers.
ours="$("${compose[@]}" port api 8000 2>/dev/null | sed 's/.*://' || true)"
if [[ "$ours" != "$API_PORT" ]] && lsof -nP -iTCP:"${API_PORT}" -sTCP:LISTEN >/dev/null 2>&1; then
  echo "port ${API_PORT} is in use by $(lsof -nP -iTCP:"${API_PORT}" -sTCP:LISTEN | awk 'NR==2 {print $1 " (pid " $2 ")"}')" >&2
  echo "stop it (./scripts/run-api.sh: Ctrl+C) or set another API_PORT" >&2
  exit 1
fi

if ! "${compose[@]}" up -d --build --wait db redis api worker dashboard; then
  echo "start failed" >&2
  echo "logs: ${compose[*]} logs api worker dashboard" >&2
  exit 1
fi
"${compose[@]}" ps --format 'table {{.Service}}\t{{.Status}}'
echo "API on http://127.0.0.1:${API_PORT} (docs: /docs); logs: ${compose[*]} logs -f api worker dashboard"
echo "Dashboard on http://localhost:$("${compose[@]}" port dashboard 3000 | sed 's/.*://')"

