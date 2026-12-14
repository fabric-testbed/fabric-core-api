"""W11 — pins on container log rotation and on the nginx log destination.

Both invariants protect the same thing: the `limiting requests` lines that
`scripts/check-rate-limit-429s.sh` reads out of `docker logs api-nginx` are the
only watch on the W1c rate limits anywhere (docs/rate-limiting.md, *What is
actually shipped off-box*). Two silent ways to lose them:

1. **No rotation.** Docker's json-file driver defaults to unbounded: a log
   grows until the container is recreated, and nothing else truncates it.
   Measured 2026-08-22/23 on uis over ~27 hours — vouch-proxy 36 MB/day,
   flask-server 19 MB/day, nginx 9 MB/day — so the stack wrote ~64 MB/day into
   files with no ceiling. A disk that fills is a serving outage, and the
   failure arrives from the direction nobody is watching.

2. **nginx logging to a file instead of stdout/stderr.** The nginx *module*
   path (option A2 in the plan's W11 scope) is exactly this change, and it has
   a trap: redirect `access_log`/`error_log` at a path and `docker logs` goes
   empty, so the local alert goes permanently BLIND while still exiting 0 on
   the tiers that carry `--allow-empty`. `access_log off` does the same to the
   429 count. Either is allowed only alongside a second destination that keeps
   the container streams alive.
"""

import re
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]
COMPOSE_TEMPLATE = REPO_ROOT / "docker-compose.yml.template"
NGINX_TEMPLATE = REPO_ROOT / "nginx" / "default.conf.template"

# Measured on uis (production), ~27-hour window, 2026-08-22/23. The alert reads
# the nginx stream, so its rate is what sizes the retained window.
MEASURED_NGINX_MB_PER_DAY = 9.0

# The alert looks back 16 minutes; a human reading back through an incident
# wants days. One week of the busiest tier's nginx volume is the floor.
MIN_RETAINED_DAYS = 7

_SIZE_UNITS = {"b": 1, "k": 1024, "m": 1024**2, "g": 1024**3}


def _compose():
    return yaml.safe_load(COMPOSE_TEMPLATE.read_text())


def _parse_size(value: str) -> int:
    match = re.fullmatch(r"(\d+)\s*([bkmg])?", str(value).strip().lower())
    assert match, f"unparseable docker log max-size: {value!r}"
    return int(match.group(1)) * _SIZE_UNITS[match.group(2) or "b"]


def _log_options(service: dict) -> dict:
    logging = service.get("logging")
    assert logging, "service declares no logging config"
    assert logging.get("driver") == "json-file", (
        f"unexpected log driver {logging.get('driver')!r}: the rate-limit alert reads "
        "`docker logs`, and the rotation pins below assume json-file semantics"
    )
    return {str(k): str(v) for k, v in (logging.get("options") or {}).items()}


def test_every_service_bounds_its_container_log():
    """Unbounded is the default, and the default is silent."""
    services = _compose()["services"]
    assert services, "compose template declares no services"
    for name, service in services.items():
        options = _log_options(service)
        assert "max-size" in options, (
            f"service {name!r} has no json-file max-size: its log grows until the "
            "container is recreated"
        )
        assert "max-file" in options, (
            f"service {name!r} sets max-size but no max-file: docker keeps a single "
            "file, so rotation truncates history instead of retaining it"
        )
        assert int(options["max-file"]) >= 2, (
            f"service {name!r} retains only {options['max-file']} log file"
        )


def test_nginx_retains_a_readable_window_at_measured_volume():
    """The cap has to be sized against real traffic, not a round number."""
    options = _log_options(_compose()["services"]["nginx"])
    retained_bytes = _parse_size(options["max-size"]) * int(options["max-file"])
    retained_days = retained_bytes / (MEASURED_NGINX_MB_PER_DAY * 1000**2)
    assert retained_days >= MIN_RETAINED_DAYS, (
        f"nginx retains ~{retained_days:.1f} days at the measured "
        f"{MEASURED_NGINX_MB_PER_DAY} MB/day, below the {MIN_RETAINED_DAYS}-day floor"
    )


def test_nginx_still_logs_to_the_container_streams():
    """Option A2's trap: files *instead of* stdout blind the local alert."""
    for raw in NGINX_TEMPLATE.read_text().splitlines():
        code = raw.split("#", 1)[0].strip()
        match = re.match(r"(access_log|error_log)\s+(\S+)", code)
        if not match:
            continue
        directive, destination = match.group(1), match.group(2).rstrip(";")
        assert destination != "off", (
            f"{directive} is off — the alert loses the 429 count it cross-checks "
            "the zone rejections against (its SIGNAL GAP exit code)"
        )
        assert destination in ("/dev/stdout", "/dev/stderr"), (
            f"{directive} sends output to {destination!r}. The 429 alert reads "
            "`docker logs api-nginx`; any destination that is not a container "
            "stream — a file, or syslog — removes its only input. If nginx must "
            "also write elsewhere, keep a /dev/stdout or /dev/stderr directive "
            "alongside it and update this pin deliberately."
        )
