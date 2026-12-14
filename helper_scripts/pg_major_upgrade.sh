#!/usr/bin/env bash
#
# pg_major_upgrade.sh — PostgreSQL 14 → 17 dump-and-reload upgrade for fabric-core-api.
#
# A PostgreSQL major-version upgrade cannot be done by swapping the image alone:
# the on-disk catalog format (./pg_data) is version-specific, so postgres:17 will
# refuse to start against a postgres:14 data directory. This script performs the
# canonical *logical* upgrade — dump the running 14 cluster, stand up a fresh 17
# cluster on an empty data dir, reload, and verify per-table row-count parity —
# while keeping the old data directory intact for instant rollback.
#
# It deliberately reuses the repo's existing tooling:
#   - full-backup.sh   captures the pg_dump (custom format) + JSON + config archive
#   - the same pg_restore path full-restore.sh uses, run non-interactively here
#
# This is Phase-0 / deployment step 5 of core-api-plan.md. See the full runbook:
#   docs/pg14-to-pg17-upgrade.md
#
# USAGE
#   ./helper_scripts/pg_major_upgrade.sh [options]
#
#   --yes                Proceed without the interactive confirmation prompt.
#   --dry-run            Print every action without changing anything.
#   --skip-backup        Reuse an existing backup dir (requires --backup-dir).
#   --backup-dir DIR     Use/!write the full-backup archive at DIR.
#   --target-image TAG   Override target image (default: postgres:17).
#   --pg-data-host PATH  Override host data dir (default: ./pg_data).
#   -h | --help          Show this help.
#
# SAFETY
#   - The script stops web/auth services before row-count baseline + backup so
#     no application writes can land between the dump and the data-dir swap.
#   - The existing ./pg_data is never deleted — it is *renamed* aside to
#     ./pg_data.pg<major>-<timestamp> and only that copy is your rollback.
#   - On any failure after the swap, the script auto-rolls-back: stops the new
#     container, removes the freshly-initialized data dir, restores the old one,
#     and reverts the rendered docker-compose.yml image tag.
#   - REHEARSE ON STAGING FIRST against a production-mirroring restore. Only run
#     against production inside an announced maintenance window.
#
# PREREQUISITES
#   - Run from the repository root with .env sourced (POSTGRES_* exported).
#   - Docker running; the postgres:14 stack currently up (api-database healthy).
#   - Disk headroom ≥ size of ./pg_data (the renamed copy is kept).

set -euo pipefail

# ---------------------------------------------------------------------------
# Paths / defaults
# ---------------------------------------------------------------------------
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
cd "${REPO_ROOT}"

TIMESTAMP="$(date +%Y%m%d-%H%M%S)"
DB_CONTAINER="${DB_CONTAINER:-api-database}"
TARGET_IMAGE="postgres:17"
EXPECTED_SOURCE_MAJOR="14"
PG_DATA_HOST="${PG_DATA_HOST:-./pg_data}"
COMPOSE_TEMPLATE="docker-compose.yml.template"
COMPOSE_FILE="docker-compose.yml"

YES=false
DRY_RUN=false
SKIP_BACKUP=false
BACKUP_DIR=""

# ---------------------------------------------------------------------------
# Logging helpers
# ---------------------------------------------------------------------------
log()  { echo "[pg-upgrade] $(date '+%H:%M:%S') $*"; }
warn() { echo "[pg-upgrade] WARNING: $*" >&2; }
die()  { echo "[pg-upgrade] ERROR: $*" >&2; exit 1; }

run() {
    if [[ "${DRY_RUN}" == "true" ]]; then
        echo "[dry-run] $*"
    else
        "$@"
    fi
}

confirm() {
    [[ "${YES}" == "true" || "${DRY_RUN}" == "true" ]] && return 0
    echo ""
    read -r -p "[pg-upgrade] $1 [y/N] " reply
    case "$reply" in [yY]|[yY][eE][sS]) return 0 ;; *) return 1 ;; esac
}

usage() {
    awk 'NR == 1 { next } /^#/ { sub(/^# ?/, ""); print; next } { exit }' "$0"
}

# ---------------------------------------------------------------------------
# Argument parsing
# ---------------------------------------------------------------------------
while [[ $# -gt 0 ]]; do
    case "$1" in
        --yes)          YES=true ;;
        --dry-run)      DRY_RUN=true ;;
        --skip-backup)  SKIP_BACKUP=true ;;
        --backup-dir)   [[ $# -ge 2 ]] || die "--backup-dir requires DIR"; BACKUP_DIR="$2"; shift ;;
        --target-image) [[ $# -ge 2 ]] || die "--target-image requires TAG"; TARGET_IMAGE="$2"; shift ;;
        --pg-data-host) [[ $# -ge 2 ]] || die "--pg-data-host requires PATH"; PG_DATA_HOST="$2"; shift ;;
        -h|--help)      usage; exit 0 ;;
        *)              die "unknown option: $1" ;;
    esac
    shift
done

TARGET_MAJOR="${TARGET_IMAGE##*:}"; TARGET_MAJOR="${TARGET_MAJOR%%.*}"

# ---------------------------------------------------------------------------
# Compose command detection (docker compose v2 preferred, v1 fallback)
# ---------------------------------------------------------------------------
if docker compose version &>/dev/null; then
    COMPOSE=(docker compose)
elif command -v docker-compose &>/dev/null; then
    COMPOSE=(docker-compose)
else
    die "neither 'docker compose' nor 'docker-compose' is available"
fi

# psql/pg_restore executed inside the DB container so client versions match server.
dbpsql()    { docker exec -e PGPASSWORD="${POSTGRES_PASSWORD:-}" "${DB_CONTAINER}" psql -U "${POSTGRES_USER}" -d "${POSTGRES_DB}" "$@"; }
db_ready()  { docker exec "${DB_CONTAINER}" pg_isready -U "${POSTGRES_USER}" -d "${POSTGRES_DB}" &>/dev/null; }

server_major() { dbpsql -At -c "SHOW server_version;" 2>/dev/null | cut -d. -f1; }

# List public base tables, one per line.
list_tables() {
    dbpsql -At -c "SELECT tablename FROM pg_tables WHERE schemaname='public' ORDER BY tablename;"
}

# Emit "tablename <tab> exact_count" for every public table.
rowcounts() {
    local t n
    while IFS= read -r t; do
        [[ -z "$t" ]] && continue
        n="$(dbpsql -At -c "SELECT count(*) FROM \"$t\";")"
        printf '%s\t%s\n' "$t" "$n"
    done < <(list_tables)
}

alembic_head() { dbpsql -At -c "SELECT version_num FROM alembic_version;" 2>/dev/null || true; }

wait_for_db() {
    local tries=60
    while (( tries-- > 0 )); do
        db_ready && return 0
        sleep 2
    done
    return 1
}

# ---------------------------------------------------------------------------
# Preflight
# ---------------------------------------------------------------------------
for v in POSTGRES_USER POSTGRES_DB; do
    [[ -n "${!v:-}" ]] || die "${v} not set — 'source .env' first."
done
[[ -f "${COMPOSE_TEMPLATE}" ]] || die "missing ${COMPOSE_TEMPLATE} (run from repo root)."
[[ -x "./full-backup.sh" || -f "./full-backup.sh" ]] || die "full-backup.sh not found at repo root."
docker inspect "${DB_CONTAINER}" &>/dev/null || die "container '${DB_CONTAINER}' not found — start the 14 stack first."
db_ready || die "database '${DB_CONTAINER}' is not accepting connections."

SRC_MAJOR="$(server_major)"
[[ "${SRC_MAJOR}" == "${EXPECTED_SOURCE_MAJOR}" ]] || \
    die "running server is major ${SRC_MAJOR}, expected ${EXPECTED_SOURCE_MAJOR}. Aborting to avoid a wrong-direction upgrade."
[[ -d "${PG_DATA_HOST}" ]] || die "host data dir '${PG_DATA_HOST}' not found."

PG_DATA_OLD="${PG_DATA_HOST%/}.pg${SRC_MAJOR}-${TIMESTAMP}"

log "Source server major : ${SRC_MAJOR}"
log "Target image        : ${TARGET_IMAGE} (major ${TARGET_MAJOR})"
log "DB container        : ${DB_CONTAINER}"
log "Host data dir       : ${PG_DATA_HOST}  (rollback copy → ${PG_DATA_OLD})"
log "Compose command     : ${COMPOSE[*]}"
log "Dry run             : ${DRY_RUN}"

echo ""
log "Plan: stop write services → full-backup → stop DB → rename ${PG_DATA_HOST} aside → render :${TARGET_MAJOR} →"
log "      start fresh ${TARGET_MAJOR} → pg_restore → verify row-count + alembic parity."
confirm "Proceed with the PostgreSQL ${SRC_MAJOR} → ${TARGET_MAJOR} upgrade?" || die "aborted by user."

# ---------------------------------------------------------------------------
# Rollback machinery
# ---------------------------------------------------------------------------
STATE_MOVED=false            # old data dir renamed aside
STATE_RENDERED=false         # compose file re-rendered to target image
STATE_FRESH=false            # a fresh (target) data dir was created
STATE_SERVICES_STOPPED=false # web/auth services stopped for the quiesce

rollback() {
    # Nothing was changed yet (e.g. a preflight failure) — nothing to undo.
    if [[ "${STATE_MOVED}" == "false" && "${STATE_RENDERED}" == "false" \
          && "${STATE_FRESH}" == "false" && "${STATE_SERVICES_STOPPED}" == "false" ]]; then
        return 0
    fi
    if [[ "${DRY_RUN}" == "true" ]]; then
        warn "(dry-run) would roll back; no real changes were made."
        return 0
    fi
    warn "Rolling back…"
    # Only tear the DB container down if we were mid data-dir swap. On an early
    # abort (services stopped, data untouched) the original cluster is healthy —
    # leave it running and just restart the web/auth tier below.
    if [[ "${STATE_FRESH}" == "true" || "${STATE_MOVED}" == "true" ]]; then
        "${COMPOSE[@]}" stop database || true
        "${COMPOSE[@]}" rm -f database || true
    fi
    if [[ "${STATE_FRESH}" == "true" && -d "${PG_DATA_HOST}" ]]; then
        warn "Removing freshly-initialized ${PG_DATA_HOST} (target cluster, no real data)."
        rm -rf "${PG_DATA_HOST}"
    fi
    if [[ "${STATE_MOVED}" == "true" && -d "${PG_DATA_OLD}" ]]; then
        warn "Restoring original data dir: ${PG_DATA_OLD} → ${PG_DATA_HOST}"
        mv "${PG_DATA_OLD}" "${PG_DATA_HOST}"
    fi
    if [[ "${STATE_RENDERED}" == "true" ]]; then
        warn "Re-rendering ${COMPOSE_FILE} back to postgres:${SRC_MAJOR} (the committed template is left untouched)."
        sed "s#postgres:[0-9][0-9]*#postgres:${SRC_MAJOR}#" "${COMPOSE_TEMPLATE}" > "${COMPOSE_FILE}"
    fi
    # Restore the pre-upgrade running state: bring the original (SRC_MAJOR) stack
    # back up so a stopped web/auth tier doesn't linger after an abort.
    if [[ "${STATE_SERVICES_STOPPED}" == "true" ]]; then
        warn "Restarting the original stack (postgres:${SRC_MAJOR}) to restore pre-upgrade state…"
        "${COMPOSE[@]}" up -d || true
    fi
    warn "Rollback complete — pre-upgrade stack restored."
}
trap 'rc=$?; if [[ $rc -ne 0 ]]; then rollback; fi' EXIT

# ---------------------------------------------------------------------------
# 1. Capture baseline (row counts + alembic head) and a full backup
# ---------------------------------------------------------------------------
WORKDIR="${REPO_ROOT}/pg-upgrade-${TIMESTAMP}"
run mkdir -p "${WORKDIR}"
BASELINE="${WORKDIR}/rowcounts.before.tsv"
POSTCHECK="${WORKDIR}/rowcounts.after.tsv"
RESTORE_LOG="${WORKDIR}/pg_restore.log"

log "Stopping web/auth services before baseline + backup (prevents writes during capture)…"
run "${COMPOSE[@]}" stop flask-server nginx vouch-proxy
STATE_SERVICES_STOPPED=true

log "Capturing baseline row counts on the ${SRC_MAJOR} cluster…"
if [[ "${DRY_RUN}" == "true" ]]; then
    echo "[dry-run] rowcounts > ${BASELINE}"
else
    rowcounts > "${BASELINE}"
    log "Baseline: $(wc -l < "${BASELINE}" | tr -d ' ') tables captured."
fi
SRC_ALEMBIC="$(alembic_head)"
log "Baseline alembic head: ${SRC_ALEMBIC:-<none>}"

if [[ "${SKIP_BACKUP}" == "true" ]]; then
    [[ -n "${BACKUP_DIR}" && -d "${BACKUP_DIR}" ]] || die "--skip-backup requires an existing --backup-dir."
    log "Reusing existing backup at ${BACKUP_DIR}"
else
    BACKUP_DIR="${BACKUP_DIR:-${WORKDIR}/full-backup}"
    log "Running full-backup.sh → ${BACKUP_DIR}"
    run bash ./full-backup.sh "${BACKUP_DIR}"
fi

# Locate the custom-format dump produced by full-backup.sh.
if [[ "${DRY_RUN}" == "true" ]]; then
    DUMP_FILE="${BACKUP_DIR}/database/<db>-<ts>.dump"
else
    DUMP_FILE="$(find "${BACKUP_DIR}/database" -name '*.dump' -type f 2>/dev/null | head -1 || true)"
    [[ -n "${DUMP_FILE}" ]] || die "no .dump found under ${BACKUP_DIR}/database — backup failed?"
fi
log "Using dump: ${DUMP_FILE}"

# ---------------------------------------------------------------------------
# 2. Stop the stack and swap the data directory aside
# ---------------------------------------------------------------------------
log "Stopping the stack…"
run "${COMPOSE[@]}" down

log "Renaming ${PG_DATA_HOST} → ${PG_DATA_OLD} (rollback copy, NOT deleted)…"
run mv "${PG_DATA_HOST}" "${PG_DATA_OLD}"
STATE_MOVED=true
run mkdir -p "${PG_DATA_HOST}"
STATE_FRESH=true

# ---------------------------------------------------------------------------
# 3. Render compose at the target image and start a fresh cluster
# ---------------------------------------------------------------------------
log "Rendering ${COMPOSE_FILE} from ${COMPOSE_TEMPLATE} (forcing ${TARGET_IMAGE})…"
if [[ "${DRY_RUN}" == "true" ]]; then
    echo "[dry-run] sed 's#postgres:[0-9]\\+#${TARGET_IMAGE}#' ${COMPOSE_TEMPLATE} > ${COMPOSE_FILE}"
else
    sed "s#postgres:[0-9][0-9]*#${TARGET_IMAGE}#" "${COMPOSE_TEMPLATE}" > "${COMPOSE_FILE}"
fi
STATE_RENDERED=true

log "Starting fresh ${TARGET_MAJOR} database (initdb on empty volume)…"
run "${COMPOSE[@]}" up -d database

log "Waiting for the new cluster to accept connections…"
if [[ "${DRY_RUN}" != "true" ]]; then
    wait_for_db || die "new ${TARGET_MAJOR} cluster did not become ready."
    NEW_MAJOR="$(server_major)"
    [[ "${NEW_MAJOR}" == "${TARGET_MAJOR}" ]] || die "new server reports major ${NEW_MAJOR}, expected ${TARGET_MAJOR}."
    log "New server major confirmed: ${NEW_MAJOR}"
fi

# ---------------------------------------------------------------------------
# 4. Reload the dump (same pg_restore path full-restore.sh uses)
# ---------------------------------------------------------------------------
log "Restoring dump into the ${TARGET_MAJOR} cluster (pg_restore --clean --if-exists)…"
if [[ "${DRY_RUN}" == "true" ]]; then
    echo "[dry-run] docker exec -i ${DB_CONTAINER} pg_restore --exit-on-error … < ${DUMP_FILE} > ${RESTORE_LOG} 2>&1"
else
    if docker exec -i -e PGPASSWORD="${POSTGRES_PASSWORD:-}" "${DB_CONTAINER}" \
        pg_restore -U "${POSTGRES_USER}" -d "${POSTGRES_DB}" \
        --clean --if-exists --no-owner --no-privileges --exit-on-error \
        < "${DUMP_FILE}" > "${RESTORE_LOG}" 2>&1; then
        log "pg_restore completed successfully (log: ${RESTORE_LOG})."
    else
        warn "pg_restore failed — see ${RESTORE_LOG}"
        tail -40 "${RESTORE_LOG}" >&2 || true
        die "restore failed; rolling back."
    fi
fi

# ---------------------------------------------------------------------------
# 5. Verify parity (row counts + alembic head)
# ---------------------------------------------------------------------------
log "Verifying row-count parity…"
if [[ "${DRY_RUN}" == "true" ]]; then
    echo "[dry-run] compare ${BASELINE} vs post-restore counts"
else
    rowcounts > "${POSTCHECK}"
    if diff -u "${BASELINE}" "${POSTCHECK}" > "${WORKDIR}/rowcounts.diff"; then
        log "Row counts match across all $(wc -l < "${POSTCHECK}" | tr -d ' ') tables. ✅"
    else
        warn "Row-count MISMATCH — see ${WORKDIR}/rowcounts.diff"
        cat "${WORKDIR}/rowcounts.diff" >&2
        die "parity check failed; rolling back."
    fi

    DST_ALEMBIC="$(alembic_head)"
    if [[ "${SRC_ALEMBIC}" == "${DST_ALEMBIC}" ]]; then
        log "Alembic head matches: ${DST_ALEMBIC:-<none>} ✅"
    else
        die "alembic head drift: before=${SRC_ALEMBIC:-<none>} after=${DST_ALEMBIC:-<none>}; rolling back."
    fi
fi

# ---------------------------------------------------------------------------
# Success
# ---------------------------------------------------------------------------
trap - EXIT
log ""
log "==================================================================="
log "  PostgreSQL ${SRC_MAJOR} → ${TARGET_MAJOR} upgrade complete ✅"
log "==================================================================="
log ""
log "  Rollback copy retained at : ${PG_DATA_OLD}"
log "  Backup archive            : ${BACKUP_DIR}"
log "  Work dir / parity logs    : ${WORKDIR}"
log ""
log "  Next:"
log "    1. Bring the rest of the stack up:   ${COMPOSE[*]} up -d"
log "    2. Smoke test the API and run:       uv run pytest"
log "    3. Once validated, reclaim space:    rm -rf '${PG_DATA_OLD}'"
log ""
log "  To roll back manually BEFORE deleting the copy:"
log "    ${COMPOSE[*]} down"
log "    rm -rf '${PG_DATA_HOST}' && mv '${PG_DATA_OLD}' '${PG_DATA_HOST}'"
log "    sed 's/postgres:${TARGET_MAJOR}/postgres:${SRC_MAJOR}/' ${COMPOSE_TEMPLATE} > ${COMPOSE_FILE}"
log "    ${COMPOSE[*]} up -d database"
