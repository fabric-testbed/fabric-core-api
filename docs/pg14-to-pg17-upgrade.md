# PostgreSQL 14 → 17 Upgrade Runbook

> Deployment step 5 of [`core-api-plan.md`](../core-api-plan.md) (Phase-0 groundwork).
> Brought into scope for the v2 modernization as an **early, independent maintenance
> window** — sequenced *before* any v2 tables exist (smallest data footprint = cheapest
> reload) and kept **orthogonal to the FastAPI cutover**.

## Why this is not just an image bump

A PostgreSQL major upgrade cannot be done by changing `postgres:14` → `postgres:17`
and restarting. The on-disk catalog format under `./pg_data` is **version-specific**;
a 17 server pointed at a 14 data directory refuses to start
(`database files are incompatible with server`). The upgrade is a **logical
dump-and-reload**: dump the running 14 cluster, initialize a fresh 17 cluster on an
empty data directory, reload, and verify parity. The old data directory is renamed
aside (never deleted) so rollback is instant.

Nothing in the v2 plan *requires* 17 — the queue/saga primitives the later phases use
(`FOR UPDATE SKIP LOCKED`, advisory locks, `ON CONFLICT` partial indexes) are all
PG14-era. This is an **operations sequencing choice**, done early so every later
additive Alembic migration is authored once against the final engine.

## Golden rule: rehearse on staging first

Run the **entire** procedure against a production-mirroring restore on a staging/beta
tier before touching production. The v2 branch strategy already stands `v2-develop` up
on staging against a production backup — that restore *is* a dump-and-reload, so it is
the natural rehearsal. Only schedule the production window after a clean staging run.

---

## Automated path (recommended)

[`helper_scripts/pg_major_upgrade.sh`](../helper_scripts/pg_major_upgrade.sh) orchestrates
the whole sequence with safety rails: it stops the web/auth services before the
baseline + dump, reuses `full-backup.sh` for the dump, renames the old data dir
aside, renders compose at `postgres:17`, reloads with `pg_restore --exit-on-error`,
verifies **per-table row-count parity** + **alembic head parity**, and
**auto-rolls-back** on any restore or validation failure.

```bash
cd <repo-root>
source .env                       # POSTGRES_* exported; api-database (14) up & healthy

# 1. Dry run — prints every action, changes nothing:
./helper_scripts/pg_major_upgrade.sh --dry-run

# 2. Execute (inside the maintenance window):
./helper_scripts/pg_major_upgrade.sh            # interactive confirm
# or non-interactive:
./helper_scripts/pg_major_upgrade.sh --yes
```

On success it prints the retained rollback copy (`./pg_data.pg14-<ts>`), the backup
archive, and the parity logs. After smoke-testing, reclaim space with
`rm -rf ./pg_data.pg14-<ts>`.

The script keeps `pg_restore` and `psql` runs **inside the DB container** so client and
server versions always match the cluster being read/written.

---

## Manual path (fallback / understanding)

If you prefer to drive it by hand, or the orchestrator hits an environment quirk:

```bash
source .env

# 1. Stop write-capable/external services before baseline + backup.
docker compose stop flask-server nginx vouch-proxy

# 2. Record a baseline you can verify against later.
docker exec api-database psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -At \
  -c "SELECT tablename FROM pg_tables WHERE schemaname='public' ORDER BY 1" \
  | while read t; do
      printf '%s\t%s\n' "$t" \
        "$(docker exec api-database psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -At -c "SELECT count(*) FROM \"$t\"")"
    done > rowcounts.before.tsv

# 3. Full backup (dump + JSON + config) of the quiesced 14 cluster.
./full-backup.sh ./pg-upgrade-backup
DUMP=$(find ./pg-upgrade-backup/database -name '*.dump' | head -1)

# 4. Stop the stack and swap the data dir aside (rename — do NOT delete).
docker compose down
mv ./pg_data ./pg_data.pg14-$(date +%Y%m%d-%H%M%S)
mkdir ./pg_data

# 5. Render compose at 17 and start a fresh cluster (initdb on empty volume).
cp docker-compose.yml.template docker-compose.yml     # template is already postgres:17
docker compose up -d database
# wait until: docker exec api-database pg_isready -U "$POSTGRES_USER" -d "$POSTGRES_DB"

# 6. Reload; any non-zero pg_restore exit means rollback, not "warnings only".
docker exec -i -e PGPASSWORD="$POSTGRES_PASSWORD" api-database \
  pg_restore -U "$POSTGRES_USER" -d "$POSTGRES_DB" \
  --clean --if-exists --no-owner --no-privileges --exit-on-error < "$DUMP"

# 7. Verify (see Validation below), then bring the rest up.
docker compose up -d
```

`full-restore.sh <archive> --skip-config` performs the same `pg_restore` step
interactively if you would rather reuse it than run `pg_restore` directly.

---

## Validation gates (all must pass)

1. **Server version:** `SHOW server_version;` reports `17.x`.
2. **Row-count parity:** counts per `public` table match `rowcounts.before.tsv` exactly
   (the script diffs this automatically and aborts on mismatch).
3. **Migration head:** `SELECT version_num FROM alembic_version;` is unchanged from
   before the upgrade (the dump carries `alembic_version`, so `flask db upgrade` should
   report "up to date", not a pending migration).
4. **App boots & tests green:** `uv run pytest`; smoke `curl -k https://localhost:8443/ui/`.

---

## Rollback

The old data directory is retained until you explicitly delete it, so rollback is a
rename-back:

```bash
docker compose down
rm -rf ./pg_data && mv ./pg_data.pg14-<ts> ./pg_data
sed 's/postgres:17/postgres:14/' docker-compose.yml.template > docker-compose.yml
docker compose up -d database
```

The committed `docker-compose.yml.template` stays at `postgres:17` on `v2-develop`;
only the local rendered `docker-compose.yml` is reverted for rollback.

---

## Production maintenance-window checklist

- [ ] Staging rehearsal completed cleanly against a production-mirroring restore.
- [ ] Announced window; API in maintenance/read-only or stopped before backup.
- [ ] Disk headroom ≥ size of `./pg_data` (the renamed copy is kept alongside).
- [ ] `./full-backup.sh` archive copied **off-host** before starting.
- [ ] Run the upgrade (`--dry-run` first, then `--yes`).
- [ ] All four validation gates pass.
- [ ] Stack back up; peer services (portal, CM, bastion) smoke-tested.
- [ ] Keep `./pg_data.pg14-<ts>` for a cool-off period before reclaiming space.

The generated `pg-upgrade-*` work directory and retained `pg_data.pg*` rollback
directory are ignored by git because they can contain database dumps, `.env`,
certificates, and other deployment secrets. Treat them as sensitive operational
artifacts and copy the backup archive off-host promptly.

## Notes & caveats

- **pg_dump version:** `full-backup.sh` runs `pg_dump` inside the 14 container, so the
  dump is produced by the 14 client. Restoring a 14 custom-format dump into a 17 server
  via 17's `pg_restore` is the standard, supported logical-upgrade path for an
  application schema like this (no exotic types). If you want to follow PostgreSQL's
  "dump with the newer client" guidance to the letter, dump with a 17 `pg_dump` pointed
  at the 14 server over the network instead.
- **`pg_upgrade` (in-place) is intentionally not used here.** It needs both 14 and 17
  binaries co-resident, which is awkward across separate container images; the
  dump-and-reload is simpler, fully rehearsable, and trivially reversible.
- **Related:** [`docs/full-backup-and-restore.md`](full-backup-and-restore.md) documents
  the underlying `full-backup.sh` / `full-restore.sh` tooling this runbook builds on.
