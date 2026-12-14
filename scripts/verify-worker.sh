#!/usr/bin/env bash
#
# verify-worker.sh — THROWAWAY local verification for the step-7 task worker.
# Not intended for commit; delete after use (or keep under scripts/ as a dev aid).
#
# What it does, end to end, against an ISOLATED PG17 container:
#   1. Forces outbound email to a local SMTP catcher (NEVER sends real mail).
#   2. Stands up a fresh postgres:17 cluster on an empty ./pg_data (existing data
#      is moved aside, never deleted, and restored on teardown).
#   3. Optionally restores a v1.10.0 backup (custom-format dump, full-backup.sh
#      archive, or the repo JSON per-table export). No backup => empty-DB smoke test.
#   4. Bootstraps the schema + the SKE TaskTimeoutTracker row.
#   5. Starts the worker and shows the scheduled next_run.
#   6. Backdates the SKE row, restarts the worker, and shows the SSH-key-expiry
#      job actually fire (mail, if any, lands in the catcher).
#   7. Verifies the fail-fast guard: a missing SKE row aborts worker startup.
#
# SAFETY: real production data contains real keys inside the expiry windows, so a
# real SMTP relay would email real users. This script pins SMTP at 127.0.0.1 and
# runs a sink; it does not touch your committed docker-compose.yml or nginx conf.
#
# Usage (run from the repo root, after `uv sync --group dev`):
#   scripts/verify-worker.sh                      # empty-DB smoke test
#   scripts/verify-worker.sh --dump FILE.dump     # restore a custom-format dump
#   scripts/verify-worker.sh --archive DIR        # restore a full-backup.sh archive
#   scripts/verify-worker.sh --json               # restore the repo JSON export
#   KEEP=1 scripts/verify-worker.sh ...           # leave the stack up for poking
#
set -euo pipefail

# ---------------------------------------------------------------------------
# Arg parsing (must precede preconditions so --help always works)
# ---------------------------------------------------------------------------
RESTORE_MODE="none"   # none | dump | archive | json
RESTORE_SRC=""
while [ $# -gt 0 ]; do
  case "$1" in
    --dump)    RESTORE_MODE="dump";    RESTORE_SRC="${2:?--dump needs a path}"; shift 2 ;;
    --archive) RESTORE_MODE="archive"; RESTORE_SRC="${2:?--archive needs a dir}"; shift 2 ;;
    --json)    RESTORE_MODE="json";    shift ;;
    -h|--help) sed -n '2,30p' "$0"; exit 0 ;;
    *) echo "ERROR: unknown arg '$1' (see --help)"; exit 1 ;;
  esac
done

# ---------------------------------------------------------------------------
# Preconditions
# ---------------------------------------------------------------------------
[ -f .env ] || { echo "ERROR: run from the repo root (no ./.env found)"; exit 1; }
[ -x .venv/bin/python ] || { echo "ERROR: ./.venv missing — run 'uv sync --group dev' first"; exit 1; }
command -v docker >/dev/null || { echo "ERROR: docker not found"; exit 1; }
[ "$RESTORE_MODE" = "dump" ]    && { [ -f "$RESTORE_SRC" ] || { echo "ERROR: dump not found: $RESTORE_SRC"; exit 1; }; }
[ "$RESTORE_MODE" = "archive" ] && { [ -d "$RESTORE_SRC" ] || { echo "ERROR: archive dir not found: $RESTORE_SRC"; exit 1; }; }
true

DC="docker compose"; docker compose version >/dev/null 2>&1 || DC="docker-compose"
REPO="$PWD"
PY=".venv/bin/python"
DB_CONTAINER="api-database"
CATCH_HOST="127.0.0.1"; CATCH_PORT="1025"

banner() { printf '\n\033[1m── %s ──\033[0m\n' "$1"; }
fail()   { printf '\033[31mFAIL: %s\033[0m\n' "$1"; exit 1; }
ok()     { printf '\033[32m  ✓ %s\033[0m\n' "$1"; }

# ---------------------------------------------------------------------------
# Refuse to run if a container named api-database already exists: this script
# moves ./pg_data aside, which would yank the data dir out from under a running
# dev cluster. Make the operator stop it first.
# ---------------------------------------------------------------------------
if docker ps -a --format '{{.Names}}' | grep -qx "$DB_CONTAINER"; then
  echo "ERROR: a container named '$DB_CONTAINER' already exists — refusing to touch ./pg_data."
  echo "       Stop/remove it first:  docker rm -f $DB_CONTAINER"
  exit 1
fi

# ---------------------------------------------------------------------------
# Environment: source .env, then force the host/safety overrides
# ---------------------------------------------------------------------------
set -a; . ./.env; set +a
export POSTGRES_SERVER="127.0.0.1"            # host -> published DB port (not the compose hostname)
export SMTP_SERVER="$CATCH_HOST"              # force outbound mail into the local sink
export SMTP_PORT="$CATCH_PORT"
export PYTHONPATH="$REPO/server"              # host imports of swagger_server.*
mkdir -p logs/metrics                         # metricsLogger file handler target (import-time)

TMP="$(mktemp -d)"
COMPOSE_FILE="$TMP/dc.verify.yml"
WORKER_LOG="$TMP/worker.log"
CATCHER_LOG="$TMP/catcher.log"
MOVED_ASIDE=0; ASIDE=""; CATCHER_PID=""; DB_UP=0; LAST_WORKER_PID=""

# ---------------------------------------------------------------------------
# Teardown (never deletes your real data)
# ---------------------------------------------------------------------------
cleanup() {
  set +e
  banner "teardown"
  [ -n "$LAST_WORKER_PID" ] && kill "$LAST_WORKER_PID" 2>/dev/null
  if [ "${KEEP:-0}" = "1" ]; then
    echo "KEEP=1 — leaving the DB container AND the SMTP catcher up."
    [ -n "$CATCHER_PID" ] && echo "  catcher: pid $CATCHER_PID on ${CATCH_HOST}:${CATCH_PORT} (log $CATCHER_LOG)"
    [ "$MOVED_ASIDE" = "1" ] && echo "  ORIGINAL DATA aside at: $ASIDE  (restore: rm -rf pg_data && mv '$ASIDE' pg_data)"
    echo "  stop DB:      $DC -f '$COMPOSE_FILE' down"
    [ -n "$CATCHER_PID" ] && echo "  stop catcher: kill $CATCHER_PID"
    return
  fi
  [ -n "$CATCHER_PID" ] && kill "$CATCHER_PID" 2>/dev/null
  pkill -f "aiosmtpd -n -l ${CATCH_HOST}:${CATCH_PORT}" 2>/dev/null
  [ "$DB_UP" = "1" ] && $DC -f "$COMPOSE_FILE" down >/dev/null 2>&1
  if [ "$MOVED_ASIDE" = "1" ]; then
    rm -rf pg_data && mv "$ASIDE" pg_data && echo "restored original ./pg_data"
  else
    rm -rf pg_data
  fi
  rm -rf "$TMP"
}
trap cleanup EXIT

# ---------------------------------------------------------------------------
# 1. SMTP catcher (ephemeral aiosmtpd via uv --with; nothing is delivered)
# ---------------------------------------------------------------------------
banner "starting local SMTP catcher on ${CATCH_HOST}:${CATCH_PORT}"
( uv run --with aiosmtpd python -m aiosmtpd -n -l "${CATCH_HOST}:${CATCH_PORT}" ) >"$CATCHER_LOG" 2>&1 &
CATCHER_PID=$!
sleep 3
kill -0 "$CATCHER_PID" 2>/dev/null \
  && ok "catcher up (pid $CATCHER_PID, log $CATCHER_LOG)" \
  || echo "  ! catcher failed to start; mail sends will error out (still safe, just unobserved)"

# ---------------------------------------------------------------------------
# 2. Fresh PG17 cluster on an empty ./pg_data
# ---------------------------------------------------------------------------
banner "starting fresh postgres:17 (container ${DB_CONTAINER})"
if [ -e pg_data ]; then
  ASIDE="pg_data.verify-aside.$(date +%Y%m%d-%H%M%S)"
  mv pg_data "$ASIDE"; MOVED_ASIDE=1
  echo "  moved existing ./pg_data aside -> $ASIDE"
fi
mkdir -p pg_data
cat >"$COMPOSE_FILE" <<YML
services:
  database:
    image: postgres:17
    container_name: ${DB_CONTAINER}
    environment:
      POSTGRES_USER: \${POSTGRES_USER}
      POSTGRES_PASSWORD: \${POSTGRES_PASSWORD}
      POSTGRES_DB: \${POSTGRES_DB}
      PGDATA: \${PGDATA}
    ports:
      - "5432:5432"
    volumes:
      - ${REPO}/pg_data:\${PGDATA}
YML
$DC -f "$COMPOSE_FILE" up -d database; DB_UP=1
printf "  waiting for postgres"
for _ in $(seq 1 60); do
  if docker exec "$DB_CONTAINER" pg_isready -U "$POSTGRES_USER" -d "$POSTGRES_DB" >/dev/null 2>&1; then
    echo; ok "postgres ready"; break
  fi
  printf "."; sleep 1
done
docker exec "$DB_CONTAINER" pg_isready -U "$POSTGRES_USER" -d "$POSTGRES_DB" >/dev/null 2>&1 \
  || fail "postgres did not become ready"

# ---------------------------------------------------------------------------
# 3 + 4. Restore (optional) + bootstrap schema and the SKE tracker row
# ---------------------------------------------------------------------------
do_restore() {
  case "$RESTORE_MODE" in
    dump)
      banner "restoring custom-format dump"
      docker exec -i -e PGPASSWORD="$POSTGRES_PASSWORD" "$DB_CONTAINER" \
        pg_restore -U "$POSTGRES_USER" -d "$POSTGRES_DB" \
        --clean --if-exists --no-owner --no-privileges --exit-on-error < "$RESTORE_SRC"
      ok "dump restored" ;;
    archive)
      banner "restoring full-backup.sh archive"
      ./full-restore.sh "$RESTORE_SRC" --skip-config
      ok "archive restored" ;;
    json)
      banner "restoring JSON per-table export"
      $PY -m swagger_server.backup.utils.db_restore
      ok "JSON export restored" ;;
  esac
}

banner "bootstrapping schema + task tracker"
# NOTE: this repo commits no Alembic migrations (schema is generated locally and
# carried inside dumps), so we never run `flask db upgrade`. A custom-format dump
# already restores the full schema; the empty/json paths create it from the ORM
# models via db.create_all().
if [ "$RESTORE_MODE" = "dump" ] || [ "$RESTORE_MODE" = "archive" ]; then
  do_restore                          # dump carries schema + data + alembic_version
else
  $PY - <<'PYEOF'                     # create schema from the ORM models (no migrations needed)
from swagger_server.__main__ import app, db
with app.app_context():
    db.create_all()
print("schema created via db.create_all()")
PYEOF
  [ "$RESTORE_MODE" = "json" ] && do_restore
fi
$PY -m swagger_server.database.utils.init_task_tracker
docker exec "$DB_CONTAINER" psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -At \
  -c "SELECT name||' '||timeout_in_seconds||'s last_updated='||coalesce(last_updated::text,'NULL') FROM task_timeout_tracker WHERE name='${SKE_NAME}'" \
  | grep -q . && ok "SKE row present" || fail "SKE row missing after bootstrap"

# ---------------------------------------------------------------------------
# helper: run the worker for N seconds, capturing stdout
# ---------------------------------------------------------------------------
run_worker_for() {  # $1 seconds  [extra env assignments...]
  local secs="$1"; shift
  : > "$WORKER_LOG"
  ( env "$@" $PY -m swagger_server.worker ) >"$WORKER_LOG" 2>&1 &
  local pid=$! waited=0
  LAST_WORKER_PID=$pid   # so the EXIT trap can target this exact process
  while kill -0 "$pid" 2>/dev/null && [ "$waited" -lt "$secs" ]; do sleep 1; waited=$((waited+1)); done
  kill "$pid" 2>/dev/null || true; wait "$pid" 2>/dev/null || true
  LAST_WORKER_PID=""
}

# ---------------------------------------------------------------------------
# 5. Worker starts and schedules a sane next_run
# ---------------------------------------------------------------------------
banner "worker startup + scheduling"
run_worker_for 6
grep -E "task worker starting" "$WORKER_LOG" || { cat "$WORKER_LOG"; fail "worker did not log startup"; }
grep -Eo "next_run=[^ ]+" "$WORKER_LOG" | head -1
ok "worker started and scheduled the SKE job"

# ---------------------------------------------------------------------------
# 6. Force a near-term fire (due = now + ~5s) and watch it run
# ---------------------------------------------------------------------------
banner "force-firing the SKE job"
docker exec "$DB_CONTAINER" psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c \
  "UPDATE task_timeout_tracker SET last_updated = now() - (timeout_in_seconds - 5) * interval '1 second' WHERE name = '${SKE_NAME}';" >/dev/null
: > "$CATCHER_LOG"
run_worker_for 20
if grep -qE "Checking SSH key expiry" "$WORKER_LOG"; then
  ok "SKE job fired"
else
  cat "$WORKER_LOG"; fail "SKE job did not fire within the window"
fi
MAILS=$(grep -c "MAIL FROM" "$CATCHER_LOG" 2>/dev/null || true)
echo "  intercepted ${MAILS:-0} email(s) in the catcher (0 is expected for an empty/no-due-key DB)"

# ---------------------------------------------------------------------------
# 7. Fail-fast guard: a missing SKE row must abort startup (P2 fix)
# ---------------------------------------------------------------------------
banner "fail-fast on missing SKE row"
set +e
OUT="$(env SKE_NAME="__verify_missing__" $PY -m swagger_server.worker 2>&1)"; RC=$?
set -e
if [ "$RC" -ne 0 ] && printf '%s' "$OUT" | grep -q "WorkerConfigurationError"; then
  ok "worker aborted on missing SKE row (rc=$RC)"
else
  printf '%s\n' "$OUT"; fail "worker did NOT fail-fast on a missing SKE row"
fi

banner "ALL CHECKS PASSED"
echo "worker log:  $WORKER_LOG"
echo "catcher log: $CATCHER_LOG"
[ "${KEEP:-0}" = "1" ] && echo "(KEEP=1: stack left up — see teardown notes below)"
