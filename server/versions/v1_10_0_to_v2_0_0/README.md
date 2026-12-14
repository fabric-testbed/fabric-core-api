# v1.10.0 → v2.0.0 migration helpers

Reference migrations and one-off scripts for the v2 modernization. Each
deployment owns its own Alembic chain (`migrations/` is gitignored and
host-local), so the `*_alembic.py` files here are **copied into
`migrations/versions/`** at upgrade time, not applied from this directory.

> See `server/versions/v1_9_0_to_v1_10_0/README.md` for the full chain-reconciliation
> runbook (`flask db current` / `flask db stamp` / diagnostic-noop autogenerate)
> if a deployment's `migrations/` scaffold is empty or divergent.

## Step 8b — persisted worker job model (`task_definitions`, `task_runs`)

Adds two **new, additive** tables — no existing table is altered:

- `task_definitions` — catalog of periodic worker tasks (name, enabled,
  schedule_kind/expr, singleton_key, last/next run, metadata).
- `task_runs` — one execution record per fire (status, started/finished,
  worker_id, result/error JSONB), FK → `task_definitions.id`.

Step 8b is **additive/observability only**: SKE scheduling and first-fire
anchoring are still driven by the existing `task_timeout_tracker` SKE row. The
worker now records a `task_run` around each fire and honors a `task_definitions`
`enabled` kill-switch (default `true`).

### Apply

```bash
# 1. ship the reference migration into the deployment's own chain
cp server/versions/v1_10_0_to_v2_0_0/task_models_alembic.py migrations/versions/

# 2. set down_revision to the current head, then upgrade
#    (find it with: flask db current)
$EDITOR migrations/versions/task_models_alembic.py    # down_revision = '<current head>'
flask db upgrade

# 3. seed the SKE task_definitions row (idempotent)
python -m server.swagger_server.database.utils.init_task_tracker

# 4. backfill task_definitions.last_run_at from the SKE tracker (idempotent)
python -m server.swagger_server.backup.utils.db_version_updates
```

Run order matters: the seed (step 3) must precede the backfill (step 4), which
only sets `last_run_at` when it is currently NULL. Both are idempotent and safe
to re-run.

### Notes / deferred

- `db_export.py` / `db_restore.py` are wired for these tables as of step 8c-3
  (restore order: `task_definitions` before `task_runs`, for the FK).
- `task_runs` retention/GC landed in step 8c-3: the worker leader runs a daily
  sweep (`WORKER_RETENTION_SWEEP_SECONDS`) that deletes rows older than
  `TASK_RUNS_RETENTION_DAYS` (default 90; age = `finished_at`, or `started_at`
  for orphaned `running` rows; `0` disables).
- The `/admin/tasks` API and `job_queue` claiming are step 8c.

## Step 8c — durable worker work queue (`job_queue`)

Adds one **new, additive** table — no existing table is altered:

- `job_queue` — durable jobs claimed by workers via `FOR UPDATE SKIP LOCKED`,
  with leases (`locked_by`/`locked_until`), retry/backoff (`attempts`,
  `max_attempts`, `run_after`), and dead-lettering (`status = dead_letter`).

Step 8c-1 is the **queue infrastructure** (model, migration, claim/enqueue
primitives, worker consumer). It ships no producers yet; run-now enqueue arrives
with the `/admin/tasks` API in step 8c-2. Job **claiming is not leader-gated** —
every worker replica claims concurrently (that is the point of `SKIP LOCKED`);
only the periodic scheduler and the stale-lease sweep stay leader-gated.

Two indexes are created explicitly by the migration (autogenerate cannot express
the partial predicate):

- `uq_job_queue_singleton` — `UNIQUE (job_type, resource_key) WHERE status IN
  ('queued', 'claimed')`; at most one active job per (type, resource). Rows with a
  NULL `resource_key` are distinct and never collide, so non-singleton jobs are
  unaffected.
- `ix_job_queue_claim` — `(status, priority, run_after)`; serves the claim query.

### Apply

```bash
# 1. ship the reference migration into the deployment's own chain
cp server/versions/v1_10_0_to_v2_0_0/job_queue_alembic.py migrations/versions/

# 2. set down_revision to the current head, then upgrade
#    (find it with: flask db current)
$EDITOR migrations/versions/job_queue_alembic.py    # down_revision = '<current head>'
flask db upgrade
```

No seed step: the queue starts empty.

### Notes / deferred

- `db_export.py` / `db_restore.py` are wired for `job_queue` (and
  `task_definitions`/`task_runs`) as of step 8c-3. Restored `claimed` rows carry
  a stale lease; the worker's stale-lease sweep requeues or dead-letters them.
- `job_queue` retention/GC landed in step 8c-3: the same leader sweep deletes
  **terminal** rows (`succeeded`/`failed`/`dead_letter`) older than
  `JOB_QUEUE_RETENTION_DAYS` (default 30; `0` disables). `queued`/`claimed`
  rows are never collected.

## Step 9a — worker-owned Core API metrics refresh

Moves the metrics-overview recompute off the anonymous
`GET /core-api-metrics/overview` — where concurrent requests could race the
delete-all-then-insert refresh into duplicate rows (`MultipleResultsFound` 500s)
— and onto the leader-elected worker. **No schema change**: the CAM task rides
the existing `task_definitions`/`task_runs` tables (step 8b) plus a new generic
scheduler loop in `worker.py` that schedules every enabled `task_definitions`
row with a registered periodic executor (idempotent tasks only; SKE stays
special-cased with its anchored first fire).

### Apply

```bash
# 1. seed the CAM task_definitions row (idempotent; also re-seeds the trackers)
python -m server.swagger_server.database.utils.init_task_tracker

# 2. backfill CAM last_run_at from the tracker AND ensure an overview row
#    exists, so anonymous clients never see an empty overview before the
#    worker's first fire (both idempotent)
python -m server.swagger_server.backup.utils.db_version_updates
```

### Notes

- The GET is now a pure read: `writes_database: false` flipped in lockstep in
  `auth_policy.yaml` and `swagger.yaml` (`x-fabric-authz`), enforced by the
  drift suite.
- On-demand refresh: `POST /admin/tasks/core_api_metrics/runs`. Cadence comes
  from `task_definitions.schedule_expr` (seeded from `CAM_TIMEOUT_IN_SECONDS`,
  3600); `enabled` and `schedule_expr` are PATCHable but are read at leadership
  start, so changes take scheduling effect after a worker restart (run-now
  works regardless).
- The recompute lives in `response_code/metrics_utils.py` (moved out of the
  controller so the worker can import it without the COmanage client chain).
- The CAM `task_timeout_tracker` row is now vestigial (nothing reads it); it
  stays seeded for rollback compatibility and will be retired in a later
  cleanup.

## Step 9b — worker-owned SSH-key maintenance (deactivate + GC)

Moves expired-key deactivation and garbage collection off the bastion's
`GET /bastionkeys` — a side-effecting GET whose cleanup cadence was unbounded
between bastion polls — and onto the leader-elected worker as one combined
`ssh_key_maintenance` task (deactivate first, because it freshens the `status`
field the bastion trusts; then GC). **No schema change**: rides the step-8b
tables and the step-9a generic scheduler loop.

### Apply

```bash
# 0. add the new env vars to the deployment's .env (see env.template):
#    SKM_DESCRIPTION='SSH Key Maintenance'
#    SKM_NAME='ssh_key_maintenance'
#    SKM_TIMEOUT_IN_SECONDS=3600

# 1. seed the SKM task_definitions row (idempotent; also re-seeds the trackers)
python -m server.swagger_server.database.utils.init_task_tracker

# 2. re-render/restart the worker after seeding so the leader snapshots and
#    schedules the new ssh_key_maintenance task_definition row
```

No backfill step: unlike SKE/CAM there is no prior `task_timeout_tracker` row,
so `last_run_at` starts NULL and is first set by the worker's first fire.

### Notes

- `GET /bastionkeys` is now a pure read: `writes_database: false` flipped in
  lockstep in `auth_policy.yaml` and `swagger.yaml` (`x-fabric-authz`),
  enforced by the drift suite.
- The hourly cadence (`SKM_TIMEOUT_IN_SECONDS`, 3600) bounds how stale a
  revoked-but-expired key's `status` can look to the bastion. Do not confuse
  it with `SSH_GARBAGE_COLLECT_AFTER_DAYS` (the GC selection window,
  unchanged).
- On-demand run: `POST /admin/tasks/ssh_key_maintenance/runs`. Run-now jobs
  execute on ANY replica's consumer thread, so the executor serializes
  concurrent runs with a session-level advisory lock on a dedicated
  connection (the legacy maintenance functions commit per key, which would
  release a transaction-scoped lock at the first commit).
- An unset `SSH_GARBAGE_COLLECT_AFTER_DAYS` makes the fire record a **failed**
  TaskRun (visible in `/admin/task-runs`) rather than killing the worker;
  deactivation has already committed by then, so the security-relevant half
  still happens.

## Step 9c — worker-owned auth-cache refresh (PSK + TRL)

Moves the CM **public signing key** (PSK) and **token revocation list** (TRL)
cache refreshes off the request path — where they ran lazily in three copies
(two PSK, one TRL) with no single-flight, and a failed CM fetch could commit
garbage over good state — and onto the leader-elected worker. The request path
now only **reads** the stored `task_timeout_tracker` values
(`response_code/auth_cache_utils.py`), with a bounded fallback: it refreshes
itself (single-flighted via an advisory lock) only when the stored state is
missing or older than **3×** the refresh interval, i.e. the worker looks dead.
**No schema change**: the tracker rows keep being the cache storage; the new
`task_definitions` rows only drive scheduling and run history.

### Apply

```bash
# 0. no new env vars: PSK_* / TRL_* (incl. PSK_TIMEOUT_IN_SECONDS=86400,
#    TRL_TIMEOUT_IN_SECONDS=300) already exist in every deployment .env

# 1. seed the PSK + TRL task_definitions rows (idempotent; re-seeds trackers)
python -m server.swagger_server.database.utils.init_task_tracker

# 2. backfill PSK/TRL last_run_at from the tracker rows (idempotent)
python -m server.swagger_server.backup.utils.db_version_updates

# 3. re-render/restart the worker AFTER seeding so the leader snapshots and
#    schedules the new rows (seed-before-restart, as with 9b)
```

### Notes

- Failure semantics are preserved deliberately: **PSK fails CLOSED** (no
  usable stored key → token validation raises → 401), **TRL fails OPEN**
  (no usable stored list → revoked tokens accepted, as before 9c) — but the
  TRL exposure is now bounded by the worker cadence (300s) + the 3× fallback
  (15 min) instead of unbounded.
- There is **no dead window during the rollout**: between the flask-server
  restart (read-only request path) and the worker restart (owns the cadence),
  requests serve the stored values and the 3×-stale fallback covers a slow
  worker rollout.
- The refresh **validates before it writes** and never overwrites the stored
  value on a failed CM fetch. This also fixes a legacy poisoned-cache bug: a
  CM revocation-list response without `data` used to commit `"null"`, after
  which every cached TRL read raised an uncaught TypeError into token
  validation (401s for all CM-token users) until the row was fixed by hand.
- Staleness observability: reads log a WARNING once the stored value is older
  than its refresh interval (worker behind/dead); `/admin/tasks` shows
  `last_run_at` for both tasks.
- TaskRun recording: PSK records every run (1/day); TRL records **failures
  only** (288 successes/day would swamp `task_runs`) while still advancing
  `last_run_at` on success. On-demand: `POST /admin/tasks/public_signing_key/runs`
  and `POST /admin/tasks/token_revocation_list/runs`.

## Step 10a — domain events + email outbox (engine only)

Adds the transactional-outbox engine of Phase 8: three **new, additive**
tables and a worker task, with **no producers yet** — no email behavior
changes in this slice (the SSH-expiry and project/personnel senders migrate
in 10b/10c).

- `domain_events` — the outbox source. Producers call
  `events_utils.emit_domain_event()` which only `session.add()`s, so the
  caller's own commit makes event + domain state **atomic**; a rolled-back
  mutation can never produce mail.
- `email_templates` — operator-owned template rows seeded from the legacy
  `EMAIL_TEMPLATES` dict verbatim (outbox renders byte-identical mail), plus
  the two creator templates the dict never had (`project_add_creator` /
  `project_remove_creator` — their call sites have silently never sent since
  v1.10.0). Seeded **enabled**; the fix becomes user-visible when the creator
  producers land in 10c.
- `email_outbox` — rendered, deliverable rows drained by the worker with
  retry/backoff (`EMAIL_OUTBOX_BACKOFF_BASE_SECONDS * 2^(attempt-1)`),
  dead-lettering after `EMAIL_OUTBOX_MAX_ATTEMPTS`, per-row `dedupe_key`
  replay guard, and recorded (never silent) **suppression**: disabled
  template, unresolvable recipient, or — for events marked
  `promotional: true` — a recipient with `receive_promotional_email=False`.

### Apply

```bash
# 0. add the new env vars to the deployment's .env (see env.template):
#    EMAIL_OUTBOX_DESCRIPTION / _NAME / _POLL_SECONDS (60) / _BATCH_SIZE (25)
#    EMAIL_OUTBOX_MAX_ATTEMPTS (5) / _BACKOFF_BASE_SECONDS (300)
#    EMAIL_OUTBOX_SEND_LEASE_SECONDS (300) / _RETENTION_DAYS (90)
#    DOMAIN_EVENTS_RETENTION_DAYS (365)

# 1. ship the reference migration into the deployment's own chain
cp server/versions/v1_10_0_to_v2_0_0/email_outbox_alembic.py migrations/versions/

# 2. set down_revision to the current head, then upgrade
#    (find it with: flask db current)
$EDITOR migrations/versions/email_outbox_alembic.py    # down_revision = '<current head>'
flask db upgrade

# 3. seed the email_outbox task_definitions row (idempotent; re-seeds trackers)
python -m server.swagger_server.database.utils.init_task_tracker

# 4. seed the email_templates table (idempotent, INSERT-if-missing by key:
#    operator-edited subjects/bodies/enabled flags are NEVER overwritten)
python -m server.swagger_server.database.utils.init_email_templates

# 5. re-render/restart the worker AFTER seeding so the leader snapshots and
#    schedules the new email_outbox task (seed-before-restart, as with 9b/9c)
```

### Notes

- The worker task (`email_outbox`, every `EMAIL_OUTBOX_POLL_SECONDS`) runs
  three phases, all claimed `FOR UPDATE SKIP LOCKED` so concurrent fires
  (leader schedule vs admin run-now) are safe without an advisory lock:
  dispatch undispatched events → rendered rows (stamping `dispatched_at` in
  the same transaction; the dedupe key makes crash-redispatch idempotent),
  recover `sending` rows whose delivery lease expired (a worker died
  mid-send; the claim consumed an attempt, so poison rows can't loop),
  then drain due rows — claim + commit first, SMTP with **no open DB
  transaction**, then a short per-row outcome commit. Delivery is
  at-least-once.
- `core_api_send_email` is hardened in place (context-managed connection +
  timeout): previously an unreachable SMTP host raised `UnboundLocalError`
  from `finally: server.quit()` that could 500 a request handler AFTER its
  commit. The legacy inline call sites keep swallow-and-log semantics until
  they migrate; outbox sends use `send_rendered_email`, which raises so
  failures are recorded and retried.
- TaskRun recording is failures-only (1 440 fires/day); individual send
  failures are per-row outbox state, not task failures. Delivery outcomes are
  audited to `metricsLogger` (`Email event eml:<uuid> sent|dead '<template>'
  to usr:<uuid>`).
- Retention: the leader's daily sweep purges terminal outbox rows
  (sent/dead/suppressed; age = `sent_at` else `created_at`) after
  `EMAIL_OUTBOX_RETENTION_DAYS`, then dispatched `domain_events` past
  `DOMAIN_EVENTS_RETENTION_DAYS` — outbox first, because events with
  surviving rows are never purged (NOT NULL FK + audit trail). `failed`
  rows are retryable live work and are never collected.
- Backup: `db_export.py`/`db_restore.py` cover all three tables (37→40);
  restore order is `domain_events` before `email_outbox` (FK). Restored
  `sending` rows carry a stale lease and are recovered on the next fire.

## Step 10b — SSH-key expiry warnings via the outbox (SKE becomes idempotent)

`ssh_key_expiry_check` no longer sends SMTP directly: each key in a 30/7/1-day
warning window emits ONE domain event whose idempotency key is
`(event_type, key uuid, expires_on)`, inserted `ON CONFLICT DO NOTHING`, and
the step-10a outbox renders and delivers it — **byte-identical to the legacy
mail** (templates were seeded verbatim in 10a). Re-fires and restarts emit
nothing new, so SKE is finally **idempotent**: it joins the generic
`task_definitions` scheduling loop and the tracker-anchored special case that
steps 7–9 carried (`compute_ske_schedule`/`build_scheduler`/`ske_task_enabled`
in `worker.py`) is **retired**. **No schema change.**

### Apply

```bash
# no new env vars, no migration, no new seeds:
#  - the SKE task_definitions row exists since step 8b (schedule_expr from
#    SKE_TIMEOUT_IN_SECONDS) and now drives SKE's generic scheduling
#  - email templates were seeded by the 10a deploy step

# 1. restart flask-server AND worker on the new image (the worker now
#    schedules SKE generically; first fire ~5 min after leadership)
```

### Notes

- **Transition day**: keys already warned by the legacy direct-send earlier
  the same day may receive ONE duplicate warning when the first post-deploy
  fire re-scans today's windows (no event rows exist for legacy sends).
  Bounded to that single day; from then on the dedupe key guarantees exactly
  one delivery per key per warning window.
- The `task_timeout_tracker` SKE row is now **vestigial** (no longer read for
  scheduling nor written by the check), like the CAM row since 9a; it stays
  seeded for rollback.
- **Rollback caveat**: a pre-10b worker anchors its first fire to the
  tracker's `last_updated`, which stops advancing after this deploy — on
  rollback the anchored schedule sees a stale timestamp and fires ~5 minutes
  after boot, re-sending the current windows once via the legacy direct path.
- Expiry warnings are operational mail: they always send regardless of
  `receive_promotional_email` (confirmed decision), and SKE keeps **full**
  TaskRun recording (1 fire/day).
- Suppression/observability: disabling the `people_sshkey_expiry_*` templates
  (10d admin API, or SQL until then) suppresses delivery visibly in
  `email_outbox` instead of silently dropping mail.

## Step 10c — project/personnel notifications via the outbox

The 13 inline `send_fabric_email` call sites in `projects_utils.py` /
`projects_controller.py` (project create/retire, lead change,
creator/member/owner add+remove, token-holder add+remove) now stage domain
events via `events_utils.emit_project_email_event()` **inside the mutation
transaction** — the same commit that persists the membership/lead/retire
change commits the event, and the step-10a outbox renders and delivers mail
byte-identical to the legacy sends. `email_utils` shrinks to the
`EMAIL_TEMPLATES` seed catalog; nothing sends SMTP from the request path any
more. **No schema change.**

### Apply

```bash
# no new env vars, no migration, no new seeds:
#  - email templates (incl. both creator templates) and the email_outbox
#    task_definitions row were seeded by the 10a deploy step
# 1. restart flask-server (the producers changed; worker code is unchanged
#    but restarts with the shared image)
```

### Notes / release notes

- **NEW user-visible mail**: `project_add_creator` / `project_remove_creator`
  notifications deliver for the first time — their call sites have existed
  since v1.10.0 but the legacy wrapper silently dropped unknown template
  keys; the templates were seeded ENABLED in 10a (confirmed decision).
  **Release-note this.**
- **Opt-out now honored**: all project/personnel mail is promotional — a
  recipient with `receive_promotional_email = false` gets a **suppressed**
  outbox row (recorded, never silent) instead of delivery. The legacy sends
  ignored the flag entirely. SSH-expiry warnings are unaffected
  (operational mail; always send).
- **Ordering bug fixed**: the legacy lead-change handler emailed the old lead
  BEFORE the commit, so it could announce a change that then rolled back.
  Both lead-change events now commit atomically with the lead swap.
- **Delivery latency**: mail leaves on the next `email_outbox` fire (~60s
  cadence) instead of inline during the request — expected behavior change.
- **Failure semantics**: an SMTP outage no longer risks 500ing project
  mutations after their commit, and failed deliveries retry with backoff and
  dead-letter visibly in `email_outbox` instead of vanishing into a log line.
- **Rollback**: pre-10c code resumes inline sends; events already committed
  by 10c code are still dispatched by the (unchanged) worker engine — each
  mutation produces exactly one of inline send or event, so no loss and no
  duplicates either direction.

## Step 10d — /admin/email templates + outbox API

Nine facility-operator operations (op count 76 → 85) over the 10a tables:
`GET/PATCH /admin/email/templates[/{key}]` and
`POST /admin/email/templates/{key}/preview` for operator-owned template
management, plus `GET /admin/email/outbox[/{uuid}]` and
`POST /admin/email/outbox/{uuid}/{retry|suppress|resume}` for delivery
observability and guarded status transitions. Auth mirrors `/admin/tasks`:
`@login_or_token_required` plus in-body services-token or facility-operator
authz (403). **No schema change, no new env vars, no new seeds.**

### Apply

```bash
# 1. restart flask-server (spec + handlers changed; worker code gains only
#    the dispatch render-guard and restarts with the shared image)
```

### Notes

- **PATCH render-validates before saving** (subject/body_text must format
  against the positional `{0}`=project_info `{1}`=people_info
  `{2}`=sshkey_info slots) and bumps `version` on content edits; template
  edits affect only not-yet-dispatched events. `enabled=false` suppresses
  visibly at dispatch (10a behavior, now operator-reachable — closes the
  "SQL until then" note in 10b).
- **Preview persists nothing**: renders stored text — or caller-supplied
  candidate subject/body_text — against sample or caller-supplied context.
  Connexion 2.x rejects a truly body-less POST on ops with a requestBody, so
  send `{}` for the defaults (revisit at the FastAPI cutover with the other
  Connexion quirks).
- **Transitions are guarded, non-blocking**: retry (failed|dead → pending,
  attempts reset), suppress (pending|failed → suppressed), resume
  (suppressed → pending). The row is claimed `FOR UPDATE SKIP LOCKED`
  (request paths never wait behind the worker's drain claim); an ineligible
  or worker-claimed row returns 400. Resume is only the inverse of explicit
  admin suppression; rows suppressed by system policy (opt-out, disabled or
  missing template, unresolved recipient, render error) stay suppressed.
- **Dispatch render-guard (defense in depth)**: a template that cannot
  `str.format` (e.g. edited directly in the DB, bypassing PATCH validation)
  now yields per-row `suppressed` outbox rows with reason
  `template render error` instead of poisoning the whole dispatch batch into
  an endless retry loop.
- **Rollback**: revert the image — the endpoints disappear; no data shape
  changed. Rows already retried/suppressed/resumed keep their states, which
  the 10a engine handles natively.

## Step 11a — fabric_operations control plane (schema + engine)

One additive table and its engine; **zero endpoint behavior change** (producers
adopt operation records in 11c, the `/admin/operations` API lands in 11b).
`fabric_operations` persists one row per admitted mutation: Idempotency-Key
replay (split partial-unique indexes for the create vs mutation cases),
one-active-operation-per-resource admission (partial unique index +
advisory-lock serialized `begin_operation` → deterministic 423 in producers),
execution leases (`lock_owner`/`lock_expires_at`), and guarded compare-and-set
status transitions in the lean `response_code/operations_utils.py`. Fresh
deployments also create a unique `uuid` index for the `/admin/operations/{uuid}`
lookup handle.

### Apply

```bash
# 1. copy the reference migration into your deployment's alembic chain:
cp server/versions/v1_10_0_to_v2_0_0/fabric_operations_alembic.py migrations/versions/
#    edit down_revision to your current head (flask db current), then:
flask db upgrade
# 2. add the new env vars (defaults shown in env.template):
#    FABRIC_OPERATIONS_JSON_MAX_BYTES=65536
#    FABRIC_OPERATIONS_PENDING_TTL_SECONDS=3600
#    FABRIC_OPERATIONS_RETENTION_DAYS=90
# 3. restart worker (its stale-lease sweep now also recovers operations and
#    the retention sweep GCs terminal rows), then flask-server (imports only)
```

### Notes

- **Statuses**: pending → running → succeeded | failed; pending → cancelled
  (admin, 11b); running past its lease → **needs_reconciliation** (the
  executor died mid-flight — whether the domain mutation landed is unknown,
  so it is deliberately neither auto-failed nor auto-retried, and retention
  never collects it); pending past `FABRIC_OPERATIONS_PENDING_TTL_SECONDS` →
  failed (it never started; otherwise it would hold the active-operation
  guard and wedge its resource forever).
- **`resource_uuid` is immutable after insert**: a create operation records
  the uuid of the resource it made in `result_json`, never by backfilling the
  column — backfilling would shift the row between the two partial replay
  indexes and break Idempotency-Key replay.
- **JSON hygiene**: `request_json`/`result_json`/`error_json` pass through
  `sanitize_json` — keys that look secret-bearing (token/secret/password/
  authorization/cookie/credential/bearer) are redacted recursively, then the
  document is size-capped (an oversize payload is REPLACED by a truncation
  marker; partial secrets never survive a naive string cut).
- **No lease heartbeat** (none exists for job_queue either): executors take a
  generous lease up front; the sweep arbitrates abandoned work.
- **Backup**: `db_export.py`/`db_restore.py` now cover 41 tables. Restored
  `running` rows carry a stale lease and are recovered to
  needs_reconciliation by the sweep; restored stale `pending` rows are failed
  by the pending TTL.
- **Rollback**: revert the image and (optionally) `flask db downgrade` — the
  table is additive; nothing reads it until 11b/11c land.

## Step 11b — /admin/operations API

Three facility-operator operations (op count 85 → 88) over the 11a table:
`GET /admin/operations` (status / operation_type / resource_uuid filters,
newest first), `GET /admin/operations/{uuid}`, and
`POST /admin/operations/{uuid}/cancel`. Auth mirrors `/admin/tasks`:
`@login_or_token_required` plus in-body services-token or facility-operator
authz (403). Existing 11a databases get one additive unique index on
`fabric_operations.uuid`; **no new env vars, no new seeds.**

### Apply

```bash
# 1. if step 11a was already applied before the uuid index existed, copy the
#    additive reference migration into your deployment's alembic chain:
cp server/versions/v1_10_0_to_v2_0_0/fabric_operations_uuid_index_alembic.py migrations/versions/
#    edit down_revision to your current head (flask db current), then:
flask db upgrade
# 2. restart flask-server (spec + handlers changed; nothing worker-side)
```

### Notes

- **Cancel is pending-only** and goes through the 11a engine's guarded CAS
  (`operations_utils.cancel_operation`), never a handler-side status write. A
  running operation returns 400: its executor is mid-flight, so its execution
  lease and the recovery sweep decide its fate (the 10d rule — reversal
  endpoints gate on WHY a state was entered, not on whether the target state
  is executable). A running row whose lease has expired is first recovered to
  `needs_reconciliation` by the sweep and is NOT cancellable either — an
  operator (or the step-12 reconciler) must decide it.
- **Cancelled rows record their provenance** in `error_json`
  (`reason: cancelled by administrator`, `by: <people uuid | token class>`),
  mirroring the engine's other terminal reasons.
- **Reads return the stored JSON documents verbatim** — they were redacted
  and size-capped at write time by `operations_utils.sanitize_json` (11a), so
  no response-side scrubbing is needed.
- **The operation `uuid` is unique-indexed** because it is the public details,
  cancel, and future polling handle; duplicate handles must fail at write time,
  not as ambiguous `one_or_none()` reads.
- **Ownership authz is deferred by design** (confirmed decision 3): every
  caller who can trigger the 11c producers can already read this surface;
  per-user operation reads arrive when a user-facing mutation adopts
  operations (step 12+).
- **Rollback**: revert the image and (optionally) downgrade the uuid-index
  migration — the endpoints disappear. Rows already cancelled keep their state,
  which the 11a engine handles natively.

## Step 11c — quotas writers become the first operations producer (dual-mode)

`POST /quotas`, `PUT /quotas/{uuid}` and `DELETE /quotas/{uuid}` now execute
inside `fabric_operations` records (step 11a) through one lean mutation core
(`response_code/quotas_core.py`) shared by the request path and the worker.
The sync contract is unchanged (200 as before); three behaviors are new:

- **`Idempotency-Key` header** (read via `flask.request.headers`; no spec
  parameter): a replay returns the recorded outcome of the original request —
  captured 200 body, recorded 400/404 error, 202 + Location while still in
  flight — instead of re-executing.
- **423 Locked** (first-ever `cors_423` caller) when the target quota already
  has an active (pending/running) operation.
- **`Prefer: respond-async`** opts in to `202 Accepted` + `Location:
  /admin/operations/{uuid}`: the operation row and a `quotas_operation`
  job_queue job land in ONE commit, any worker replica's consumer claims the
  job, and `quotas_job_handler` drives the same operation record through the
  same core. Poll the Location URL (11b API) for the outcome.

**No schema change, no new env vars, no new seeds** — rides the 11a table and
the 8c job_queue.

### Apply

```bash
# 1. restart worker FIRST (registers the quotas_operation job handler; an old
#    worker claiming a new job fails it "no handler" into retry/dead-letter)
# 2. then restart flask-server (only new flask-server code produces 202 jobs)
```

### Notes / release notes

- **Duplicate quota now returns a deterministic 400** ("already exists", from
  the `(project_uuid, resource_type, resource_unit)` unique constraint).
  Legacy returned 500: `create_fabric_quota_from_api` swallowed the
  IntegrityError and returned a cors_500 RESPONSE OBJECT that `quotas_post`
  then dereferenced as a quota row. PUT into a duplicate triple also 400s
  (was 500). `response_code/quotas_utils.py` is retired.
- **Legacy PUT field semantics are preserved** in the core: None/empty values
  are skipped, `quota_limit`/`quota_used` apply only when the JSON value is a
  float (integer JSON numbers are still silently ignored), enum text is
  casefolded. Validation detail strings are normalized to a `"Quotas: ..."`
  prefix (the request path keeps its legacy pre-validation texts for POST).
- **Atomicity**: the core stages + flushes but never commits; the producer
  commits the mutation together with the operation record's terminal
  transition (state + outcome land atomically). The async admit commits the
  operation row and its job in one transaction — no orphaned-pending window.
- **Failure semantics (async)**: domain outcomes (success or deterministic
  failure) are recorded on the operation record and the job SUCCEEDS —
  retrying a deterministic failure just repeats it, and mid-flight recovery
  belongs to the 11a lease + sweep. Job retry/dead-letter remains for
  infrastructure problems (missing operation/payload). An operation cancelled
  (11b) before its job runs stays cancelled: the handler's guarded start
  refuses it and the mutation never executes.
- **Recovery windows**: a crash after the sync `start_operation` leaves the
  row `running` until the lease expires → `needs_reconciliation` (operator
  decides). An admitted async operation whose job was consumed by an
  out-of-date worker fails into the record via the pending TTL
  (`FABRIC_OPERATIONS_PENDING_TTL_SECONDS`, default 3600).
- **Rollback**: revert BOTH images (flask-server first is safest — stops new
  202s; then worker). Operation rows are additive bookkeeping; still-queued
  `quotas_operation` jobs after a worker rollback dead-letter ("no handler")
  and their operations fail via the pending TTL — no quota state is touched.

## Spec-truth cleanup — RFC3339 timestamps + nullable response fields

Applies the two 11b review rules to the surfaces that predated them, plus two
quotas spec-truth fixes. **No schema/env/seed changes — flask-server restart
only.** All admin surfaces are v2-only (no deployed consumers); the quotas
format change ships with the 2.0.0 breaking release.

- **`format: date-time` fields now serialize RFC3339** (`datetime.isoformat()`,
  `T` separator) instead of `str(datetime)`'s space-separated form, across
  `/admin/tasks`, `/admin/task-runs`, `/admin/email/*`, and the quotas family
  (list/details/created bodies — including the `result_json` bodies captured by
  11c operations; bodies captured before this change replay the old format
  until retention collects them). One shared `_rfc3339` helper lives in
  `admin_tasks_controller` (the 11b copy was consolidated there).
- **`nullable: true` added** for every model-nullable field in
  `admin_tasks_one` (5), `admin_task_runs_one` (5),
  `admin_email_templates_one` (1), and `admin_email_outbox_one` (8);
  `quotas_one` needs none (every column is NOT NULL). With
  `CORE_API_JSON_RESPONSE_INDENT` set, nulls are retained in bodies, so
  validating clients needed the contract to allow them.
- **`POST /quotas` 200 now declares `quotas_details`** — the handler has
  returned the details shape since 1.x while the spec claimed the paginated
  list shape.
- **`PUT /quotas/{uuid}` declares its 404** (missing quota / missing target
  project).
- Pinned by `test_spec_datetime_nullable.py`: per-schema nullable and
  date-time sets, every mapper exercised against fake rows, and an AST pin
  that `str(<datetime field>)` cannot creep back into the five mapper files.

## Step 12a — lean registry client + saga engine primitives

Additive modules only; **zero endpoint behavior change** (the project-create
saga adopts these in 12b, the reconciler in 12c). Two pieces:

- **`response_code/registry_client.py`** — the lean COmanage client the
  worker can import: the client is built lazily on first use (the legacy
  `comanage_utils`/`vouch_utils` construct one at import and explode without
  deployment env), and the step primitives are **idempotent by
  construction** — `ensure_cou`/`ensure_person_role` check existence in the
  registry before creating (a blind re-create surfaces as HTTP 403 "Name In
  Use"), `remove_person_role` treats 404 as already-deleted, `rename_cou` is
  naturally idempotent. Primitives **stage local mirror rows
  (`FabricGroups`/`FabricRoles`) and never commit** — saga orchestration owns
  every commit boundary. Errors propagate (no legacy -1/False swallowing).
  Named without the "comanage" substring so the lean-import AST guard keeps
  forbidding the heavy legacy chain.
- **`operations_utils.advance_operation_step`** — the guarded `current_step`
  CAS (running + lock_owner), same discipline as the terminal transitions:
  `commit=False` when the session carries staged state, check the return,
  roll back on guard loss. A resumed saga re-enters at this cursor.

### Apply

```bash
# 1. (optional) add COMANAGE_API_TIMEOUT=30 to .env (see env.template) — the
#    lean client's per-request timeout; the legacy client keeps the library
#    default regardless
# 2. nothing else: no schema/seed changes, nothing imports the new module yet
```

### Notes

- No live test contacts COmanage: the new `SAGA_ENGINE_TEST_DSN` suite drives
  the primitives against a real Postgres with a fake registry client injected
  at the `_api` memo seam (the first fakeable COmanage seam in the codebase).
- Rollback: revert the image — the modules are dead code until 12b.

## Step 12b — project-create saga + /admin/operations retry

Project create becomes the first multi-step COmanage saga on the operations
control plane (op count 88 → 89 with the new retry endpoint). Sync contract
unchanged (200, legacy details body); `Prefer: respond-async` → 202 +
Location; `Idempotency-Key` replay renders the created project's CURRENT
representation (create bodies are request-layer-only). **No schema/env/seed
changes.**

### Apply

```bash
# 1. restart worker FIRST (registers the project_create job handler)
# 2. then restart flask-server
```

### Notes / release notes

- **Saga steps** (`current_step` values): local:project → cou:pm → cou:po →
  cou:tk → local:placeholders → role:creator → role:owner-lead. Each step
  commits its state together with the cursor advance; COU ids persist onto
  the project row IN the step that created them (the legacy flow held them
  in memory — a crash stranded orphan COUs). The placeholder step stages
  preferences/profile/tag/quotas in ONE commit (legacy spent ~30 commits
  here, 17 one-per-quota-row).
- **Forward-only failure**: a failed step records
  http_status/details/failed_step; `POST /admin/operations/{uuid}/retry`
  (failed-only guarded CAS; needs_reconciliation is NOT retryable) re-admits
  and any worker resumes from the cursor — idempotent steps
  (registry_client ensure_*) never duplicate COUs/roles. Retry also works
  for the 11c quotas operations.
- **Missing Idempotency-Key is logged, not required** (dual-mode clients
  unchanged; the plan's require-key posture lands with the client-migration
  workstream).
- Emails/events unchanged: project_create/add_creator/add_owner/add_lead
  domain events ride their step commits; analytics events fire post-saga.
  `create_fabric_project_from_api` is now dead code in projects_utils
  (removal deferred to 12d's personnel rework).
- Rollback: revert both images (flask-server first). In-flight failed
  operations keep their cursor; the pending TTL fails orphaned admits.

## Step 12c — operation reconciler (report-only)

A scheduled worker task (`operation_reconciler`, default daily) that reports
— never repairs — drift between local state and the COmanage registry:

- the **needs_reconciliation inbox** (operations parked by the lease sweep),
  each annotated in `error_json.reconciliation` with the report timestamp;
- **COU drift** (one registry call): mirror rows whose COU is gone/renamed,
  project-suffixed registry COUs with no mirror row (the partial-create
  orphan fingerprint), broken `co_cou_id_*` project links;
- **role drift** (one registry call per COU): scanned for implicated COUs
  only, bounded by `RECONCILER_ROLE_SCAN_LIMIT` (skips are counted, never
  silent).

The report lands in the run's `task_runs.result_json` (`_run_recorded_task`
now records a task's returned dict) and via
`POST /admin/tasks/operation_reconciler/runs` on demand. Repairs stay
operator-triggered (`/admin/operations/{uuid}/retry`, manual) until this
report has earned confidence.

### Apply

```bash
# 0. add the new env vars (defaults in env.template):
#    RECONCILER_DESCRIPTION='Operation Reconciler'
#    RECONCILER_NAME='operation_reconciler'
#    RECONCILER_TIMEOUT_IN_SECONDS=86400
#    RECONCILER_ROLE_SCAN_LIMIT=25

# 1. seed the task_definitions row (idempotent)
python -m server.swagger_server.database.utils.init_task_tracker

# 2. restart worker AFTER seeding (the leader snapshots task_definitions at
#    leadership start); flask-server needs no restart
```

### Notes

- **Report-only is enforced by test**: an AST pin forbids every registry
  write and session add/delete in the module; its single commit is the
  inbox annotation.
- needs_reconciliation stays non-terminal — retention never collects it;
  this report is how those rows become visible instead of forgotten.
- Rollback: disable the task via PATCH /admin/tasks/operation_reconciler
  (or revert the image); no schema changes.

## Step 12d — project mutations become sagas (personnel, lead, rename, retire)

The eight remaining project-family write handlers run through
`fabric_operations` records (dual-mode per 11c), completing step 12. **No
schema/env/seed changes; op count stays 89.**

### Apply

```bash
# 1. restart worker FIRST (registers the project_mutation job handler)
# 2. then restart flask-server
```

### Notes / release notes

- **Concurrency**: the active-operation index is the real mutex — a second
  mutation against a project with an active operation gets **423** (the
  first emitters for the status these endpoints have declared since
  Wave 1). The legacy `is_locked` lock-wrap is gone; `is_locked` remains a
  derived/user-facing flag only.
- **Idempotency-Key** honored on all eight (replay is identity-bound: the
  original requester or a facility/project admin; checked after
  authentication but before editability, so a retire's own success cannot
  block its replay). `Prefer: respond-async` → 202 + Location on the seven
  single-purpose endpoints; the combined `personnel` endpoint runs one
  operation per supplied type, sync-only.
- **Bug fixes**: retire finally persists `retired_date`/`modified_by_uuid`
  (legacy wrote non-column attributes, so retired projects could be
  resurrected by `projects_set_active`); personnel adds adopt pre-existing
  registry roles instead of double-creating them (the ensure_person_role
  split-brain); invalid personnel uuids now return 404 (legacy silently
  NOPed the whole batch via a swallowed AttributeError).
- **Behavior notes**: batch personnel diffs are resolved at admission;
  async lead change skips the `projects_set_active` recompute (GET
  recomputes); a rename inside a multi-field PATCH returns non-200 saga
  outcomes immediately (fields before the name branch already applied);
  `create_fabric_project_from_api` (dead since 12b) is removed.
- Rollback: revert both images (flask-server first). In-flight failed
  operations keep their cursor for `/admin/operations/{uuid}/retry`.

## Step 13a — status hygiene: 409 vocabulary, uniqueness DDL, upserts, 423 prechecks

Duplicate conflicts speak **409** (they were 500s through bare excepts or 400s
while the spec had no 409); four uniqueness gaps get real DDL; the racy
delete-all / check-then-insert writers become upserts; the four
declared-but-never-emitted 423 PATCH ops get an active-operation precheck.
**Op count stays 89; four reference migrations; no env/seed changes.**

### Pre-flight (BEFORE the upgrade window)

```bash
# REQUIRED — global UNIQUE(sub) fails while any sub has two owners
# (COmanage duplicate-CoPeople enrollments). Reconcile until empty:
docker cp server/versions/v1_10_0_to_v2_0_0/pre_flight_subject_identifier_report.py \
    api-flask-server:/tmp/
docker exec api-flask-server bash -lc \
    'source /code/.env && python /tmp/pre_flight_subject_identifier_report.py' \
    > subject_identifier_duplicates.md

# low risk — sshkeys (people_id, fingerprint); reconcile by deleting the newer row:
#   SELECT people_id, fingerprint, COUNT(*), ARRAY_AGG(id ORDER BY id)
#   FROM sshkeys GROUP BY people_id, fingerprint HAVING COUNT(*) > 1;
# (core_api_metrics and testbed_info dedupe themselves inside their migrations)
```

### Apply

```bash
# 1. copy the four reference migrations into the deployment chain:
cp server/versions/v1_10_0_to_v2_0_0/user_subject_identifiers_sub_unique_alembic.py migrations/versions/
cp server/versions/v1_10_0_to_v2_0_0/sshkeys_fingerprint_unique_alembic.py migrations/versions/
cp server/versions/v1_10_0_to_v2_0_0/core_api_metrics_unique_alembic.py migrations/versions/
cp server/versions/v1_10_0_to_v2_0_0/testbed_info_active_unique_alembic.py migrations/versions/

# 2. edit down_revision values as ONE LINEAR CHAIN. Do not point all four
#    files at the same current head, or Alembic will create four sibling heads:
#      user_subject_identifiers_sub_unique_alembic.py -> current head (`flask db current`)
#      sshkeys_fingerprint_unique_alembic.py          -> 8d2e1_user_sub_unique
#      core_api_metrics_unique_alembic.py             -> 8d2e2_sshkeys_fingerprint_uq
#      testbed_info_active_unique_alembic.py          -> 8d2e3_core_api_metrics_uq

# 3. upgrade once; the new head should become 8d2e4_testbed_info_active_uq:
uv run python -m flask db upgrade
# 4. restart worker FIRST (the metrics refresh task now upserts against
#    uq_core_api_metrics_type)
# 5. then restart flask-server
```

### Notes / release notes

- **409 Conflict (2.0.0 break)**: duplicate quota create/update (was 400),
  duplicate storage volume (POST precheck was 400; the concurrent-POST race and
  the PATCH volume_name duplicate were a 500/silent NOP), duplicate SSH key
  fingerprint (precheck was 400; the concurrent-PUT race silently inserted a
  duplicate row), concurrent testbed-info POST race (was MultipleResultsFound
  500s on every later read).
- **UNIQUE(sub) is global**: the services-auth lookup and check_cookie resolve
  a person from a bare sub — the index makes that sound. CONCURRENTLY, so
  login-path writes are not blocked during the build.
- **423 prechecks**: communities / project-funding / tags / topics PATCH now
  emit their long-declared 423 while the project has an active operation, and
  `projects/{uuid}` PATCH refuses the WHOLE request up front (previously a
  mixed patch could commit description/is_public and then 423 on the rename).
- Rollback: revert the image; `flask db downgrade` one step per migration if
  the DDL must come out (the dedupes are not reversed).

## Step 13b — project lifecycle sweep; GET /projects/{uuid} stops mutating

The worker owns project lifecycle state: a new `project_lifecycle` periodic
task (9c recipe) recomputes review/locked/retired/active for ALL projects with
set-based, DB-clock UPDATEs, and the GET-path `projects_set_active` recompute
is retired. The four mutation-path recompute call sites are unchanged.
**Op count stays 89; no schema changes; new env vars + task seed.**

### Apply

```bash
# 0. add the new env vars (defaults in env.template):
#    PROJECT_LIFECYCLE_DESCRIPTION='Project Lifecycle'
#    PROJECT_LIFECYCLE_NAME='project_lifecycle'
#    PROJECT_LIFECYCLE_TIMEOUT_IN_SECONDS=3600
# 1. seed the task_definitions row (idempotent)
python -m server.swagger_server.database.utils.init_task_tracker
# 2. restart worker AFTER seeding (the leader snapshots task_definitions at
#    leadership start)
# 3. then restart flask-server (retires the GET-path recompute)
```

### Notes / release notes

- **Eventual consistency window**: an expired project keeps its stale
  active/review flags for up to one sweep cadence (default 3600s) instead of
  being fixed by the next GET. The list endpoint always served stale flags —
  this extends that precedent to the details GET. The four mutation PATCHes
  still recompute inline.
- **Auto-retire stays SILENT** (no email, no domain event) — parity with the
  GET-path behavior it replaces; the first sweep over a never-GET-ed backlog
  must not mass-mail. Transition counts land in `task_runs.result_json`.
  The audited retire remains the explicit retire operation.
- **DB clock**: all comparisons use `now()` in SQL — the legacy recompute used
  the Python clock (skew-sensitive) and raised TypeError on NULL expires_on;
  both fixed by construction.
- The 12d async lead-change path (which skipped the recompute because "GET
  recomputes") is now recomputed by the sweep — same window as above.
- Rollback: revert the flask-server image (GET mutates again); optionally
  disable the task via PATCH /admin/tasks/project_lifecycle + worker restart.

## Step 13c — person refresh becomes a worker job; the login helper stops creating

The login-path COmanage person refresh moves to a `person_refresh` job_queue
job (singleton per person): check-cookie and whoami do a LOCAL inspect and
enqueue when the person's `updated` stamp is stale; the shared
`get_person_by_login_claims` helper is local-only (no COmanage, no
create-on-miss, no sub-drift heal); whoami and check-cookie gain an explicit
bootstrap branch (`bootstrap_person_from_login_claims`) that creates a
first-login user or heals a returning user's new sub synchronously;
`people/{uuid}` GET drops its per-view org-affiliation COmanage backfill (it
folds into the job). **Op count stays 89; no schema/env/seed changes.**

### Apply

```bash
# 1. restart worker FIRST (registers the person_refresh job handler)
# 2. then restart flask-server
```

### Notes / release notes

- **Refresh latency**: a stale user's COmanage mirror (roles, emails, subs,
  affiliations, active flag) now heals at worker cadence
  (WORKER_CONSUMER_POLL_SECONDS, default 5s) instead of inline on the GET.
  Post-enrollment activation and role changes inherit that latency. The
  first-login create and the new-sub heal remain SYNCHRONOUS in
  check-cookie/whoami, so no user is locked out waiting for a job.
- **External write timing moved**: update_fabric_person can write COmanage
  (JupyterHub role add/delete, token-holder role removal + email) — those now
  fire from the worker, not from a GET.
- **Sub-drift confinement**: a returning user with a NEW sub is healed only by
  check-cookie/whoami. Other endpoints see an empty person (401/403) until the
  portal's whoami call lands — the standard client flow does this first.
- **Silent-failure conversion**: update_fabric_person swallows its own errors;
  the job handler treats a non-advancing `updated` stamp as failure so the
  queue's retry/backoff/dead-letter applies instead of a silent no-op.
- **people_uuid_get / projects_uuid_get are now pure reads** (auth_policy
  updated); the unresolvable-affiliation GET loop (re-fired COmanage on every
  view, forever) is gone — the backfill retries at refresh cadence instead.
- Rollback: revert both images (flask-server first — it stops enqueueing).
  Under a pre-13c worker image a leftover queued person_refresh job has no
  registered handler and fails to dead_letter (noise, no damage); terminal
  rows age out via JOB_QUEUE_RETENTION_DAYS.

---

## Step 14a — FastAPI pilot scaffold (feat/fastapi-pilot-scaffold)

**Nothing deploys.** The step-14 pilot (`server/fabric_api/`) is local-only
evidence-gathering for the step-15 go/no-go gate: no compose service, no
entrypoint change, no schema/env/seed changes, op count stays 89 and
swagger.yaml/auth_policy.yaml are untouched. Deployed images are unaffected;
rollback = revert the merge (deletes inert files).

Local use only:

```bash
uv sync --group dev --group pilot                 # opt-in pilot dependency group
PYTHONPATH=./server uv run python -m fabric_api   # pilot on 127.0.0.1:6001
PYTHONPATH=./server uv run python -m fabric_api.openapi.export   # spec-from-code
```

**14c rehearsal flag**: the nginx fragment
(`server/fabric_api/nginx-pilot-routing.conf.example`) routes on method+URI;
HEAD/OPTIONS (and all writes) stay on Connexion by design — the pilot serves
GET only and would 405 them. The 14c gate evidence must record routing (not
porting) as the resolution, and the rehearsal must probe HEAD/OPTIONS/POST
against the shared /announcements URI space.

The A/B parity suite (22nd live gate) drives BOTH apps against one throwaway
Postgres and asserts raw-byte body + header-contract + request-shape parity:

```bash
FASTAPI_PILOT_TEST_DSN="postgresql+psycopg2://postgres:$PGPW@127.0.0.1:5433/postgres" \
    uv run pytest server/swagger_server/test/test_fastapi_pilot_live.py -q
```

### Safe routing rehearsal

`/announcements` is a shared read/write URI: the pilot owns only GET while
Connexion must continue serving POST, PATCH, and DELETE. A plain Nginx prefix
location is therefore unsafe. The step-14c rehearsal must use the method+URI
map in `server/fabric_api/nginx-pilot-routing.conf.example`: only the three
ported GET operations go to `:6001`; HEAD, OPTIONS, announcement writes, and
every other path stay on Connexion. The fragment also repeats the X-Vouch
header bindings required for the second upstream location and is reverted
after the local rehearsal.

---

## Step 14b — FastAPI pilot spike (feat/fastapi-pilot-spike)

**Nothing deploys** (same posture as 14a). Adds the worst-case async ORM
spike: `projects_uuid_get` ported to `server/fabric_api/` across ALL
identity tiers (anonymous / limited / privileged), with the legacy lazy
`subquery`/N+1 loading replaced by explicit `selectinload` plans, plus the
gate measurement harness (SQL statements per request, p50/p95 latency,
Connexion vs pilot on one seeded Postgres).

Identity: the authenticated tiers are reached through a DEV-ONLY header shim
(`X-Pilot-Sub`), inert unless `FASTAPI_PILOT_IDENTITY_SHIM` is set (pinned
by test + live check). The nginx rehearsal fragment deliberately does NOT
route `/projects/{uuid}` — the real tiers need the unported vouch stack.

Spike verdict inputs (`step14-pilot-fixture-v3`, 22-member project,
in-process; 40 timed requests after one warm-up):

| tier | connexion | pilot |
|---|---|---|
| anonymous | 9 queries, 7.79ms p50 / 8.89ms p95 | 9 queries, 7.30ms p50 / 8.21ms p95 |
| member (privileged) | 47 queries, 27.04ms p50 / 29.05ms p95 | 27 queries, 21.03ms p50 / 24.77ms p95 |
| facility operator | 47 queries, 26.89ms p50 / 31.66ms p95 | 27 queries, 20.12ms p50 / 21.09ms p95 |

The harness now measures the growth claim at two fixture sizes. Removing the
20 bulk members changes each privileged legacy request from 47 to 27 queries
(+20 when restored from 2 to 22 listed members), while the pilot remains 27
at both sizes (+0). The test asserts both deltas. Vouch-cookie minting and
test-client cookie mutation happen before the timing window, so both stacks'
latency samples contain only the in-process request.

Full numbers regenerate via the live suite. By default pytest writes
`spike_measurements.json` under its temporary directory and leaves the repo
clean; set `FASTAPI_PILOT_MEASURE_DIR` only when retaining a gate artifact:

```bash
FASTAPI_PILOT_TEST_DSN="postgresql+psycopg2://postgres:$PGPW@127.0.0.1:5433/postgres" \
    FASTAPI_PILOT_MEASURE_DIR=/tmp/step14b-evidence \
    uv run pytest server/swagger_server/test/test_fastapi_pilot_spike_live.py -q -s
```

### Async-ORM conversion-cost evidence

Measured against `v2-develop` with `git diff --numstat`:

- Whole 14b slice: **18 files / 1,722 additions / 7 deletions**, including
  all runtime, fixture, oracle, measurement, golden, and documentation work.
- Runtime conversion: **6 files / 675 added lines** — async service 356,
  response schemas 106, route 87, identity shim 82, app/OpenAPI wiring 25,
  and async model-import/session plumbing 19. The rest of the PR is the
  fixture, oracle, measurement harness, contract pins, goldens, and this
  runbook; no legacy runtime file is changed.
- `Model.query` sites converted in this one handler/helper closure: **5** —
  project lookup, profile lookup, matrix lookup, quotas lookup, and the
  per-storage requester lookup. Their replacements are four explicit service
  selects (project, matrix, quotas, batched requesters) plus an eager-loaded
  profile; the separate dev identity path adds one explicit person/roles
  select. The requester lookup is one batched `IN` query rather than one query
  per storage row.
- Explicit relationship paths: communities/funding for anonymous reads;
  authenticated reads additionally load topics, tags, project preferences,
  lead/creator/member/owner/token-holder people plus their preferences,
  storage plus sites, and profile plus preferences/keywords/references.
- Extrapolation inventory: the static migration baseline
  `rg '\b[A-Z][A-Za-z0-9_]*\.query\b' server/swagger_server/response_code`
  finds **261 call sites across 31 files**. This spike converts 5/261 sites,
  but it is intentionally relationship-heavy; its 675-line cost and latency
  win are a worst-case planning input, not a per-operation multiplier.
- Evidence bounds: fixed local Postgres 14 dataset, in-process clients, 40
  latency samples, and two member cardinalities. The query-growth result is
  structural; the latency values are local snapshots and must not be treated
  as production capacity numbers.

Known legacy indeterminism (gate-evidence item): the wire ORDER of the four
personnel arrays is unspecified — the relationships declare no order_by, so
it is Postgres heap/plan dependent and varies between seeds even on the
legacy stack alone. The A/B oracle accepts a divergence ONLY when sorting
those four arrays by uuid reconciles the bodies byte-for-byte.

---

## Step 14c — FastAPI pilot gate evidence (feat/fastapi-pilot-evidence)

**Nothing deploys** (same posture as 14a/14b). Produces
`docs/step14-gate-evidence.md`: the five gate criteria (`core-api-plan.md:267`)
answered from the 14a/14b evidence plus a dual-routing rehearsal run for the
document, the extrapolation to the full 261-site conversion, and the step-15
go/no-go recommendation. Op count stays 89; `swagger.yaml` and
`auth_policy.yaml` untouched. Runtime remains unchanged: code changes are
limited to clarified comments on
`server/fabric_api/nginx-pilot-routing.conf.example` and test-only gate pins.

### Reproducing the rehearsal

Both real apps over real HTTP behind a real nginx, against one throwaway PG
seeded with `step14-pilot-fixture-v3`. Connexion on `:6000` (werkzeug), pilot on
`:6001` (uvicorn), nginx on `:8081` carrying the fragment's routing logic.
Rehearsal-only instrumentation adds an `X-Rehearsal-Upstream` response header —
ported GETs are byte-identical, so a probe otherwise cannot tell which app
answered — plus a stub standing in for vouch-proxy.

Probe classes (13 total, all passing): the three ported GETs reach the pilot;
HEAD/OPTIONS on the same URIs stay on Connexion; POST/PATCH/DELETE on
`/announcements` stay on Connexion and return Connexion's own 400/401 rather
than a pilot 405; `GET /projects/{uuid}` stays on Connexion despite being
ported; unported paths are untouched. Reversion = delete the three pilot arms
from the map, which restores 100% Connexion with no app change or restart.

### The topology trap (rehearsal finding)

The fragment is correct ONLY when merged into the existing TLS server block,
which declares `auth_request /validate` at **server** scope
(`nginx/default.conf.template:51`); named locations inherit it. Proven both
ways with an echo upstream reporting the forwarded header:

| variant | pilot location forwards | connexion location forwards |
|---|---|---|
| server-level `auth_request` + re-binding | `rehearsal-user@example.org` | `rehearsal-user@example.org` |
| server-level `auth_request`, re-binding deleted | `<ABSENT>` | `rehearsal-user@example.org` |

So the codex 14a finding #2 re-binding line is load-bearing, and its absence
fails silently and asymmetrically. An earlier rehearsal iteration that declared
`auth_request` inside `location /` instead produced a FALSE POSITIVE — the pilot
location forwarded nothing whether or not the re-binding was present, reading as
"the fragment is broken". **Rule: an nginx fragment can only be validated in the
server topology it will actually be installed into; testing it in isolation can
invert the result.**

### Review close-out: generated parity + side-effect pin

The first review found that the generic live Schemathesis half was skipped, so
criterion 2 had been marked met without generated A/B evidence. The pilot live
gate now builds Schemathesis strategies from canonical `swagger.yaml` and sends
25 deterministic positive examples for each of the four ported operations to
both in-process apps: **100 generated requests per stack**, with identical
status, raw body, and header contract required. UUID details paths use seeded
valid UUIDs and offsets are bounded to the schema's `int32` domain. Coverage
probes for HEAD/OPTIONS remain out of scope because routing—not porting—is their
tested resolution.

This is parity, not unrestricted schema conformance: preserved legacy behavior
such as NULL announcement dates rendered as `"None"` violates `format: date` on
both stacks and remains explicit compatibility debt. Separately, the four
ported legacy GET handlers now have an AST gate rejecting direct DB writes,
lifecycle recomputation, email sends, and direct COmanage mutations. Policy ↔
OpenAPI drift and runtime-source purity are therefore described and tested as
two distinct claims.

The GO sequencing condition is also resolved against PR #171: **W1 lands before
step 16 begins production cutover** (and therefore before the step-18 retirement
it hard-blocks), not merely at any point before step 18.

### Verification

Full live matrix on a fresh throwaway postgres:14 at
`CORE_API_JSON_RESPONSE_INDENT=0`: **596 passed / 2 skipped across 22 gates**
(598 collected). Both skips are correct-by-design — the standalone golden suite
defers to the A/B suite that seeds `GOLDEN_DATASET`, and the schemathesis live
conformance half needs `SCHEMATHESIS_BASE_URL`; generated A/B parity runs in the
pilot live gate. Spike measurements regenerated and
consistent with 14b: privileged tiers 47→27 queries and ~26% lower p50, with the
O(members)-vs-O(1) growth claim re-asserted at two fixture sizes.

The rehearsal leaves no trace: containers removed, staged configs deleted, both
app processes stopped, ports released, `git status` clean.

## W1a — managed service tokens (`service_tokens`)

Adds one **new, additive** table — no existing table is altered:

- `service_tokens` — hashed managed service-token records (Phase 3 / W1):
  display name, `token_class` (ansible/readonly/services + reserved bastion),
  public `token_id`, SHA-256 `token_hash` (never plaintext),
  `allowed_operations` JSONB, expiry, revoked/last-used timestamps, creator and
  revoker tracking.

W1a is **additive**: the three env static tokens
(`ANSIBLE_AUTHORIZATION_TOKEN`, `READONLY_AUTHORIZATION_TOKEN`,
`SERVICES_AUTHORIZATION_TOKEN`) keep working as a bootstrap fallback for one
release. Managed tokens are minted via the new `/admin/service-tokens` API
(facility-operator only; plaintext returned exactly once on create/rotate) and
verified ahead of the env fallback: `fabt_<token_id>_<secret>` → lookup by
`token_id` → constant-time compare against `token_hash`, with revocation and
expiry checked before acceptance.

### Apply

```bash
# 1. ship the reference migration into the deployment's own chain
cp server/versions/v1_10_0_to_v2_0_0/service_tokens_alembic.py migrations/versions/

# 2. set down_revision to the current head, then upgrade
#    (find it with: flask db current)
$EDITOR migrations/versions/service_tokens_alembic.py    # down_revision = '<current head>'
flask db upgrade
```

No seed and no backfill: the table starts empty, and env tokens keep every
existing consumer working until a managed token is minted for it.

### Notes / deferred

- The `bastion` enum member is reserved for W1b (bastion header dual-accept);
  bastion-class records can be minted but do not authenticate anywhere yet.
- Ansible least-privilege re-scope (synthetic claims + explicit per-op grants)
  is W1b; in W1a a managed ansible token carries the same privileges as the env
  ansible token.
- Edge rate-limiting on all simple-token paths is W1c (nginx template).

## W5a — worker liveness heartbeats (`worker_heartbeats`)

Adds one **new, additive** table — no existing table is altered:

- `worker_heartbeats` — one row per worker replica, re-stamped on every beat:
  `worker_id` (`host:pid`, unique), `is_leader`, DB-stamped `leader_since`,
  `consumer_alive`, `scheduler_alive`, `last_seen`, and `started_at`.

W5a exists because **the process being alive is not the same as the work
happening**. Six failure modes were in scope, and only the first is visible
today: the process dying; the scheduler stopping while leadership is still
held (the retired `GET /start` thread's exact failure); the `job_queue`
consumer thread dying so jobs pile up; no replica leading at all; work claimed
but not progressing; and poison messages accumulating. The row therefore
carries the **threads'** state, not the process's existence.

`scheduler_alive` is `false` on standbys **by design** — they run no
scheduler. A standby is locally healthy only while another fresh replica is a
viable leader. Lock ownership is recorded immediately; the scheduler gets a
bounded DB-stamped startup grace before a lock holder without a running
scheduler makes every replica's probe fail.

### Apply

```bash
# 1. ship the reference migration into the deployment's own chain
cp server/versions/v1_10_0_to_v2_0_0/worker_heartbeats_alembic.py migrations/versions/

# 2. set down_revision to the current head, then upgrade
#    (find it with: flask db current)
$EDITOR migrations/versions/worker_heartbeats_alembic.py   # down_revision = '<current head>'
flask db upgrade

# 3. re-render docker-compose.yml from the template to pick up the worker
#    healthcheck, then recreate the worker
docker compose up -d --force-recreate worker
docker compose ps        # worker should report (healthy) within start_period
```

No seed and no backfill: replicas populate the table on their first beat, and
the row is removed on clean shutdown. The first successful beat resets
`started_at` and `uuid`, so an ordinary Docker restart remains visible even
though the worker reuses the same hostname and PID 1.

### Probe

The compose healthcheck runs `docker-entrypoint.sh probe`, which exits 0 only
when a worker **in that container** has a fresh beat and a live consumer thread,
and the cluster has a fresh leader whose scheduler is running or still within
its bounded startup grace. It executes one lean query and never builds the
Connexion app: it runs on every healthcheck interval.

```bash
docker compose exec worker /code/docker-entrypoint.sh probe   # 0 healthy, 1 not
```

**This marks, it does not restart.** `restart: unless-stopped` reacts to a
container *exiting*, not to it being unhealthy — the probe is a signal for
whoever is watching. Depth/lag across replicas is `GET /admin/worker/health`
(W5b).

### Notes / deferred

- Not backed up, deliberately: `db_export`/`db_restore` skip this table,
  `full-backup.sh` excludes its table data from both pg_dump formats, and
  `full-restore.sh` truncates it defensively for older archives.
  `test_backup_wiring` pins every path. A restored heartbeat could make a dead
  replica look alive — worse than no row, which readers already handle.
- Stale rows are collected by the leader's existing retention sweep, using the
  same window readers use, so a row is never dropped while anything would
  still have trusted it.
- Tuning: `WORKER_HEARTBEAT_SECONDS` (30), `WORKER_HEARTBEAT_STALE_SECONDS`
  (90, i.e. three missed beats), and
  `WORKER_SCHEDULER_START_GRACE_SECONDS` (60). Raise the stale window before
  the interval, never the other way round.
- Queue depth, oldest-queued age, and dead-letter counts are **W5b**
  (`GET /admin/worker/health`); per-job listing remains **W2**
  (`/admin/jobs`).

## W5b — worker/queue health surface (`GET /admin/worker/health`)

**No schema change.** One new read operation (**94 → 95**) plus a leader-gated
gauge log line. Completes **W5** and **DoD #10**.

W5a answered *"is this container's worker alive and working?"* for the
healthcheck. W5b answers the questions a human asks next, across the cluster,
and closes the last two W5 failure modes:

- **work claimed but not progressing** — depth alone is a weak signal, because
  a wedged queue with one poison job in front sits at depth 1 forever.
  `oldest_queued_age_seconds` is the number that actually moves.
- **poison messages accumulating** — `dead_letter` on the queue, `dead` and
  `failed` on the outbox, and **undispatched `domain_events`**. That last one
  matters on its own: a stalled dispatcher shows up *only* there, because the
  outbox stays empty and healthy-looking precisely because nothing is being
  fanned out into it.

### The endpoint

`GET /admin/worker/health` — facility-operator (vouch cookie or CM user JWT) or
a **services** token; every other token class gets 403. Returns one result
object: fresh replicas with their liveness flags, the leader (or `null`),
`job_queue` counts by status + oldest-queued age, `email_outbox` counts by
status + oldest-pending age, and undispatched `domain_events` + age.

`leader: null` is load-bearing — it means **no replica is both leading and
running a scheduler**, i.e. nothing is scheduling periodic work.

Status maps are **zero-filled from the enum**: a count that only appears once
it is non-zero disappears exactly when it becomes good news, which breaks any
consumer that graphs or diffs it.

**Aggregates only.** Per-job listing and mutation remain **W2**
(`/admin/jobs`); this endpoint must not grow into it.

### The gauge line

The leader logs one flat, greppable line every `WORKER_HEALTH_GAUGE_SECONDS`
(default 300) — the log half of the W5 decision (expose and log; **no
alerting**, because a threshold email rides the same outbox it is monitoring):

```
Core API worker health replicas=2 leader=host-a:1 job_queue.queued=3 \
  job_queue.claimed=1 job_queue.dead_letter=0 job_queue.oldest_queued_age_s=42 \
  outbox.pending=0 outbox.failed=1 outbox.dead=0 outbox.oldest_pending_age_s=none \
  domain_events.undispatched=0 domain_events.oldest_age_s=none
```

`none` rather than `0` for an absent age: an empty queue has no oldest age, and
`0` would read as "work is waiting and perfectly fresh" — the opposite of the
truth.

It runs on **its own interval**, not folded into an existing sweep: the
retention GC runs daily and the stale-lease sweep every minute, and neither
cadence was chosen for observability.

### Apply

Nothing to migrate. Re-render `docker-compose.yml` if you have not already, and
restart the API and worker so the new operation and the gauge job load.

### Notes

- The collector lives in the **lean** `database/worker_health_ops.py` because
  the worker imports it for the gauge lines and worker code may only import
  lean modules. Both the endpoint and the log line read the same function, so a
  graph and a log line can never disagree about what "queue depth" means.
- Ages are computed **DB-side** (`now() - min(...)`), for the same reason
  heartbeat freshness is: a caller's clock is not evidence about the database.

## W2 — job_queue admin surface (`/admin/jobs`)

**No schema change.** Four new read/action operations (**95 → 99**), closing the
step-8c scoping oversight where `job_queue` shipped without the admin surface
every sibling table got. Completes **DoD #5**.

```
GET  /admin/jobs                 list; filters: status, job_type, offset, limit
GET  /admin/jobs/{uuid}          one job, including last_error_json
POST /admin/jobs/{uuid}/retry    dead_letter|failed -> queued, attempts reset
POST /admin/jobs/{uuid}/cancel   queued -> failed (terminal)
```

Facility-operator (vouch cookie or CM user JWT) or a **services** token; every
other token class gets 403.

**Shape:** POST action sub-resources, not the `PATCH /{uuid}` the plan
originally specified — matching `/admin/operations` and `/admin/email/outbox`.
The plan has been amended with the reasoning; `/admin/tasks/{name}` keeps PATCH
because it is a genuine catalog field edit.

### Two rules the transitions enforce

**A live lease is the mutex → 423.** Claimed rows are protected by a lease, not
a row lock (`claim_job` commits before the handler runs), so an admin write
against a live lease races a running handler with no coordination. The response
names the holder and the expiry. An **expired** lease does not block anyone —
its holder is presumed dead and the stale-lease sweep would recover it anyway.
There is deliberately **no force flag**: a forced cancel mid-COmanage-saga
leaves the external system half-mutated, the exact split-brain the saga layer
exists to prevent.

**Retry resets `attempts` to 0.** This is the non-obvious part. `fail_job`
dead-letters once `attempts >= max_attempts`, so requeueing a capped job
*without* resetting would be claimed once, fail, and re-dead-letter
immediately — a silent no-op that reads as "retry did nothing".

### Conflicts an operator will meet

- **409 wrong status** — the guarded CAS matched nothing, so the handler
  re-reads the row and says which statuses the verb accepts.
- **409 singleton collision** on retry — `uq_job_queue_singleton (job_type,
  resource_key) WHERE status IN ('queued','claimed')` rejects requeueing when a
  **newer active job** already owns that (type, key). Caught as an
  `IntegrityError` and rolled back, so the dead-lettered row is left untouched
  rather than half-flipped. Note `/admin/operations` retry returns **400** for
  its analogous readmit conflict; W2 uses 409 because step 13a's status
  vocabulary post-dates it — do not "harmonise" by regressing to 400.

### Apply

Nothing to migrate. Restart the API so the four operations load.

## Issue #224 — one-shot org-affiliation repair (`repair_org_affiliation`)

`FabricPeople.org_affiliation` is the only source `journey_tracker_utils`,
`people_uuid_get` and `core_api_metrics` consult, so a NULL FK renders as
`null` / `'Unknown'`. Measured from a full publication-tracker backfill walk:
**613 of 3,285 people (19%)**.

Two different causes sit inside that number:

1. **The IdP sent `O` but no `Affiliation`.** eduPersonAffiliation used to be a
   precondition for storing the OrgIdentity at all, so the organization *name*
   was discarded with it. Fixed in the code (`comanage_utils`, `db_load`,
   `db_verify`) — but only for people who refresh afterwards.
2. **COmanage has no `O` attribute for the identity.** `Organizations.organization`
   is `NOT NULL`, so a nameless org cannot be stored as-is. Naming it is a
   product decision and is deliberately **not** made by this script.

The ordinary backfill is login-driven — the worker `person_refresh` job repairs
a NULL FK, but only for people who come back — so dormant accounts never heal.
This script walks the whole NULL population once.

### Apply

```bash
# 1. report only - no database writes, no COmanage writes (this is the default)
python -m swagger_server.database.utils.repair_org_affiliation

# 2. rehearse on a slice
python -m swagger_server.database.utils.repair_org_affiliation --limit 25

# 3. commit the repair
python -m swagger_server.database.utils.repair_org_affiliation \
    --apply --json-out /var/log/fabric/org-affiliation-repair.json
```

Idempotent — re-running only picks up people who are still NULL. Costs one
COmanage call for the org-identity catalog plus one per affected person; the
catalog is prefetched precisely so a 600-person walk is ~600 calls, not ~1,200.

### Reading the report

The outcome buckets answer the three checks in issue #224 directly:

- `created_org` / `linked_existing_org` — repaired.
- `no_organization_name` — cause (2), the population that needs the naming
  decision. `nameless_org_identities_with_affiliation_value` says how many of
  them at least carry an eduPersonAffiliation.
- `no_org_identity_links` / `all_org_identities_deleted` — kept distinct on
  purpose; "never linked" and "link went away" are different stories.
- `unresolved_by_idp` — the per-IdP clustering (issue #224 check 2).
- `unresolved_with_user_org_affiliations` — issue #224 check 1, and **expect
  this to be non-zero**. The two sources are refreshed on different schedules:
  `update_fabric_person` calls `update_user_org_affiliations` on *every*
  refresh, but the FK is only ever set by `create_fabric_person_from_co_person_id`
  at enrollment and by the `person_refresh` backfill. So anyone enrolled before
  their organization's row existed keeps a NULL FK while the string list fills
  in behind it. Those people are pure mapping loss — the name is already in the
  database, in a field no consumer reads — which is what makes issue #224's
  fix 1 (consumer fallback to `user_org_affiliations`) worth doing on top of
  this repair.
- `multi_link_people` — people with more than one org identity link. The
  production loop has no `break` and lets the **last** link win with no defined
  order (issue #76), so their FK can change between refreshes. The repair takes
  the lowest `OrgIdentityId` so it is at least stable; picking the *right* one
  is #76's job.

### Running it on a deployed tier (`scripts/org-affiliation-dry-pass.sh`)

The dry pass needs **no deploy**. `repair_org_affiliation.py`'s only new
dependency is `comanage_utils.UNSPECIFIED_ORG_AFFILIATION`, and that is a
*runtime attribute access* inside the `--apply` row-creation branch, not a
from-import — everything else it imports exists on 1.x. So it runs unmodified
against `v1.11.4`, which is also what makes its report the correct **"before"**
baseline for issue #224.

```bash
scp server/swagger_server/database/utils/repair_org_affiliation.py \
    scripts/org-affiliation-dry-pass.sh \
    fabric-beta-3:/tmp/
ssh fabric-beta-3 'sudo bash /tmp/org-affiliation-dry-pass.sh --limit 25'   # rehearse
ssh fabric-beta-3 'sudo bash /tmp/org-affiliation-dry-pass.sh'              # full dry pass
```

scp then `bash /tmp/…`; never pipe the script through `sudo -iu nrig-service`
on stdin. Order: **beta-3 first, then uis** — alpha-6 is carrying step-16 flip
traffic and this would be noise there.

**Why an ephemeral container, not `docker exec`.** `server/` is *not*
bind-mounted into `api-flask-server` (only `logs/metrics`, `migrations` and
`backup/data` are), so the code is baked into the image and dropping the
payload into the host checkout does nothing — the serving container never sees
it. The script instead mounts the payload **read-only** into a throwaway
`docker compose run --rm --no-deps` container off the same image. The serving
stack is never touched and nothing is left behind, while the ephemeral
container still gets the real compose network (database reachable) and the real
baked-in `/code/.env` (COmanage credentials and `PYTHONPATH`).

**`--apply` is guarded.** It requires `CONFIRM_APPLY=<short hostname>` in the
environment, because an apply run on a 1.x tier would `AttributeError` on the
missing constant the first time it needed to create an `Organizations` row.
Apply only where the fix has shipped.

Pinned by `test_org_affiliation_dry_pass_script.py`, which stubs `docker` and
asserts the invocation — read-only mount, absolute mount source (a relative
`-v` source is a *named volume*, which would silently mount an empty volume
over the module), and that every preflight failure runs nothing at all.

## person_refresh dead-letter treadmill (`ix_job_queue_dead_letter_resource`)

beta-3 held two dead-lettered `person_refresh` jobs on 2026-09-02 — same
person, same error, both 5/5 attempts:

```
RuntimeError('update_fabric_person() incomplete refresh steps: update_people_roles')
```

COmanage returned 18 `CoPersonRoles` for that person; 17 resolved and one
carried `CouId: null`. That is a **CO-level membership, not a COU-backed
role**, so `import_comanage_group` took a 404 on `cous/None.json` and
`update_people_roles` reported a failed step — an *unsatisfiable* one, which
no retry can fix.

Two defects made it permanent:

1. `update_people_roles` treated a COU-less role as a failure at all. FABRIC
   mirrors only COU-backed roles, so there is nothing to resolve. It is now
   skipped; a genuine `co_cou_id` that cannot be imported still fails, because
   *that* one is transient and worth the retry.
2. Strict refresh raises **before** `fab_person.updated` is stamped, and
   `uq_job_queue_singleton` is partial on `('queued','claimed')`. So the
   person stayed permanently stale, every login enqueued a fresh job, and each
   job burned five attempts into `dead_letter` — one dead letter per login
   burst, scaling with *login volume* rather than with the number of broken
   people. `enqueue_person_refresh` now consults
   `job_queue_ops.recent_dead_letter` first and skips while a dead letter for
   that person is inside `CORE_API_PERSON_REFRESH_DEAD_LETTER_COOLDOWN_SECONDS`
   (default 3600; `0` restores the old behavior). The `dead_letter` row is
   never touched — it stays the operator's signal.

Fix 2 is deliberately cause-agnostic: any persistently-failing refresh
(COmanage unreachable for a day, say) produces the same treadmill.

**This is a cutover concern, not a beta-3 quirk.** `uis` logs the identical
condition — 7 × `unable to locate co_cou_id None` in 36h — with zero
consequence, because 1.x's `update_fabric_person` discards every substep
return value (no `failed_steps`, no `fail_on_partial`). Production already
carries this state; it is invisible only because 1.x swallows it.

### Apply

```bash
# 1. copy the reference migration in
cp server/versions/v1_10_0_to_v2_0_0/job_queue_dead_letter_index_alembic.py migrations/versions/

# 2. set down_revision to the current head, then upgrade
flask db current
$EDITOR migrations/versions/job_queue_dead_letter_index_alembic.py   # down_revision = '<current head>'
flask db upgrade

# 3. rebuild + recreate the app containers (server/ is baked into the image,
#    not bind-mounted, so a git pull alone changes nothing)
```

The index is additive: no constraint, no row rewrite. It does take a brief
ACCESS EXCLUSIVE lock — swap in `CREATE INDEX CONCURRENTLY` (outside a
transaction) if a tier's `job_queue` is large enough for that to matter.

`CORE_API_PERSON_REFRESH_DEAD_LETTER_COOLDOWN_SECONDS` has a code default, so
adding it to `.env` is optional; set it only to override.

### Verifying the fix on a tier

The honest end-to-end check is to retry one dead-lettered job and watch it
succeed, because a retry runs the *same* refresh body that failed:

```bash
# read the dead letters first
psql -c "select uuid, attempts, last_error_json from job_queue where status = 'dead_letter'"
# then, per W2: POST /admin/jobs/{uuid}/retry  (facility-operator bearer token)
```

`admin_retry_job` resets `attempts` to 0, so before the fix this re-dead-letters
after five more attempts; after it, the job succeeds and the person's `updated`
stamp finally advances. Note the refresh body also runs
`verify_token_holder_membership` (which can delete a registry role and emit
mail) and `set_jupyterhub_role` — check the person's token-holder rows first if
that matters on the tier you are on.
