#!/data/data/com.termux/files/usr/bin/bash
# Restart NOVA uvicorn on the phone (fresh .env, health-gated). Does NOT touch cloudflared.
# Safe over SSH: the pkill pattern lives in this file, so it can never match
# the invoking shell's own command line.
set -u
APP_DIR="${APP_DIR:-$HOME/NOVA_Project}"
LOG="$APP_DIR/nova-app.log"
cd "$APP_DIR" || { echo "FAIL: app dir missing"; exit 1; }

pkill -f '[u]vicorn backend:app' 2>/dev/null || true
for _ in $(seq 1 20); do
  curl -sf --max-time 1 http://127.0.0.1:8000/api/health >/dev/null 2>&1 || break
  sleep 0.5
done

# shellcheck disable=SC1091
. "$APP_DIR/deploy/load-env.sh"
nova_load_env "$APP_DIR/.env"
export APP_HOST="${APP_HOST:-0.0.0.0}" APP_PORT="${APP_PORT:-8000}"
export NOVA_HISTORY_DB="${NOVA_HISTORY_DB:-$APP_DIR/nova_history.db}"
nohup "$APP_DIR/.venv/bin/python" -m uvicorn backend:app \
  --host "$APP_HOST" --port "$APP_PORT" >> "$LOG" 2>&1 &

ok=0
for _ in $(seq 1 30); do
  if curl -sf --max-time 2 http://127.0.0.1:8000/api/health >/dev/null 2>&1; then ok=1; break; fi
  sleep 1
done
if [ "$ok" = 1 ]; then echo "OK: uvicorn healthy"; else echo "FAIL: not healthy; tail nova-app.log"; exit 1; fi
