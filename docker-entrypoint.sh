#!/usr/bin/env bash
#
# Entry point for the Core API container.
#
# Notes for one-time DB bootstrap (run from inside the container):
#   source .env && python -m flask db init
#   python -m flask db migrate
#   python -m flask db upgrade
#
# Restore / sync DB from COmanage:
#   python -m server.swagger_server.backup.utils.db_restore
#   python -m server.swagger_server.backup.utils.db_version_updates
#   python -m server.swagger_server.database.utils.init_task_tracker

set -e

if [[ "$1" == 'run_server' ]]; then
    source .env

    # Inject the deployment's external server URL into the OpenAPI spec
    if [[ -n "${CORE_API_SERVER_URL}" ]]; then
        sed -i '/servers:/!b;n;c- url: '"${CORE_API_SERVER_URL}"'/' \
            /code/server/swagger_server/swagger/swagger.yaml
    fi

    # The venv is populated at image build time via `uv sync` (see Dockerfile).
    exec uwsgi --virtualenv /code/.venv --ini server/core-api.ini
elif [[ "$1" == 'run_worker' ]]; then
    source .env

    # Dedicated leader-elected background task worker (SSH-key-expiry checks,
    # etc.). Its lifecycle IS the schedule's lifecycle — it replaces the retired
    # unauthenticated GET /start route. The venv is baked in at build time.
    exec python -m swagger_server.worker
elif [[ "$1" == 'run_fastapi' ]]; then
    source .env

    # FastAPI service (step 16b) — serves server/fabric_api from the SAME
    # image and venv as the uWSGI arm (PYTHONPATH comes from .env, exactly as
    # run_server/run_worker source it). Listens on the compose network only;
    # traffic reaches it solely through nginx's $fastapi_route map, whose arms
    # ship commented out (16c enables per tier).
    exec uvicorn --factory fabric_api.main:create_app \
        --host 0.0.0.0 --port 6000 --workers "${FASTAPI_WORKERS:-4}" \
        --h11-max-incomplete-event-size 32768
elif [[ "$1" == 'probe' ]]; then
    source .env

    # Worker container healthcheck (W5a): exits 0 only when a worker in THIS
    # container has a fresh heartbeat AND its job_queue consumer thread is
    # alive AND the cluster has a viable scheduler leader. Runs one lean DB
    # query without building the Connexion app on every healthcheck interval.
    exec python -m swagger_server.worker_probe
else
    exec "$@"
fi
