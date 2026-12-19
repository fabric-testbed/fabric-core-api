# Versions

Version changelog and migration information

## Table of Contents

- [v2.0.0-beta.3](#v200-beta3) - released TBD (admin jobs list status, served OpenAPI servers list)
- [v2.0.0-beta.2](#v200-beta2) - released 12/17/2026 (service-token migration, server side)
- [v2.0.0-beta.1](#v200-beta1) - released 12/14/2026 (first public 2.x pre-release)
- [v1.11.8](#v1118) - released TBD (last 1.x release)
- [v1.11.7](#v1117) - released TBD
- [v1.11.6](#v1116) - released TBD
- [v1.11.5](#v1115) - released TBD
- [v1.11.4](#v1114) - released TBD
- [v1.11.3](#v1113) - released TBD
- [v1.11.2](#v1112) - released TBD
- [v1.11.1](#v1111) - released TBD
- [v1.11.0](#v1110) - released 07/24/2026
- [v1.6.1](#v161) - released TBD
- [v1.6.0](#v160) - released 09/21/2023
- [v1.5.2](#v152) - released 09/06/2023
- [v1.4.2](#v142) - released 03/16/2023
- [v1.4.1](#v141) - released 02/07/2023
- [v1.4.0](#v140) - released 01/23/2023
- [v1.3.0](#v130) - released 08/29/2022

### <a name="v200-beta3"></a>v2.0.0-beta.3

Deployed on: TBD

Third 2.x pre-release: two fixes found in the Swagger UI of v2.0.0-beta.2. **Schema change: no** - no migration is required.

**Caller-visible changes from v2.0.0-beta.2**

- admin jobs: `GET /admin/jobs` returns `"status": 200` in its response envelope (before: `"status": null`). The rest of the body is unchanged, and `GET /admin/jobs/{uuid}` and `GET /admin/worker/health` already returned it.
- OpenAPI document: the served `/openapi.json` and `/openapi.yaml` list `servers: [{"url": "/"}]` (before: an empty URL, which Swagger UI showed as an empty "Servers" list). Both name the same origin, so requests built from the document go to the same URLs as before.

**Deploy**

- Rebuild the image and recreate the Connexion, FastAPI and worker containers. No migration, no seeding, no nginx configuration change.
- Rollback is the previous image.

### <a name="v200-beta2"></a>v2.0.0-beta.2

Deployed on: 12/18/2026

Second 2.x pre-release: the server side of the service-token migration (W1d). Every service that calls Core API can now hold its own managed token, the bastion key endpoint included. **Schema change: no** - no migration is required. The static environment tokens and the `?secret=` query parameter are still accepted; both are deprecated and are removed in a later release. The guide for API consumers is [`docs/service-tokens.md`](../../docs/service-tokens.md).

**Caller-visible changes from v2.0.0-beta.1**

- bastion: `GET /bastionkeys` accepts a managed `bastion`-class token as `Authorization: Bearer fabt_...`, beside the legacy `?secret=`. A request that presents a `fabt_` credential is decided on that credential alone: it is never compared to `SSH_KEY_SECRET` and never falls through to `?secret=`. A `bastion` token authenticates no other operation. The spec gains a `BastionBearer` scheme, and `BastionSecret` is deprecated.
- bastion: a request to `/bastionkeys` with no credential at all returns `401` (before: `400`, missing query parameter `secret`). `since_date` is still required and still a `400` when absent.
- bastion and token operations: malformed requests that reached a `500` before authentication return `401`: a `Content-Type: application/json` on `GET /bastionkeys`, a non-ASCII `?secret=`, and a non-ASCII bearer on a token operation (both stacks).
- service tokens: `POST /admin/service-tokens` returns `400`, naming each value, when `allowed_operations` holds an unknown operationId or one outside what the token class is granted in `auth_policy.yaml`. A `bastion` token takes only `["bastionkeys_get"]`, or no list. Before, a typo minted a token that failed on every call.
- service tokens: `POST /admin/service-tokens/{uuid}/rotate` accepts an optional JSON body `{"expires_on": ...}`, so a token can be renewed. Without a body it behaves as before (new credential, expiry unchanged). A body that is not JSON returns `415` and a JSON body that is not an object returns `400`; neither replaces the credential.
- service tokens: `expires_on`, on create and on rotate, must be a strict RFC 3339 date-time with an offset, in the future and at most 730 days ahead. It is stored in UTC.
- health: `GET /admin/worker/health` reports `service_tokens.expiring_within_30_days` and `expiring_within_60_days` (the second includes the first), on the database clock.

**Logging and configuration**

- One audit line per accepted bastion request, never with the credential: `AUTHN bastion accepted: transport=managed uuid=<token uuid>` or `transport=query`. Rejections log the reason only.
- Connexion's request loggers, which write the full URL (query string included), are set to `CRITICAL` explicitly. They were silent before only through import order.
- `vouch/config.yml.template` defaults `logLevel` to `info`. At `debug` Vouch writes the request headers it validates, bearer tokens included, to its log.
- `docker-compose.yml.template` pins `nginx:1.31.11` (CVE-2026-141132, `ngx_http_core_module`).
- `env.template`: the environment tokens and `SSH_KEY_SECRET` must be ASCII. A non-ASCII token sent as a bearer never matches (401).

**Deploy**

- Rebuild the image and recreate the Connexion, FastAPI and worker containers. No migration, no seeding, no nginx configuration change for the token work.
- Check a tier's own copies against the templates: `vouch/config.yml` should have `logLevel: info` (restart Vouch if it changes), and the compose file should pin `nginx:1.31.11` (pull, then recreate nginx; a reload keeps the old binary).
- A managed token's requests count in the per-token rate-limit zone, which environment-token requests never entered. Compare a consumer's peak request rate with that zone before it switches (`docs/rate-limiting.md`).
- Rollback is the previous image. Tokens minted on this release keep working on v2.0.0-beta.1, except a `bastion` token, which only this release accepts.

### <a name="v200-beta1"></a>v2.0.0-beta.1

Deployed on: 12/14/2026 (FABRIC's test tiers). FABRIC's production deployment skipped this release and took v2.0.0-beta.2.

First public pre-release of the 2.x line, and the first public release since v1.11.8. It contains every 1.11.x fix through v1.11.8. **Schema change: yes.** Upgrading from 1.11.x requires the reference migrations in [`v1_10_0_to_v2_0_0/`](./v1_10_0_to_v2_0_0/README.md) and the seeding order in the top-level README ("Upgrading from 1.11.x"). 1.11.x is end of life. `2.0.0` will be tagged once every route has moved to FastAPI and Connexion is retired. Until then, further caller-visible changes are expected (see "Still to come").

**Runtime**

- A `worker` service runs all periodic and background work: task catalog (`task_definitions`) with run history, a job queue with leases and a dead-letter queue, email through a `domain_events` → `email_outbox` pipeline, and COmanage sagas. The worker elects a leader with a Postgres advisory lock, so running more than one replica is safe. Request handlers no longer send email or start background threads.
- A `fastapi-server` service runs from the same image. Nginx sends each method and path to it or to Connexion through the `$fastapi_route` map. Route groups move one at a time, with parity checks against the Connexion responses.

**Caller-visible changes from 1.11.x**

- auth: eight operations that used to accept a request without credentials now require a cookie or a bearer token (401). Quotas authorization failures now return 403 instead of 401.
- auth: on cookie-only (`@login_required`) operations, an `Authorization` header no longer replaces the identity in the Vouch session cookie.
- auth: managed service tokens (`/admin/service-tokens`): hashed, scoped, rotatable and revocable. The static environment tokens are still accepted. They are deprecated and will be removed before `2.0.0`.
- CORS: origins are checked against an allowlist in both Nginx and the app. The session cookie is `Secure`.
- `/start` is removed (404). The background thread it started is replaced by the worker.
- reads: `GET /people/{uuid}` and `GET /projects/{uuid}` no longer write or call COmanage. Person refresh runs as a worker job, and project expiry and retirement run as a periodic task, so a project can stay nominally active for up to one task cadence after it expires. `check-cookie` and `whoami` still create the person record at first login.
- status codes: duplicate conflicts return `409` (before: `400`, or a `500` on a race), for example sshkeys, storage and quotas duplicates. A PATCH on a project that has an operation in flight returns `423` before any field is applied.
- writes: project create and quotas mutations accept `Prefer: respond-async` and then return `202` with an operation URL (`/admin/operations/{uuid}`). Without the header they keep the synchronous `200`/`201`. Quotas mutations accept an `Idempotency-Key`.
- admin APIs (facility operators): `/admin/tasks`, `/admin/task-runs`, `/admin/jobs`, `/admin/operations`, `/admin/email/outbox`, `/admin/email/templates`, `/admin/service-tokens`, `/admin/worker/health`.
- sshkeys: hardened validation of uploaded public keys (W18).

**Still to come before `2.0.0`:** the remaining route groups move to FastAPI (projects last); HEAD/OPTIONS move to FastAPI; the spec becomes generated from code instead of `swagger.yaml`; the bastion secret moves from the query string to a header; the static environment tokens are removed, each with a 90-day window. Connexion, uWSGI and the generated server stub are then retired.

**W19 - ML-DSA stage 0** (fabric-core-api-dev#375). Lets Credential Manager publish a post-quantum key in `/credmgr/certs` with no effect on Core API. It does not verify ML-DSA tokens (that is W15 as enlarged by #376).

- fix: both PSK fetchers (`response_code/auth_cache_utils.py`, `fabric_api/security/auth_cache.py`) store the first `kty == "RSA"` key in `/certs` instead of the first listed key. The stored row is unchanged: one RSA JWK. A key set with no RSA key fails the fetch and leaves the stored key as it was.
- config: nginx `large_client_header_buffers 4 32k` (http level, so every server block) and uvicorn `--h11-max-incomplete-event-size 32768`. Before, nginx refused a header line over 8 KB with a 400; that was true of the template and of tiers whose `default.conf` lacks the directive, not of uis (hand-edited, already `4 64k`). The effective ceiling is 32 KB for the whole header block (uWSGI `buffer-size` and h11 cap it, `X-Vouch-*` headers included), so a token can use 32 KB minus the other headers. uWSGI was already at 32768.
- Deploy: nginx needs a reload (`nginx -s reload`), not a restart; the FastAPI container must be recreated to take the uvicorn flag. Tier confs are hand-edited: alpha-6 and beta-3 add the 32k line (check first whether it is already set; a duplicate fails `nginx -t`); uis keeps its `4 64k` and gets no added line. Check with a 12 KB `Authorization` header through nginx on a legacy and a FastAPI path (the application's 401); this also covers vouch's `auth_request /validate` hop. Rollback is the previous image and a reload; the cache row is the same shape either way.
- Operator items: before closing #375, measure the largest real token on production (it gates Credential Manager changing `jwt-algorithm`, not this deploy); when deployed on every tier, comment on system-service-utils#44.

### <a name="v1118"></a>v1.11.8

Deployed on: TBD

Security patch release. No schema change - no migration is required.

- security: fabric-fss-utils 1.6.2 -> 1.7.0, which drops its authlib dependency. authlib 1.7.1 carried 1 critical, 3 high, 4 medium and 1 low advisories (JWS/JWT signature validation, algorithm confusion, an empty HMAC key, and OAuth/OIDC grant checks); this API never imported authlib - it came in only through fss-utils, whose `sshkey.FABRICSSHKey` is all the API uses and is unchanged (same name, fingerprint and length for RSA and ECDSA keys under both versions).
- security: joserfc 1.7.3 -> 1.8.0 (unbounded JWE recipients and a compact JWS size-guard allocation; it came in through authlib).
- security: Mako 1.3.12 -> 1.4.3 (a Windows-only TemplateLookup path traversal; not reachable on the Linux images).
- Werkzeug 2.2.3 stays: its open advisory (`safe_join` and Windows device names) is Windows-only, and Werkzeug moves with Flask.

### <a name="v1117"></a>v1.11.7

Deployed on: TBD

Security patch release. No schema change - no migration is required.

- fix: fabric-comanage-api 0.2.0 -> 0.4.0. 0.2.0 retried POST on 429/5xx, so a COU or role create that landed in COmanage but answered 5xx could be replayed into a duplicate. 0.3.0 stops retrying POST; reads, PUT and DELETE keep their retries. The `*_edit` helpers now treat only `None` as "keep the existing value"; the one caller already passes `None` for empty fields. The client now requires Python 3.11 or later (the image runs 3.12).
- security: certifi 2026.10.19 -> 2026.10.23. PYSEC-2026-4320 (the `emSign ECC Root CA - G3` chain, whose intermediates had compromised keys) was already cleared by 2026.10.19; this matches the COmanage client's own `certifi>=2026.10.18` floor.

**Behaviour change.** A COmanage create that meets a 429 or 5xx now fails on the first request instead of after about 7 seconds of retries. `create_comanage_role` and `create_comanage_group` return False, as they already did for any other failure.

### <a name="v1116"></a>v1.11.6

Deployed on: TBD

Security patch release. No schema change - no migration is required.

- security: PyJWT 2.13.0 -> 2.15.1 and urllib3 2.7.0 -> 2.8.0, clearing 16 advisories (PyJWT: one critical, five high; urllib3: two high). `pyproject.toml` now requires `PyJWT>=2.15.0`, the first release that clears all of them, so a future relock cannot quietly go back. urllib3 arrives only through `requests`; its one breaking change (HTTPS-proxy TLS settings) does not apply, because the service uses no proxies.
- fix: a revoked Credential Manager token could still be used (CVE-2026-102269). The revocation check looks up the sha256 of the token string exactly as presented. PyJWT 2.13 also verified signatures whose last base64url character had altered unused bits, and 2.15.1 deliberately verifies a signature with trailing `=` padding again. Either re-encoding still verified but hashed differently, so it was not found in the revocation list. `decorators.is_token_revoked` now treats any token that is not three unpadded base64url segments as revoked, before the lookup. The Credential Manager issues tokens through PyJWT's encoder, which never pads, so legitimate tokens are unaffected. The altered-bits variant still matches that pattern; the `PyJWT>=2.15.0` floor is what rejects it.

**Client-visible change.** A bearer token sent with `=` padding or surrounding whitespace is now rejected with a 401. No Credential Manager token has that shape.

### <a name="v1115"></a>v1.11.5

Deployed on: TBD

Data-correctness patch release. No schema change - no migration is required.

- fix: an organization affiliation is now resolved even when the identity provider sends no `eduPersonAffiliation`. Storing the OrgIdentity was conditional on that attribute, so when it was absent the organization *name* was discarded along with it and `people.org_affiliation` was left NULL. `journey_tracker_utils`, `people_uuid_get` and `core_api_metrics` read affiliation only through that foreign key, so those people render as `null` / `'Unknown'`. `organizations.affiliation` is NOT NULL, so every write now falls back to `UNSPECIFIED_ORG_AFFILIATION` (`'unspecified'`) rather than skipping the row. Affects `comanage_utils.update_org_affiliation`, `update_organizations` and `update_user_org_affiliations`, and `load_organizations` in both `db_load` and `db_verify`.

**Scale, measured on production.** 617 of 3,289 people (19%) carried a NULL `org_affiliation` on 2026-09-01, and the count was still climbing - the same walk read 613 of 3,285 one day earlier, so every affected new enrollment was landing NULL. This release stops the population growing; it does not repair the people already affected.

**The existing backlog needs a one-shot repair.** The ordinary heal is login-driven, so dormant accounts never recover on their own. `swagger_server.database.utils.repair_org_affiliation` walks the whole NULL population once and is idempotent. It is not shipped in the image - it is mounted read-only into a throwaway container by `scripts/org-affiliation-dry-pass.sh` on the `v2-develop` branch, which never touches the serving stack. Dry passes against both 1.x tiers on 2026-09-01 resolved every affected person with nothing unresolved. Run the repair only after this release is deployed: `--apply` needs `UNSPECIFIED_ORG_AFFILIATION`, which does not exist on 1.11.4, and the script guards against exactly that.

### <a name="v1114"></a>v1.11.4

Deployed on: TBD

Reliability patch release. No schema change — no migration or backfill is required.

- fix: SSH key expiry notifications are scheduled by the uWSGI master process instead of a thread inside a worker. `GET /start` launched a `threading.Thread` in whichever of the eight workers served the request; `core-api.ini` sets `max-requests = 5000`, so uWSGI recycled that worker and destroyed the thread with it — silently, with no error and no restart — while `task_timeout_tracker.value` still read `running`, which made a later `GET /start` answer "Task Monitor Already Running" and refuse to launch a replacement. The task then stayed dead until someone noticed and reset the row by hand. Found on all three tiers in August 2026: production had run the check once in four days across 22 worker respawns, alpha-6 had been dead for 16 days, and beta-3 for 7. The master process is never recycled by `max-requests`, so the schedule cannot be lost this way.
- removed: `GET /start`. It existed only to launch that thread, it was never in the OpenAPI spec, and the operation count is unchanged. It was also an unauthenticated public route that triggered a mail run on its first call. Access logs across all three tiers show no legitimate caller — only internet scanners probing `/start.action`. To run the check by hand inside the container: `python -c "from swagger_server.__main__ import app; from swagger_server.response_code.task_monitor import check_sshkey_expiry_and_email; check_sshkey_expiry_and_email(app)"`.
- fix: a 400 response now says which field failed validation and why. `flask_bad_request` formatted the exception itself, and Connexion's `BadRequestProblem` carries its message on `.detail` while stringifying to an empty string, so every body-validation rejection arrived as the bare prefix `Validation error or other malformed request type:` in both the body and the `X-Error` header. Measured cost: `broker.fabric-testbed.net` sent 3,602 `PUT /quotas/{uuid}` requests to production and received 3,602 400s with no indication of the cause, while `quota_used` stayed 0 across 5,678 rows. The detail is collapsed to one line and capped at 200 characters because `cors_400` copies it into `X-Error`, where a newline invalidates the response.
- config: `SKE_CRON_HOUR` (default `6`) and `SKE_CRON_MINUTE` (default `0`) set the daily fire time, in the container's timezone, using uWSGI cron semantics where `-1` is a wildcard. Both are optional — existing `.env` files need no change. `SKE_TIMEOUT_IN_SECONDS` no longer sets the cadence; half its value is now the debounce that keeps a second fire in the same day from re-sending notifications.

**Operational change.** The post-deploy step of resetting `task_timeout_tracker` and calling `GET /start` is obsolete and must be dropped from the runbook — nothing needs to be started by hand after a redeploy. Verify instead that the container logs the scheduled run at `SKE_CRON_HOUR` and that `last_updated` on the `ssh_key_expiry` row advances. There is no scheduler outside uWSGI, so a local `flask run` never sends expiry mail.

**Client-visible wire change.** The `details` field and `X-Error` header of a 400 now carry the validation message instead of an empty string. Callers matching on the exact prefix string are unaffected; the prefix is unchanged.

### <a name="v1113"></a>v1.11.3

Deployed on: TBD

Security patch release. No schema change — no migration or backfill is required.

- security: the `/storage` write operations (`POST /storage`, `PATCH /storage/{uuid}`, `DELETE /storage/{uuid}`) no longer substitute an identity. Each operation used to promote any caller whose identity resolved to no local person to the first active facility operator, after which the facility-operator check passed and the write proceeded. A `readonly` bearer token, a `services` bearer token, or any authenticated user whose `sub` is not in the local people table could create, modify, and delete persistent volumes. Those callers now receive 403.
- security: `GET /storage` and `GET /storage/{uuid}` keep the existing global-read behavior only for the named `readonly` and `services` service tokens. An authenticated human whose `sub` is unknown locally now receives 403 instead of being promoted to facility-operator visibility over all storage.
- security: an unset or blank static service-token environment variable (`ANSIBLE_AUTHORIZATION_TOKEN`, `READONLY_AUTHORIZATION_TOKEN`, `SERVICES_AUTHORIZATION_TOKEN`) no longer matches any caller. `os.getenv()` returns `None` for an unset variable and the comparison stringified it to `'None'`, so a caller sending the literal token `None` matched the ansible branch and resolved to a real facility operator. The comparison now runs only when the variable is configured.
- internal: static service tokens are resolved before JWT handling, so they no longer touch the PSK/JWKS lookup or the credential-manager fetch. The ansible integration continues to resolve to a real facility operator via `first_valid_facility_operator()`.

**Client-visible wire change.** Callers that relied on the removed identity substitution now receive 403 — `readonly`/`services` tokens and unknown-`sub` users on `/storage` writes, and unknown-`sub` human callers on `/storage` reads. The named `readonly`/`services` service tokens retain their existing `/storage` read access.

### <a name="v1112"></a>v1.11.2

Deployed on: TBD

Dependency security release. No schema change — no migration or backfill is required.

- security: bump `cryptography` 48.0.1 → 50.0.0 for CVE-2026-69247 (Bleichenbacher-oracle hardening in PKCS7 decryption). This API reaches `cryptography` only transitively — via `authlib`, `joserfc`, and `fabric-fss-utils` — and none of those touch the affected PKCS7 path, so exposure was nil; the bump clears the shipped vulnerable code and the Dependabot alert. Verified against the JWT (RS256/HS256) and SSH key generation (ecdsa/rsa) paths. (#178)
- config: `env.template` § 5 now documents the `SKE_*` trio (`SKE_DESCRIPTION`, `SKE_NAME`, `SKE_TIMEOUT_IN_SECONDS`). Without them, `init_task_tracker.py` fails to seed the `ssh_key_expiry` tracker row on fresh installs and `GET /start` errors instead of launching the SSH key expiry notification monitor. Existing deployments carrying a populated `.env` should add the trio by hand. (#180)

### <a name="v1111"></a>v1.11.1

Deployed on: TBD

Security patch release. No schema change — no migration or backfill is required.

- security: `GET /projects/{uuid}` no longer discloses private projects to unauthenticated callers. The anonymous branch had no `is_public` check while the authenticated non-member branch already returned 403 for the same condition, so an anonymous caller received strictly more of a private project (name, description, communities, project_funding, fabric_matrix, project_type) than a signed-in non-member. The guard mirrors that branch. `GET /projects` was already safe.
- security: 500 responses no longer echo exception text. Both the body `details` field and the `X-Error` header now return the constant `An internal server error occurred.` — SQLAlchemy/driver strings could carry SQL, bound parameters, and control characters. Diagnostics are not lost; they moved to the server log.
- `GET /announcements` rejects NUL bytes in `search` at the spec layer (`pattern: '^[^\x00]*$'`), returning 400 instead of reaching the driver and producing a 500.
- repository: releases are now mirrored to the public [fabric-testbed/fabric-core-api](https://github.com/fabric-testbed/fabric-core-api) — see `.publish-include` for what ships.

**Client-visible wire change.** Any consumer or operator tooling that parsed `Oops! something went wrong with X(): <exc>` out of a 500 body or the `X-Error` header now receives a constant instead. This affects every 500 the API can emit (93 `cors_500` call sites), so troubleshooting that relied on reading the exception off the wire now needs the server log.

### <a name="v1110"></a>v1.11.0

Deployed on: TBD

- new `infrastructure` project type (`EnumProjectTypes.infrastructure = 7`) across spec, models, and authorization
- `infrastructure`/`maintenance`/`service`/`industry` are facility-operator-only on both `POST /projects` and `PATCH /projects/{uuid}`
- `POST /projects` now persists the requested `project_type` (omitted still defaults to `research`)
- bug fix: `PATCH /projects/{uuid}` omitting `project_type` no longer silently resets the project's type to `research`
- active `infrastructure` projects qualify users for JupyterHub access (only `service` remains excluded)
- database: apply `v1_10_0_to_v1_11_0/project_types_alembic.py` (`ALTER TYPE enumprojecttypes ADD VALUE IF NOT EXISTS 'infrastructure'`) before or with the code rollout — see [v1_10_0_to_v1_11_0/README.md](./v1_10_0_to_v1_11_0/README.md)

### <a name="v161"></a>v1.6.1

Deployed on: TBD

### <a name="v160"></a>v1.6.0

Deployed on: 09/21/2023

- long lived tokens model updates and endpoints
- check cookie user validation endpoint
- reframe user model to not rely on `email` claim alone, but also function using `sub` claim when email not provided
- export and reload scripts
- add `exact_match` parameter to `/people` and `/projects` searches (default is False)
- misc bug fixes

### <a name="v152"></a>v1.5.2

Deployed on: 09/06/2023

- if `email` is found as a claim, use it
- if `email` is not found, pull in user `sub` claim and interrogate COmanage API for CoPerson by Identifier until either an email is found, or account creation fails 
- if an email is not found in COmanage (which should never be the case) an account cannot be created for the user - individual consultation at that time (lets hope we don’t see this)

### <a name="v150"></a>v1.5.0

Deployed on: 08/17/2023

### <a name="v142"></a>v1.4.2

Deployed on: 03/16/2023

- Add site storage endpoints:
  - [/storage]() - GET, POST
  - [/storage/sites]() - GET
  - [/storage/{uuid}]() - GET, PATCH, DELETE
- Add `is_locked` and `expires_on` to FabricProjects model
- Add [/projects/{uuid}/expires-on]() API endpoint
- Add more robust DB export and restore scripts
- [migration details](./v1.4.1-to-v1.4.2/README.md)

### <a name="v141"></a>v1.4.1

Deployed on: 02/07/2023

- Hotfix for bastion response that are missing `bastion_login` attribute
- No change to database

### <a name="v140"></a>v1.4.0

Deployed on: 01/23/2023

- No change to database

### <a name="v130"></a>v1.3.0

Deployed on: 08/29/2022

- Initial deployment of fabric-core-api
- [migration details](./pr-uis-to-v1.3.0/README.md)
