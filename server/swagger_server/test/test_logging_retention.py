"""17b — the metrics log must retain weeks of audit history, not hours.

``logging.ini`` configures ``metricsHandler`` as a ``RotatingFileHandler``
(since #251 the multi-process-safe subclass, ``MultiProcessRotatingFileHandler``)
on ``./logs/metrics/core-api-metrics.log`` — the tiers' auditable event log
(bind-mounted in compose; every accepted managed/static token request writes
an AUTHN line, every project/user/key mutation writes an event line). It
shipped at ``maxBytes=64000, backupCount=5``: a 320 KB total cap. Measured on
alpha-6 during the step-17 domain-1 campaign (~13k req/day, ~151 B/line,
~4 MB/day written), that cap cycled all five backups in ~2-4 hours, so real
user-event history was displaced by the load driver's AUTHN lines.

This pin parses the ini directly (no ``eval``: the ``args`` tuple uses
``name:=value`` walrus-style keywords, rewritten to ``name=value`` and read
with ``ast``) and holds the handler to a retention floor sized from that
measurement. The floor is deliberately well under the configured value so the
number can move without touching the test, while an accidental revert to
the old cap (or a "tidy" cut to a few MB) fails loudly.

The second half imports ``swagger_server.api_logger``, which is the only
loader of the file (``fileConfig`` at import time). It is DB-free — the
module imports ``logging``, ``os`` and ``time`` only — and the handler path
resolves against the repo root where pytest runs, where the tracked
``logs/metrics/.gitkeep`` guarantees the directory exists.
"""

import ast
import configparser
import importlib
import logging.handlers
import os
import re

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
LOGGING_INI = os.path.join(HERE, os.pardir, "logging.ini")

METRICS_LOG_PATH = "./logs/metrics/core-api-metrics.log"

# Measured on alpha-6 (2026-09-13, read-only): 343 lines / 51,869 bytes in
# the live file -> ~151 B/line; ~191 KB written across the rotated siblings
# in ~73 min -> ~4 MB/day at the campaign's paced rate (the tail shows each
# AUTHN acceptance written twice, which is why it is ~2x the naive
# 13k x 151 B). Organic traffic is a fraction of this, so the campaign rate
# is the conservative bound. #251 removed the doubling; the measured figure is
# kept as-is, which only makes the floor more conservative.
CAMPAIGN_BYTES_PER_DAY = 4_000_000

# Four weeks of campaign traffic is the floor: enough that a D8 soak window
# (>=24h capture, then the post-flip comparison window) never displaces the
# organic event history it sits on top of. Configured value is ~4.5x this.
MIN_RETENTION_DAYS = 28
MIN_TOTAL_BYTES = CAMPAIGN_BYTES_PER_DAY * MIN_RETENTION_DAYS  # 112 MB

# Enough backups that a single oversized burst (one file's worth) cannot take
# a large fraction of the history with it when it rotates off the end.
MIN_BACKUP_COUNT = 10


def _metrics_handler_args():
    """Return (positional_args, keyword_args) of the metricsHandler args tuple.

    The ini line is a Python tuple literal with walrus-style keywords:
        ('./logs/...', mode:='a', maxBytes:=64000, backupCount:=5)
    Rewrite ``name:=`` to ``name=`` and parse it as a call so ``ast`` gives
    us the keywords without evaluating anything.
    """
    # interpolation off: the format strings elsewhere in the file use %(...)s
    cp = configparser.ConfigParser(interpolation=None)
    read = cp.read(LOGGING_INI)
    assert read, "logging.ini not found at %s" % LOGGING_INI
    section = cp["handler_metricsHandler"]
    raw = section["args"].strip()
    rewritten = re.sub(r"\b(\w+):=", r"\1=", raw)
    call = ast.parse("f" + rewritten, mode="eval").body
    assert isinstance(call, ast.Call), "args did not parse as a call: %r" % raw
    positional = [ast.literal_eval(a) for a in call.args]
    keywords = {kw.arg: ast.literal_eval(kw.value) for kw in call.keywords}
    return section, positional, keywords


def test_metrics_handler_is_still_a_rotating_file_handler_on_the_same_path():
    section, positional, keywords = _metrics_handler_args()
    assert (
        section["class"]
        == "swagger_server.log_handlers.MultiProcessRotatingFileHandler"
    ), (
        "metricsHandler must stay the multi-process-safe RotatingFileHandler "
        "subclass: flask-server's forked uWSGI workers, fastapi-server and the "
        "worker all append to this one file, and the stdlib handler strands "
        "writers on rotated-away inodes (#251)"
    )
    from swagger_server.log_handlers import MultiProcessRotatingFileHandler

    assert issubclass(
        MultiProcessRotatingFileHandler, logging.handlers.RotatingFileHandler
    ), (
        "the compose bind-mount and the tier runbooks assume the "
        "RotatingFileHandler file layout (.log, .log.1 ... .log.N)"
    )
    assert positional == [METRICS_LOG_PATH], (
        "metrics log path moved: %r — compose mounts ./logs/metrics and "
        "every tier's audit tooling reads this file" % positional
    )
    assert keywords.get("mode") == "a", "metrics log must append, not truncate"


def test_metrics_handler_retains_weeks_of_campaign_traffic():
    _section, _positional, keywords = _metrics_handler_args()
    max_bytes = keywords["maxBytes"]
    backup_count = keywords["backupCount"]
    assert isinstance(max_bytes, int) and isinstance(backup_count, int)

    total = max_bytes * (backup_count + 1)
    assert total >= MIN_TOTAL_BYTES, (
        "metrics log retention is %d bytes (%d x %d files) — below the "
        "%d-day floor at the measured campaign rate (%d bytes/day = %d "
        "bytes). The 64 KB x 5 cap rotated real event history away in hours."
        % (
            total,
            max_bytes,
            backup_count + 1,
            MIN_RETENTION_DAYS,
            CAMPAIGN_BYTES_PER_DAY,
            MIN_TOTAL_BYTES,
        )
    )
    assert backup_count >= MIN_BACKUP_COUNT, (
        "backupCount=%d: with fewer than %d backups one rotation drops too "
        "large a slice of history at once" % (backup_count, MIN_BACKUP_COUNT)
    )


def test_api_logger_loads_the_config_and_binds_the_rotating_handler():
    # DB-free: api_logger imports logging/os/time and runs fileConfig. The
    # handler opens ./logs/metrics/core-api-metrics.log relative to the cwd;
    # pytest runs from the repo root where logs/metrics/.gitkeep is tracked.
    if not os.path.isdir(os.path.dirname(METRICS_LOG_PATH)):
        pytest.skip("./logs/metrics missing — not running from the repo root")

    api_logger = importlib.import_module("swagger_server.api_logger")
    metrics_logger = api_logger.metricsLogger
    assert metrics_logger.name == "metricsLogger"

    rotating = [
        h
        for h in metrics_logger.handlers
        if isinstance(h, logging.handlers.RotatingFileHandler)
    ]
    assert rotating, "metricsLogger has no RotatingFileHandler after fileConfig"
    handler = rotating[0]
    from swagger_server.log_handlers import MultiProcessRotatingFileHandler

    assert isinstance(handler, MultiProcessRotatingFileHandler), type(handler)

    _section, _positional, keywords = _metrics_handler_args()
    assert handler.maxBytes == keywords["maxBytes"]
    assert handler.backupCount == keywords["backupCount"]
    assert os.path.basename(handler.baseFilename) == os.path.basename(METRICS_LOG_PATH)
