#!/usr/bin/env bash
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DASHBOARD_ROOT="$REPO_ROOT/dashboard"
OUTPUT_DIR="${MAIBOT_UI_SNAPSHOT_DIR:-$REPO_ROOT/tmp/ui-snapshots/a_memorix-electron}"
if [[ -z "${MAIBOT_ELECTRON_BIN:-}" ]]; then
  if [[ -x "$DASHBOARD_ROOT/node_modules/electron/dist/Electron.app/Contents/MacOS/Electron" ]]; then
    ELECTRON_BIN="$DASHBOARD_ROOT/node_modules/electron/dist/Electron.app/Contents/MacOS/Electron"
  else
    ELECTRON_BIN="$DASHBOARD_ROOT/node_modules/electron/dist/electron"
  fi
else
  ELECTRON_BIN="$MAIBOT_ELECTRON_BIN"
fi
DRIVER_SCRIPT="$DASHBOARD_ROOT/scripts/a_memorix_electron_validate.cjs"
BACKEND_ENTRY="$REPO_ROOT/bot.py"
BACKEND_HOST="${MAIBOT_WEBUI_HOST:-127.0.0.1}"
BACKEND_PORT="${MAIBOT_WEBUI_PORT:-8001}"
DASHBOARD_HOST="${MAIBOT_DASHBOARD_HOST:-127.0.0.1}"
DASHBOARD_PORT="${MAIBOT_DASHBOARD_PORT:-7999}"
BACKEND_URL="http://${BACKEND_HOST}:${BACKEND_PORT}"
BACKEND_CHECK_URL="${BACKEND_URL}/api/webui/auth/check"
DASHBOARD_URL="http://${DASHBOARD_HOST}:${DASHBOARD_PORT}"
REUSE_SERVICES="${MAIBOT_UI_REUSE_SERVICES:-0}"

BACKEND_PID=""
DASHBOARD_PID=""

mkdir -p "$OUTPUT_DIR"

is_pid_alive() {
  local pid="$1"
  kill -0 "$pid" >/dev/null 2>&1 || return 1
  local proc_stat
  if proc_stat="$(ps -o stat= -p "$pid" 2>/dev/null)"; then
    proc_stat="${proc_stat//[[:space:]]/}"
    [[ -n "$proc_stat" && "$proc_stat" != Z* ]]
    return $?
  fi
  return 0
}

cleanup() {
  local exit_code=$?
  if [[ -n "$DASHBOARD_PID" ]] && is_pid_alive "$DASHBOARD_PID"; then
    kill "$DASHBOARD_PID" >/dev/null 2>&1 || true
    wait "$DASHBOARD_PID" >/dev/null 2>&1 || true
  fi
  if [[ -n "$BACKEND_PID" ]] && is_pid_alive "$BACKEND_PID"; then
    kill "$BACKEND_PID" >/dev/null 2>&1 || true
    wait "$BACKEND_PID" >/dev/null 2>&1 || true
  fi
  exit "$exit_code"
}

trap cleanup EXIT

wait_for_url() {
  local url="$1"
  local label="$2"
  local timeout="${3:-60}"
  local pid="${4:-}"
  local log_file="${5:-}"
  local started_at
  started_at="$(date +%s)"
  while true; do
    if env -u HTTP_PROXY -u HTTPS_PROXY -u ALL_PROXY NO_PROXY=127.0.0.1,localhost \
      curl -fsS "$url" >/dev/null 2>&1; then
      return 0
    fi
    if [[ -n "$pid" ]] && ! is_pid_alive "$pid"; then
      echo "${label} exited unexpectedly before becoming ready (pid=${pid})." >&2
      if [[ -n "$log_file" && -f "$log_file" ]]; then
        echo "--- ${log_file} (tail) ---" >&2
        tail -n 40 "$log_file" >&2 || true
      fi
      return 1
    fi
    if (( "$(date +%s)" - started_at >= timeout )); then
      echo "Timed out waiting for ${label}: ${url}" >&2
      if [[ -n "$log_file" && -f "$log_file" ]]; then
        echo "--- ${log_file} (tail) ---" >&2
        tail -n 40 "$log_file" >&2 || true
      fi
      return 1
    fi
    sleep 1
  done
}

start_backend() {
  cd "$REPO_ROOT"
  export HTTP_HOST="$BACKEND_HOST"
  export WEBUI_HOST="$BACKEND_HOST"
  export WEBUI_PORT="$BACKEND_PORT"
  if [[ -n "${MAIBOT_PYTHON_BIN:-}" ]]; then
    exec "$MAIBOT_PYTHON_BIN" "$BACKEND_ENTRY"
  elif command -v uv >/dev/null 2>&1; then
    exec uv run python "$BACKEND_ENTRY"
  elif [[ -x "$REPO_ROOT/.venv/bin/python" ]]; then
    exec "$REPO_ROOT/.venv/bin/python" "$BACKEND_ENTRY"
  else
    echo "Cannot find uv or Python runtime (.venv/bin/python). Set MAIBOT_PYTHON_BIN to override." >&2
    exit 1
  fi
}

start_dashboard() {
  cd "$DASHBOARD_ROOT"
  if command -v bun >/dev/null 2>&1; then
    exec bun run dev --host "$DASHBOARD_HOST" --port "$DASHBOARD_PORT"
  else
    exec npm run dev -- --host "$DASHBOARD_HOST" --port "$DASHBOARD_PORT"
  fi
}

if [[ ! -x "$ELECTRON_BIN" ]]; then
  echo "Electron binary not found or not executable: ${ELECTRON_BIN}" >&2
  echo "Install dashboard dependencies or set MAIBOT_ELECTRON_BIN." >&2
  exit 1
fi

if [[ "$REUSE_SERVICES" != "1" ]]; then
  if ! env -u HTTP_PROXY -u HTTPS_PROXY -u ALL_PROXY NO_PROXY=127.0.0.1,localhost \
    curl -fsS "$BACKEND_CHECK_URL" >/dev/null 2>&1; then
    start_backend >"$OUTPUT_DIR/backend.log" 2>&1 &
    BACKEND_PID="$!"
    wait_for_url "$BACKEND_CHECK_URL" "MaiBot WebUI backend" 120 "$BACKEND_PID" "$OUTPUT_DIR/backend.log"
  fi

  if ! env -u HTTP_PROXY -u HTTPS_PROXY -u ALL_PROXY NO_PROXY=127.0.0.1,localhost \
    curl -fsS "${DASHBOARD_URL}/auth" >/dev/null 2>&1; then
    start_dashboard >"$OUTPUT_DIR/dashboard.log" 2>&1 &
    DASHBOARD_PID="$!"
    wait_for_url "${DASHBOARD_URL}/auth" "dashboard dev server" 120 "$DASHBOARD_PID" "$OUTPUT_DIR/dashboard.log"
  fi
fi

TOKEN_PATH="${MAIBOT_WEBUI_TOKEN_PATH:-}"
if [[ -z "$TOKEN_PATH" ]]; then
  if [[ -f "$REPO_ROOT/host/webui.json" ]]; then
    TOKEN_PATH="$REPO_ROOT/host/webui.json"
  else
    TOKEN_PATH="$REPO_ROOT/data/webui.json"
  fi
fi

env -u ELECTRON_RUN_AS_NODE \
  MAIBOT_DASHBOARD_URL="$DASHBOARD_URL" \
  MAIBOT_UI_SNAPSHOT_DIR="$OUTPUT_DIR" \
  MAIBOT_WEBUI_TOKEN_PATH="$TOKEN_PATH" \
  "$ELECTRON_BIN" "$DRIVER_SCRIPT"
