#!/usr/bin/env bash
# Start the local API for manual testing: Postgres + Redis in Docker, then
# `fastapi dev` with auto-reload on http://127.0.0.1:<port>.
#
#   ./scripts/run-api.sh
#   API_PORT=8080 ./scripts/run-api.sh
#
# Port: API_PORT from the shell, else API_PORT in .env, else 8000.
# If this API is already running on that port, it is stopped and restarted.
# Settings come from .env (copy .env.example). Stop with Ctrl+C; the
# containers keep running (docker compose stop to stop them).
set -euo pipefail
cd "$(dirname "$0")/.."

if [[ ! -f .env ]]; then
  echo "missing .env: cp .env.example .env and fill it in" >&2
  exit 1
fi

# Read only API_PORT; sourcing all of .env would break on JSON values.
if [[ -z "${API_PORT:-}" ]]; then
  API_PORT="$(sed -n 's/^API_PORT=[[:space:]]*//p' .env | tail -n 1 | tr -d "\"' \r")"
fi
API_PORT="${API_PORT:-8000}"

# Docker Compose v2 as a plugin ("docker compose") or standalone ("docker-compose",
# e.g. Homebrew without cliPluginsExtraDirs in ~/.docker/config.json).
if docker compose version >/dev/null 2>&1; then
  compose=(docker compose)
elif command -v docker-compose >/dev/null 2>&1; then
  compose=(docker-compose)
else
  echo "Docker Compose not found: install it or add the plugin directory to ~/.docker/config.json" >&2
  exit 1
fi

# An earlier run of this API on the port is stopped so the new code starts.
# Anything else on the port is left alone.
# Ours = a python/fastapi/uvicorn executable (not a shell or editor that merely
# mentions the path) running app/api.py or app.api:app.
is_our_api() {
  local pid="$1" exe args
  exe="$(ps -o comm= -p "$pid" 2>/dev/null || true)"
  args="$(ps -o command= -p "$pid" 2>/dev/null || true)"
  [[ "${exe##*/}" =~ ^([Pp]ython[0-9.]*|fastapi|uvicorn)$ ]] || return 1
  [[ "$args" == *"app/api.py"* || "$args" == *"app.api:app"* ]]
}
to_stop=()
for pid in $(lsof -nP -t -iTCP:"${API_PORT}" -sTCP:LISTEN 2>/dev/null || true); do
  parent="$(ps -o ppid= -p "$pid" 2>/dev/null | tr -d ' ' || true)"
  if is_our_api "$pid"; then
    to_stop+=("$pid")
  elif [[ -n "$parent" ]] && is_our_api "$parent"; then
    to_stop+=("$parent" "$pid")  # fastapi dev: the reloader and its worker
  else
    echo "port ${API_PORT} is used by another program (pid ${pid}): $(ps -o command= -p "$pid" 2>/dev/null)" >&2
    echo "stop it or set another API_PORT" >&2
    exit 1
  fi
done
if (( ${#to_stop[@]} )); then
  to_stop=($(printf '%s\n' "${to_stop[@]}" | sort -u))
  echo "stopping the running API on port ${API_PORT} (pid ${to_stop[*]})"
  kill "${to_stop[@]}" 2>/dev/null || true
  for _ in $(seq 1 20); do
    lsof -nP -t -iTCP:"${API_PORT}" -sTCP:LISTEN >/dev/null 2>&1 || break
    sleep 0.5
  done
  if lsof -nP -t -iTCP:"${API_PORT}" -sTCP:LISTEN >/dev/null 2>&1; then
    kill -9 "${to_stop[@]}" 2>/dev/null || true
    sleep 0.5
  fi
fi

"${compose[@]}" up -d --wait db redis
echo "API on http://127.0.0.1:${API_PORT}"
exec uv run fastapi dev app/api.py --host 127.0.0.1 --port "${API_PORT}"
