# FABRIC Core API

A Python REST API providing core services for the [FABRIC Testbed](https://fabric-testbed.net):

- **User Information Service (UIS)** — user identities, profiles, SSH keys
- **Project Registry (PR)** — projects, members, owners, creators, storage allocations

Backed by PostgreSQL and federated with [COmanage Registry](https://www.cilogon.org/comanage) for identity and authorization.

> **2.x is a migration in progress.** The API is moving from [Connexion](https://connexion.readthedocs.io/) (OpenAPI 3.0.0 on Flask/uWSGI) to [FastAPI](https://fastapi.tiangolo.com/), one route group at a time. Both apps run from the same image behind Nginx, which sends each method and path to one of them. Callers see one API either way. A separate worker service runs all background and periodic work. Pre-release versions (`2.0.0-beta.N`) are what FABRIC runs in production. `2.0.0` will be tagged when every route has moved and Connexion is retired. The 1.11.x line receives no further releases. See [`server/versions/README.md`](./server/versions/README.md) for the changelog and [SECURITY.md](./SECURITY.md) to report a vulnerability.

> **DISCLAIMER:** This code may not be up-to-date with the latest package or security advisories. The review/update cadence is driven by the FABRIC project lifecycle and not actively maintained outside that scope. **Use at your own risk.**

---

## Table of Contents

- [Architecture](#architecture)
- [Repository Layout](#repository-layout)
- [Quick Start (Local Docker Compose)](#quick-start)
- [Configuration](#configuration)
- [Running Modes](#running-modes)
  - [All-in-Docker (recommended for local)](#mode-docker)
  - [Local Flask + Docker Postgres (development)](#mode-local)
- [Database Lifecycle](#database-lifecycle)
- [Testing](#testing)
- [Upgrading from 1.11.x](#upgrading)
- [Production Deployment](#production-deployment)
- [API Documentation](#api-docs)
- [References](#references)

---

## <a name="architecture"></a>Architecture

```
                    ┌──────────────────────────────────────────────┐
                    │                  Browser                     │
                    │           https://127.0.0.1:8443             │
                    └───────────────────┬──────────────────────────┘
                                        │ TLS
                    ┌───────────────────▼──────────────────────────┐
                    │  Nginx                  (TLS, CORS, auth)    │
                    │  - auth_request /validate ──► Vouch          │
                    │  - 401 ──► /login (CILogon OIDC)             │
                    │  - $fastapi_route map ──► FastAPI or Flask   │
                    └────────┬─────────────────────────┬───────────┘
                             │                         │
                  ┌──────────▼────────┐    ┌───────────▼──────────────────────┐
                  │    Vouch Proxy    │    │  flask-server     fastapi-server │
                  │  OIDC client      │    │  Connexion on     FastAPI on     │
                  │  Issues JWT in    │    │  uWSGI :6000      uvicorn :6000  │
                  │  session cookie   │    └───────────┬──────────────────────┘
                  └──────────┬────────┘                │
                             │                         │
                  ┌──────────▼─────────┐    ┌──────────▼──────────┐    ┌──────────────────┐
                  │     CILogon        │    │     PostgreSQL      │◄───┤      worker      │
                  │     (OIDC IdP)     │    │   ── port 5432 ──   │    │ periodic tasks,  │
                  └────────────────────┘    └─────────────────────┘    │ job queue, email │
                                                       │               │ outbox, sagas    │
                                            ┌──────────▼──────────┐    └──────────────────┘
                                            │  COmanage Registry  │
                                            │  (synced via API)   │
                                            └─────────────────────┘
```

**Request flow:** Browser → Nginx (TLS, CORS) → `auth_request` to Vouch → on success, Nginx forwards to one of the two app containers. The method-aware `$fastapi_route` map in `nginx/default.conf` decides which. Routes not in the map go to Connexion. Connexion routes by `operationId` from `swagger.yaml` to `controllers/`, which delegate to `response_code/` business logic. FastAPI routers live in `server/fabric_api/` and reuse the same models and policy. Both read and write Postgres and call out to COmanage as needed. Request handlers never send email or run background work. They record a domain event or enqueue a job in the same transaction, and the **worker** handles it. The worker uses a Postgres advisory lock to elect a leader, so running more than one replica is safe.

Code organization is laid out in [Repository Layout](#repository-layout) below; per-endpoint behavior, status codes, and auth requirements are documented under [`docs/`](./docs/README.md). The OpenAPI spec at [`server/swagger_server/swagger/swagger.yaml`](./server/swagger_server/swagger/swagger.yaml) is the source of truth for routing — every endpoint binds to a controller by `operationId`.

---

## <a name="repository-layout"></a>Repository Layout

```
fabric-core-api/
├── server/fabric_api/            # FastAPI application (routers, auth deps)
├── server/swagger_server/        # Connexion application + shared models/logic
│   ├── swagger/swagger.yaml      #   OpenAPI 3.0.0 spec (source of truth)
│   ├── auth_policy.yaml          #   Per-operation auth policy (generates spec security)
│   ├── controllers/              #   Thin routing layer
│   ├── response_code/            #   Business logic
│   ├── database/models/          #   SQLAlchemy ORM models
│   └── backup/                   #   DB backup, restore, version updates
├── server/versions/              # Changelog + per-version migration helpers (e.g. v1.10 → v2.0)
├── migrations/                   # Alembic migration history (generated)
├── nginx/default.conf.template   # Nginx reverse-proxy config
├── vouch/config.yml.template     # Vouch (OIDC) config
├── docker-compose.yml.template   # Compose stack (6 services)
├── env.template                  # Environment variables
├── pyproject.toml                # Project manifest + runtime deps (uv)
├── uv.lock                       # Locked dependency graph (uv — committed)
├── .python-version               # Pinned Python interpreter (3.12)
├── Dockerfile                    # uv-based image build
├── ssl/                          # Self-signed dev certs (DO NOT USE IN PROD)
├── docs/                         # Endpoint-level docs
└── full-backup.sh / full-restore.sh   # VM-to-VM migration helpers
```

---

## <a name="quick-start"></a>Quick Start (Local Docker Compose)

The four `*.template` files in this repository are pre-configured for local development at **https://127.0.0.1:8443**. Copy them into place, fill in secrets, and bring the stack up.

### Prerequisites

- Docker (24+) and Docker Compose v2
- A registered OIDC client at [CILogon](https://www.cilogon.org/oidc) with redirect URI `https://127.0.0.1:8443/auth`
- Access credentials for a **COmanage Registry** API user (can be a sandbox/dev registry)
- (Optional) [uv](https://docs.astral.sh/uv/) if you also want to run Flask outside Docker — uv installs the pinned Python 3.12 interpreter and venv for you (`curl -LsSf https://astral.sh/uv/install.sh | sh`)

### Setup

```console
# 1. Render config files from templates
cp env.template .env
cp docker-compose.yml.template docker-compose.yml
cp nginx/default.conf.template nginx/default.conf
cp vouch/config.yml.template vouch/config.yml

# 2. Edit each file — search for `CHANGE-ME` markers in env.template,
#    set vouch_oidc_client_id / vouch_oidc_client_secret in vouch/config.yml,
#    and double-check the upstream proxy_pass in nginx/default.conf

# 3. Source the environment so Compose can interpolate variables
source .env

# 4. Pull the third-party images, build the app image, bring everything up
docker compose pull --ignore-buildable
docker compose up -d --build

# 5. Initialize / migrate the database (one-time)
docker compose exec flask-server python -m flask db upgrade

# 6. Seed initial people, projects, and roles from COmanage
docker compose exec flask-server python -m server.swagger_server.database.db_load

# 7. Seed the worker's task catalog and the email templates, then restart the
#    worker: the leader reads task_definitions only when it takes leadership
docker compose exec flask-server python -m server.swagger_server.database.utils.init_task_tracker
docker compose exec flask-server python -m server.swagger_server.database.utils.init_email_templates
docker compose restart worker
```

The API is now reachable at **https://127.0.0.1:8443** (you'll need to accept the self-signed certificate on first visit).

Tail logs with `docker compose logs -f flask-server fastapi-server worker`.

---

## <a name="configuration"></a>Configuration

Four template files drive the deployment. All four are committed; the rendered (uncommitted) copies live alongside them.

| Template | Rendered to | Purpose |
|---|---|---|
| `env.template` | `.env` | All environment variables (Postgres, COmanage, Vouch, SSH, SMTP, …) |
| `docker-compose.yml.template` | `docker-compose.yml` | Compose stack: flask-server, database, nginx, vouch-proxy |
| `nginx/default.conf.template` | `nginx/default.conf` | TLS termination, CORS, `auth_request`, upstream `proxy_pass` |
| `vouch/config.yml.template` | `vouch/config.yml` | Vouch Proxy: OIDC client + cookie + JWT |

### `env.template` layout

`env.template` is the master configuration document. It opens with a banner header and a table of contents, then groups every variable into one of **eleven numbered sections**. Each section starts with a `# ----` rule and a comment block describing what each variable in the section controls.

```
# =============================================================================
# Core API environment configuration
# -----------------------------------------------------------------------------
# Copy this file to `.env`, fill in real values, then `source .env` before
# running the server (or before `docker compose up` — Compose reads it as well).
#
# Sections:
#   1.  Core API server
#   2.  Postgres database
#   3.  Authentication (Vouch / Nginx CORS)
#   4.  COmanage Registry (API + COU mappings)
#   5.  Background tasks (timeout intervals)
#   6.  SSH key management
#   7.  SMTP (outbound email)
#   8.  Projects (lifecycle)
#   9.  External FABRIC services
#   10. Service-account auth tokens
#   11. Runtime (Python / Flask)
# =============================================================================
```

| § | Section | Variables (selected) |
|---|---|---|
| 1 | Core API server | `CORE_API_DEPLOYMENT_TIER`, `CORE_API_SERVER_URL`, `CORE_API_DEFAULT_LIMIT`, `MAX_ACTIVE_CAROUSEL_ITEMS` |
| 2 | Postgres database | `POSTGRES_SERVER` (LOCAL/DOCKER toggle), `POSTGRES_PASSWORD`, `PGDATA`, `PGDATA_HOST` |
| 3 | Authentication | `VOUCH_COOKIE_NAME`, `VOUCH_JWT_SECRET`, `NGINX_ACCESS_CONTROL_ALLOW_ORIGIN` |
| 4 | COmanage Registry | `COMANAGE_API_*`, plus the `COU_ID_*` / `COU_NAME_*` role mappings |
| 5 | Background tasks | `CAM_*`, `PSK_*`, `TRL_*` task descriptions/intervals |
| 6 | SSH key management | `SSH_KEY_ALGORITHM`, `SSH_*_KEY_VALIDITY_DAYS`, `SSH_KEY_SECRET`, `SSH_KEY_QTY_LIMIT` |
| 7 | SMTP | `SMTP_SERVER`, `SMTP_PORT`, `SMTP_USER`, `SMTP_PASSWORD`, `SMTP_FROM_EMAIL`, `SMTP_REPLY_TO_EMAIL` |
| 8 | Projects (lifecycle) | `PROJECTS_RENEWAL_PERIOD_IN_DAYS`, `PROJECTS_RETIRE_POST_EXPIRY_IN_DAYS` |
| 9 | External FABRIC services | `FABRIC_CORE_API`, `FABRIC_CREDENTIAL_MANAGER` |
| 10 | Service-account auth tokens | `ANSIBLE_*`, `READONLY_*`, `SERVICES_AUTHORIZATION_TOKEN`, `SERVICE_ACCOUNT_UUID` |
| 11 | Runtime (Python / Flask) | `PYTHONPATH` (LOCAL/DOCKER toggle), `FLASK_APP` |

### Inline markers

Search for these markers in `env.template` (and the other template files) to find values that need attention:

- `# CHANGE-ME` — placeholder value that MUST be replaced before deployment (e.g. passwords, OIDC secrets, COmanage credentials, `FABRIC_*` URLs).
- `# LOCAL development` / `# DOCKER deployment` — pair of lines where one is commented and the other active. Uncomment the row matching your run mode. Currently used for `POSTGRES_SERVER` (§ 2) and `PYTHONPATH` (§ 11).

### Cross-file invariants

Several values must stay in sync across `.env`, `vouch/config.yml`, and `nginx/default.conf`:

| `.env` | must match |
|---|---|
| `VOUCH_COOKIE_NAME` | `vouch.cookie.name` in `vouch/config.yml` |
| `VOUCH_JWT_SECRET` | `vouch.jwt.secret` in `vouch/config.yml` |
| `NGINX_ACCESS_CONTROL_ALLOW_ORIGIN` / `CORS_ALLOWED_ORIGINS` | Flask CORS allowlist and the manual `$cors_allow_origin` preflight map in `nginx/default.conf` |
| `CORE_API_SERVER_URL` | `oauth.callback_url` in `vouch/config.yml` (callback `/auth`) **and** the redirect URI registered with the CILogon OIDC client |

---

## <a name="running-modes"></a>Running Modes

### <a name="mode-docker"></a>All-in-Docker (recommended for local)

Use the [Quick Start](#quick-start) above — every service (Postgres, Nginx, Vouch, Flask) runs in a container.

### <a name="mode-local"></a>Local Flask + Docker Postgres (development)

Useful when iterating on Python code (no rebuild on every change). Postgres still runs in Docker; Flask runs on the host so you can attach a debugger.

```console
# 1. Install dependencies into a managed venv (creates ./.venv/)
uv sync --group dev

# 2. Toggle .env for local Flask:
#    - uncomment   POSTGRES_SERVER=127.0.0.1
#    - comment out POSTGRES_SERVER=database
#    - use the LOCAL PYTHONPATH line
source .env

# 3. Start only Postgres in Docker
docker compose up -d database

# 4. Initialize / migrate the database
uv run python -m flask db upgrade
uv run python -m server.swagger_server.database.db_load

# 5. Run the Flask app on port 6000
uv run python -m server.swagger_server
```

If you also want Nginx + Vouch in front of the host-bound Flask, edit `nginx/default.conf` to switch the upstream `proxy_pass` from `http://flask-server:6000` to `http://host.docker.internal:6000` (macOS) or `http://172.17.0.1:6000` (Linux — but confirm with `ip -4 addr show docker0`; a `default-address-pools` setting in `/etc/docker/daemon.json` renumbers the default bridge, as on alpha-6 where it is `172.28.0.1`), then bring those two services up: `docker compose up -d nginx vouch-proxy`.

---

## <a name="database-lifecycle"></a>Database Lifecycle

All `python -m …` commands below assume the managed venv. From the host, prefix with `uv run`; inside the Docker container the venv is already on `PATH`.

| Operation | Command |
|---|---|
| Apply migrations | `python -m flask db upgrade` |
| Generate a new migration | `python -m flask db migrate -m "description"` |
| Load people/projects/roles from COmanage | `python -m server.swagger_server.database.db_load` |
| Per-table JSON export (40 tables) | `python -m server.swagger_server.backup.utils.db_export` |
| Per-table JSON restore | `python -m server.swagger_server.backup.utils.db_restore` |
| Cross-version backfill | `python -m server.swagger_server.backup.utils.db_version_updates` |
| Full VM-to-VM backup | `./full-backup.sh` |
| Full VM-to-VM restore | `./full-restore.sh <archive>` |

Schema versioning lives in `server/swagger_server/__init__.py` (`__API_VERSION__`). Per-version backfill scripts live under `server/versions/<from>_to_<to>/` and are invoked after the corresponding Alembic migration. See [`docs/full-backup-and-restore.md`](./docs/full-backup-and-restore.md) for the full backup/restore workflow.

---

## <a name="testing"></a>Testing

```console
# Install dev deps once (the pilot group adds FastAPI; without it the FastAPI tests skip)
uv sync --group dev --group pilot

# Full suite (Postgres-free; live suites skip unless their *_TEST_DSN is set)
source .env
uv run pytest

# A single test file
uv run pytest server/swagger_server/test/test_openapi_security.py
```

Tests live in `server/swagger_server/test/` and use [pytest](https://docs.pytest.org/). The suite includes drift checks that fail if `swagger.yaml`, `auth_policy.yaml` and the decorators disagree. Regenerate the spec's security blocks with `helper_scripts/apply_openapi_security.py` rather than editing them by hand.

---

## <a name="upgrading"></a>Upgrading from 1.11.x

2.x is a major release. It adds tables (worker task catalog and runs, job queue, operations, domain events, email outbox, managed service tokens, worker heartbeats), adds a `worker` and a `fastapi-server` service to the compose file, and changes some caller-visible behaviour. Plan a maintenance window.

- Follow [`server/versions/v1_10_0_to_v2_0_0/README.md`](./server/versions/v1_10_0_to_v2_0_0/README.md). Each deployment owns its Alembic chain, so the reference migrations there are copied into `migrations/versions/` and applied in order.
- Re-render `docker-compose.yml`, `nginx/default.conf` and `env.template` from the 2.x templates rather than patching the 1.x copies. New env vars include the worker settings and `CORS_ALLOWED_ORIGINS`.
- Deploy in this order: env vars, then seed (`init_task_tracker`, `init_email_templates`), then restart the worker. The worker's leader snapshots `task_definitions` only when it takes leadership, so restarting before seeding leaves new tasks unscheduled until the next restart.
- Behaviour changes for callers are listed in [`server/versions/README.md`](./server/versions/README.md).

---

## <a name="production-deployment"></a>Production Deployment

The templates are tuned for local development. **Do not deploy them as-is.** Before promoting to a production host:

### Networking

- **Replace the self-signed certs in `ssl/`** with real CA-issued certificates (Let's Encrypt, institutional CA, etc.). The included certs are CN=localhost.
- Set `server_name` and the `:8443` external port in `nginx/default.conf` to your production FQDN and port (typically `:443`).
- In `docker-compose.yml`, **remove the published ports for `flask-server`, `database`, and `vouch-proxy`** so only Nginx (`80`/`443`) is reachable from outside the host.

### CORS

- Add every origin from `NGINX_ACCESS_CONTROL_ALLOW_ORIGIN` and `CORS_ALLOWED_ORIGINS` to the `$cors_allow_origin` map in `nginx/default.conf`. Wildcard origins are incompatible with credentialed requests.

### Vouch / OIDC

- In `vouch/config.yml`:
  - Set `vouch.cookie.secure: true` (requires HTTPS).
  - Set `vouch.cookie.domain` to your production domain.
  - Replace the placeholder `vouch_oidc_client_id` / `vouch_oidc_client_secret` with values from your CILogon OIDC client registration.
  - Update `oauth.callback_url` and `vouch.post_logout_redirect_uris` to use your production URL.
- Generate a fresh `VOUCH_JWT_SECRET` (≥44 chars / 256 bits, e.g. `openssl rand -base64 48`).

### Secrets

- Replace every `CHANGE-ME` value in `.env` (Postgres password, COmanage credentials, SMTP, SSH key secret, service-account auth tokens).
- Do not commit the rendered `.env`, `docker-compose.yml`, `nginx/default.conf`, or `vouch/config.yml` — `.gitignore` already excludes them.
- Keep the rendered `vouch/config.yml` locked down (`chmod 600`) since it contains the OIDC client secret.

### COmanage

- Point `COMANAGE_API_*` at your production registry, not a sandbox.
- Verify every `COU_ID_*` matches the COU IDs in the production registry — these are numeric and **will differ** between dev/prod registries even when names match.

### Database

- Use a managed Postgres or a separately-administered Postgres host rather than the in-stack `database` container for serious workloads. Update `POSTGRES_SERVER` accordingly.
- Configure regular `pg_dump` (or use `./full-backup.sh`) on a cron schedule.

### Tier flag

- Set `CORE_API_DEPLOYMENT_TIER=production` so production-only tag sets and feature flags are loaded.

---

## <a name="api-docs"></a>API Documentation

- [`docs/README.md`](./docs/README.md) — overall API documentation index
- Endpoint guides: [people](./docs/people.md), [projects](./docs/projects.md), [sshkeys](./docs/sshkeys.md), [storage](./docs/storage.md), [announcements](./docs/announcements.md), [whoami](./docs/whoami.md), [version](./docs/version.md), [testbed-info](./docs/testbed-info.md), [core-api-metrics](./docs/core-api-metrics.md)
- Operational guides: [pagination](./docs/pagination.md), [status codes](./docs/status-codes.md), [singleton resources](./docs/singleton.md), [check-cookie](./docs/check-cookie.md), [full backup & restore](./docs/full-backup-and-restore.md)
- The OpenAPI spec itself: [`server/swagger_server/swagger/swagger.yaml`](./server/swagger_server/swagger/swagger.yaml)

---

## <a name="references"></a>References

- [Connexion](https://connexion.readthedocs.io/en/stable/) — OpenAPI-first request routing
- [FastAPI](https://fastapi.tiangolo.com/) — target framework for the 2.x migration
- [Flask](https://flask.palletsprojects.com)
- [Flask-SQLAlchemy](https://flask-sqlalchemy.palletsprojects.com)
- [Flask-Migrate](https://flask-migrate.readthedocs.io/en/latest/) — Alembic for Flask
- [OpenAPI 3.0 Specification](https://swagger.io/specification/)
- [Vouch Proxy](https://github.com/vouch/vouch-proxy) — OIDC reverse-proxy auth
- [CILogon](https://www.cilogon.org) — federated OIDC identity provider
- [COmanage Registry](https://www.cilogon.org/comanage) — collaborative organization management
