#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
PORT="${PORT:-8010}"
LOG="${LOG:-$ROOT/eval/results/backend.log}"

backend_pids() {
  pgrep -f "uvicorn app.main:app --port $PORT" || true
}

stop() {
  local pids
  pids="$(backend_pids)"
  [ -z "$pids" ] && return 0
  kill $pids 2>/dev/null || true
  for _ in $(seq 60); do
    [ -z "$(backend_pids)" ] && return 0
    sleep 1
  done
  kill -9 $(backend_pids) 2>/dev/null || true
  sleep 1
}

start() {
  stop
  cd "$ROOT/backend"
  ROBOT_BACKEND=mock SEED_SQL_PATH="$ROOT/db/02_seed.sql" setsid nohup env -u PYTHONPATH \
    taskset -c 16-31 .venv/bin/uvicorn app.main:app --port "$PORT" > "$LOG" 2>&1 &
  for _ in $(seq 30); do
    curl -sf "localhost:$PORT/api/health" > /dev/null && return 0
    sleep 1
  done
  echo "backend did not start; see $LOG" >&2
  return 1
}

case "${1:-}" in
  start) start ;;
  stop) stop ;;
  *) echo "usage: $0 start|stop" >&2; exit 2 ;;
esac
