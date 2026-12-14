#!/usr/bin/env python3
"""Container health probe for the background worker (W5a).

Invoked by the compose ``healthcheck`` as ``docker-entrypoint.sh probe``. Exits
0 when a worker in THIS container is alive and the cluster has a viable
scheduler leader, non-zero otherwise, and prints one line saying which.

Deliberately does **not** import the Connexion app. ``worker.py`` already
imports it lazily inside ``main()`` for the same reason: this process is spawned
on every healthcheck interval, and loading the OpenAPI spec plus the controller
tree to run one lean query would make the probe more expensive than the thing it
probes. It builds its own short-lived engine from the same ``database_uri()``
the app uses, checks local and cluster liveness in one statement, and exits.

**What a non-zero exit does NOT do:** in plain Compose, ``restart:
unless-stopped`` reacts to a container *exiting*, not to it being unhealthy —
an unhealthy worker is marked in ``docker ps``, not restarted. This probe is a
signal for whoever is watching, not self-healing.
"""

import os
import socket
import sys

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from swagger_server.database.dsn import database_uri
from swagger_server.database.worker_heartbeat_ops import (
    container_is_healthy,
    heartbeat_stale_seconds,
)

# The probe must never hang: a wedged healthcheck reads as "still running"
# rather than as a failure, which is the silence W5 exists to remove.
_CONNECT_TIMEOUT_SECONDS = 5

EXIT_HEALTHY = 0
EXIT_UNHEALTHY = 1


def probe(hostname=None) -> int:
    """Return an exit status for this container's worker."""
    hostname = socket.gethostname() if hostname is None else hostname
    engine = create_engine(
        database_uri(),
        connect_args={"connect_timeout": _CONNECT_TIMEOUT_SECONDS},
        pool_pre_ping=True,
    )
    try:
        with Session(engine) as session:
            healthy = container_is_healthy(hostname, session=session)
    except Exception as exc:
        # A worker that cannot reach the database cannot do any of its work,
        # so an unreachable DB is a genuine unhealthy result -- not an
        # inconclusive one to be reported as healthy.
        sys.stdout.write(
            "worker probe UNHEALTHY: heartbeat query failed for {0}: {1}\n".format(
                hostname, exc
            )
        )
        return EXIT_UNHEALTHY
    finally:
        engine.dispose()

    if healthy:
        sys.stdout.write(
            "worker probe healthy: local worker {0} and scheduler leader are viable\n".format(
                hostname
            )
        )
        return EXIT_HEALTHY
    sys.stdout.write(
        "worker probe UNHEALTHY: local worker {0} is stale/not working, or the "
        "cluster has no viable leader (fresh within {1}s)\n".format(
            hostname, heartbeat_stale_seconds()
        )
    )
    return EXIT_UNHEALTHY


def main() -> None:
    sys.exit(probe(hostname=os.getenv("WORKER_PROBE_HOSTNAME")))


if __name__ == "__main__":
    main()
