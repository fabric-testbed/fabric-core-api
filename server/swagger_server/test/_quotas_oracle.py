"""State oracle for the quotas write domain (step 17f-2, A4 box (b)).

Amendment A4 (``docs/step15-gate-decision.md`` §A4) admits the three quotas
writes to the ported set only when, among other things, **(b)** the A/B
oracle compares per case the ``fabric_operations`` row AND the ``job_queue``
row beside the ``quotas`` row -- refusal rows included, because for this
domain "a 200 changes state, a refusal does not" is false
(``docs/step17-17f-plan.md`` §10.2) -- and that oracle is mutation-tested.

This module is the oracle's pure half, in the shape of ``_storage_oracle``.
It knows nothing about pytest or about which stack answered:

    Observation(status, body_bytes, md5, headers, state_diff, journal, gap,
                stamp_order, metrics_lines, console_lines, ledger)

* ``install_journal(db)`` / ``uninstall_journal(db)`` put, on a TEST
  database, triggers on every table and a journal table they append to
  (see "The write journal").
* ``snapshot_quotas_state(db)`` reads EVERY row of ``quotas``,
  ``fabric_operations`` and ``job_queue`` by raw SQL in ``id`` order (the
  columns are ``COLUMNS``), keyed by uuid. No row is filtered by project or
  by operation type, so a stray row in any of the three tables shows.
* ``diff_state(before, after)`` names added / removed / changed rows per
  table with the changed COLUMNS named. Values are compared type-strictly
  (``strict``): ``7`` is not ``7.0`` and floats compare by ``repr``, because
  the worker's ``isinstance(value, float)`` test turns a JSONB integer into
  a silent no-op (parity-cases Q4/Q20). A JSON ``null`` is not SQL NULL.
* ``capture_log_lines()`` hooks ``metricsLogger`` (every line, the ``AUTHN``
  lines included) and ``consoleLogger`` for the duration of one step; each
  line is ``"<LEVEL> <message>"``.
* ``observe(db, fn, carry=None)`` snapshots, runs ``fn()``, captures,
  snapshots again and reads the journal slice the step wrote. ``fn`` is one
  request through any client, or any other step of a case (the worker
  drain: ``lambda: process_one_job(app, id)``). ``carry`` is the previous
  step's observation of the SAME case, so the rows and stamps the case
  generated keep their tokens across steps -- and so whatever was written
  BETWEEN the two steps is observed too (``gap``).
* ``compare_observations(legacy, port)`` returns the NAMES of the facets
  that differ (``FACETS``), each with the differing paths.

**The write journal.** A snapshot sees what is at rest. It cannot see a
state a request committed and then overwrote (``running`` and its lease,
or a ``pending`` row whose content the terminal UPDATE repairs), how many
transactions a step used, which transaction a DELETED row left in, or a
write to any other table. The journal can: every committed row write of
the step, on every table, grouped by the transaction that made it
(``txid_current()``; a SAVEPOINT stays in its top-level transaction; a
rolled-back write leaves nothing). The ``journal`` facet is ``[[write,
...], ...]``, one inner list per transaction in commit-structure order,
each write a dict:

* the three tables and ``service_tokens``: ``table``, ``op``, ``row`` (the
  uuid) and the row's CONTENT -- ``image`` (every column the snapshot
  reads, plus ``_id``) for an INSERT or a DELETE, ``changed`` (``{column:
  (old, new)}``) for an UPDATE -- masked exactly as the state diff is. So
  the journal shows not only that a ``running`` row was committed but what
  it held: its lease owner, a lease anchored to ``updated_at`` (and
  ``updated_at`` to the step's clock), its ``resource_uuid``, its
  ``request_json``; for a token, the ``last_used_at`` written;
* every other table: ``table`` and ``op`` only -- the tripwire. A4 says
  the quotas closure writes nowhere else; a row in ``domain_events`` or
  ``email_outbox`` is one journal line the other stack does not have. A
  TRUNCATE of any table is a line too (a statement trigger).

Order: transactions keep their order. INSIDE a transaction, writes to
DIFFERENT rows are compared as a set (legacy's order there is the ORM's
flush order, an accident), writes to the SAME row keep their order.

The triggers add one INSERT into the journal per row write, inside the
writing transaction. They take no lock but that new row's, read nothing
but the row they fire for and never raise for a row shape, so admission,
the advisory locks, the lease and 423 behave as without them; a write is
slower by one insert. It is server-side SQL: nothing in it depends on the
driver (psycopg2 or asyncpg) or on which stack wrote, and the reader does
no cast in SQL, so a table whose columns happen to share a name cannot
break it. ``reset_schema`` drops the tables and with them the triggers,
but NOT the journal table or its function: a module that installs the
journal must ``uninstall_journal`` on exit (``install_journal`` starts
from an uninstall, so leftovers of a killed run do no harm). Both take
ACCESS EXCLUSIVE on every table for an instant and give up after
``lock_timeout_ms`` with a message naming the usual cause: a connection
left idle in a transaction.

**The gap.** With ``carry``, the step's before-snapshot is compared with
the carried step's after-snapshot, and the journal between the two is
read: the ``gap`` facet, ``{"state_diff": ..., "journal": ...}``, empty when
nothing happened between the steps. It is how a write made AFTER the
response (a background task, a commit after the body was sent) is seen at
all. It is a compared fact, not an error: a case that writes between its
steps on purpose shows the same gap on both stacks (stamps, ids and
transactions in a gap are placeholders -- the step did not make them --
and a row BORN in a gap keeps its raw uuid).

**The mask rule.** Two stacks (or two runs) may differ only in values a
step GENERATED, and each such value is replaced at comparison time by a
token that still says what it was. Nothing is dropped and no row is
wildcarded; everything else must match exactly.

* *Born uuids.* The uuid of a row that appeared during the case becomes
  ``<new-quota-N>`` / ``<new-op-N>`` / ``<new-job-N>``: typed by table,
  numbered in the order the rows appeared (step by step, ``id`` order
  within a step), and replaced wherever the same string occurs -- row keys,
  ``resource_uuid``, ``resource_key``, the JSON columns, the body, the
  headers, the journal and the log lines. So the mask cannot hide a broken
  reference: a job whose ``resource_key`` is not its operation's uuid, or a
  ``Location`` naming another uuid, keeps a raw uuid where legacy has a
  token. A born key that is not uuid4-shaped is not masked at all.
* *Row ids.* ``_id`` is a compared column. The id of a born row drawn from
  the sequence (above every id the table held) becomes ``<id:<new-...>>``,
  wherever it stands; ``job id=N`` in any text is masked the same way. A
  SURVIVING row's id is never masked on the after side: a PUT done as
  insert-copy + delete-old moves the row's id (``quotas_get`` orders by
  it) and is named.
* *Stamps.* A timestamp written during the case -- at rest or only in the
  journal -- becomes a token naming the FIRST column that held that value:
  ``<t:op/<new-op-1>/updated_at>``, and ``...#2>`` for the second value
  that column held. Equal stamps share a token, so "``created_at`` equals
  ``updated_at`` on a created quota" and "the job's ``enqueued_at`` is its
  operation's ``created_at``" are compared. A stamp equal to the ``now()``
  of a transaction the step ran is the DATABASE clock's and says so:
  ``<t.db:...>``; the rest are the app clock's (A4(e): "stamped by Python
  ``now()``"). NULL stays NULL; a column that did not move is absent from
  ``changed``; the before side of a changed stamp is ``<stamp>``. A stamp
  is masked this way only if it lies inside the clock window of the step
  that wrote it (the app's clock or the database's, both read by the
  step's two snapshots); a frozen or offset stamp stays raw and is
  therefore a difference. Two kinds of stamp lie outside the window by
  contract and keep their LENGTH instead:

  - a declared offset (``OFFSET_BASES``): a lease expiry is its row's
    ``updated_at`` plus the lease, so ``lock_expires_at`` becomes
    ``<t:...+300.0s>`` -- exact, and only if that ``updated_at`` is itself
    a stamp of the step (a lease anchored an hour back stays raw);
  - a whole number of seconds after the step's app clock, when exactly
    one such number fits the window: ``<step+300s>``. That is a claimed
    job's ``locked_until`` and a retry's ``run_after`` (``now`` + lease or
    backoff, with no column holding that ``now``).

  The same stamp inside text (a body's ``created_at``, a stored
  ``response_body``) becomes ``<t:...|shape>`` with the digits of the
  rendering kept as ``N``: the body is pinned to the row AND the
  rendering. ``stamp_order`` is a facet of its own: the step's stamps in
  time order, per clock -- tokens say which stamps are EQUAL, this says
  which came first (``updated_at`` before ``created_at`` is named).
* *Transactions.* ``_txn`` is the row's ``xmin``: the transaction that last
  wrote it, as a token naming the first row that transaction wrote
  (``<txn:quota/<uuid>>``). It is the at-rest half of what the journal
  shows in full, and unlike the journal a SAVEPOINT gives it an xid of its
  own.
* *Lease owners.* ``api:<host>:<pid>`` / ``worker:<host>:<pid>`` keep their
  role and lose host and pid.

**Ignoring.** ``compare_observations(..., ignore=[Ignore(facet, path,
reason)])`` is the only way to skip anything, and it is narrow: a reason is
mandatory; ``status``, ``body`` and ``stamp_order`` cannot be ignored; a
structured facet needs a path at least as deep as ONE value (a row's
column for ``state_diff``, a line's field for ``journal``, a header's
name) and loses only the differing paths under it; a line facet
(``metrics_lines``, ``console_lines``) needs a regular expression that
does not match the empty string and loses only the lines it matches, on
both sides. An ``Ignore`` that swallowed nothing is an error, and the
returned list says how much each one swallowed (``.ignored``). This is the
answer for lines that depend on process state and not on the request --
``auth_cache_utils`` logs cache-refresh and fail-open lines by the AGE of
the PSK/TRL cache on CM-JWT paths, so whichever stack meets a stale cache
logs more: ignore those lines by pattern, with that reason, and nothing
else.

**What this oracle cannot see.**

* A write that was rolled back, and a lock that was taken and released
  (the advisory locks, ``FOR UPDATE``): neither leaves a row.
* The PRECISION of a generated stamp. A stamp truncated to milliseconds is
  one inside the window like any other; telling it from a real one is
  statistical (one real stamp in a thousand ends ``000``).
* Which database-clock function a stamp came from, unless it is ``now()``:
  ``clock_timestamp()`` reads like the app clock.
* WHERE inside the step's window a stamp lies: a lease anchored 50 ms
  before the request began is out of the window and named, one anchored
  to another instant inside the step is not.
* A whole-seconds stamp when the step took a second or longer: more than
  one length fits, so it is left raw -- a difference to look at, never a
  silent pass.
* In a journal image, a JSON ``null`` from SQL NULL is told apart only for
  JSONB columns (the trigger records which were SQL NULL); and the ORDER
  of two equal-valued stamps first held by two rows of one table in one
  transaction decides which row names the token.
* Two exact-equality coincidences, about one in a million per stamp: an
  app-clock stamp equal to a transaction's ``now()``, and a stamp with
  zero microseconds (``isoformat`` drops the fraction).
* Other tables beyond ``table`` + ``op``: WHAT a stray row holds is not
  compared, only that it was written.
* Anything on stdout, and response headers outside the golden harness's
  ``HEADER_CONTRACT`` plus ``Location``.

Why raw SQL in a fresh app context: as in ``_storage_oracle`` -- the oracle
must read what the database holds after the step's commits, never through a
session the caller's context holds.
"""

import hashlib
import json
import logging
import math
import re
from collections import namedtuple
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone

TABLES = ("quotas", "fabric_operations", "job_queue")
# Tables whose journal lines carry the row's content.
IMAGE_TABLES = TABLES + ("service_tokens",)

# Pseudo-columns: the row's id and the row's xmin (see the mask rule).
ID = "_id"
TXN = "_txn"
META = "_meta"

# Snapshot columns per table, in order, as (name, SQL expression).
_SELECT = {
    "quotas": (
        ("project_uuid", "project_uuid"),
        ("resource_type", "resource_type::text"),
        ("resource_unit", "resource_unit::text"),
        ("quota_limit", "quota_limit"),
        ("quota_used", "quota_used"),
        ("created_at", "created_at"),
        ("updated_at", "updated_at"),
    ),
    "fabric_operations": (
        ("operation_type", "operation_type"),
        ("resource_type", "resource_type"),
        ("resource_uuid", "resource_uuid"),
        ("requested_by_uuid", "requested_by_uuid"),
        ("idempotency_key", "idempotency_key"),
        ("status", "status::text"),
        ("current_step", "current_step"),
        ("request_json", "request_json"),
        ("result_json", "result_json"),
        ("error_json", "error_json"),
        ("lock_owner", "lock_owner"),
        ("lock_expires_at", "lock_expires_at"),
        ("created_at", "created_at"),
        ("updated_at", "updated_at"),
    ),
    "job_queue": (
        ("job_type", "job_type"),
        ("status", "status::text"),
        ("resource_key", "resource_key"),
        ("payload_json", "payload_json"),
        ("attempts", "attempts"),
        ("max_attempts", "max_attempts"),
        ("priority", "priority"),
        ("locked_by", "locked_by"),
        ("locked_until", "locked_until"),
        ("last_error_json", "last_error_json"),
        ("enqueued_at", "enqueued_at"),
        ("run_after", "run_after"),
        ("finished_at", "finished_at"),
    ),
}

COLUMNS = {
    table: tuple(name for name, _expr in cols) + (ID, TXN)
    for table, cols in _SELECT.items()
}
# What a journal image of a row holds: the snapshot's columns and the id.
# (xmin is the journal's own grouping.)
IMAGE_COLUMNS = {table: COLUMNS[table][:-1] for table in TABLES}

STAMP_COLUMNS = {
    "quotas": ("created_at", "updated_at"),
    "fabric_operations": ("created_at", "updated_at", "lock_expires_at"),
    "job_queue": ("enqueued_at", "run_after", "finished_at", "locked_until"),
    "service_tokens": ("last_used_at",),
}

JSON_COLUMNS = {
    "quotas": (),
    "fabric_operations": ("request_json", "result_json", "error_json"),
    "job_queue": ("payload_json", "last_error_json"),
}

# float8 columns: to_jsonb() renders 50.0 as 50, the snapshot reads 50.0.
FLOAT_COLUMNS = {"quotas": ("quota_limit", "quota_used")}

# A stamp that is, by contract, another stamp of its own row plus a fixed
# length: {table: {column: base column}}. start_operation writes both from
# one ``now`` (operations_utils.py).
OFFSET_BASES = {"fabric_operations": {"lock_expires_at": "updated_at"}}

# uuid, id, xmin, the columns, then jsonb_typeof of each JSON column (a JSON
# null and SQL NULL both arrive as None from the driver).
_SQL = {
    table: "select uuid, id, xmin::text, {0}{1} from {2} order by id".format(
        ", ".join(expr for _name, expr in cols),
        "".join(", jsonb_typeof({0})".format(c) for c in JSON_COLUMNS[table]),
        table,
    )
    for table, cols in _SELECT.items()
}

JOURNAL_TABLE = "_quotas_oracle_journal"
JOURNAL_FUNCTION = "_quotas_oracle_journal_fn"
JOURNAL_TRIGGER = "_quotas_oracle_journal_trg"
JOURNAL_TRUNCATE_TRIGGER = JOURNAL_TRIGGER + "_truncate"
DEFAULT_LOCK_TIMEOUT_MS = 5000

_JOURNAL_DDL = (
    "create table _quotas_oracle_journal (seq bigserial primary key,"
    " txid bigint not null, txts timestamptz not null, tbl text not null,"
    " op text not null, new_json jsonb, old_json jsonb, new_nulls text[],"
    " old_nulls text[])",
    # TG_ARGV: the table's jsonb columns. to_jsonb(row) renders SQL NULL and
    # a JSON null alike, so which of them were SQL NULL is recorded beside.
    "create function _quotas_oracle_journal_fn() returns trigger"
    " language plpgsql as $fn$\n"
    "declare\n"
    "  col text;\n"
    "  is_null boolean;\n"
    "  new_nulls text[] := '{}';\n"
    "  old_nulls text[] := '{}';\n"
    "begin\n"
    "  if tg_op = 'TRUNCATE' then\n"
    "    insert into _quotas_oracle_journal (txid, txts, tbl, op) values\n"
    "      (txid_current(), transaction_timestamp(), tg_table_name, tg_op);\n"
    "    return null;\n"
    "  end if;\n"
    "  for i in 0 .. tg_nargs - 1 loop\n"
    "    col := tg_argv[i];\n"
    "    if tg_op <> 'DELETE' then\n"
    "      execute format('select ($1).%I is null', col) into is_null using new;\n"
    "      if is_null then new_nulls := new_nulls || col; end if;\n"
    "    end if;\n"
    "    if tg_op <> 'INSERT' then\n"
    "      execute format('select ($1).%I is null', col) into is_null using old;\n"
    "      if is_null then old_nulls := old_nulls || col; end if;\n"
    "    end if;\n"
    "  end loop;\n"
    "  if tg_op = 'INSERT' then\n"
    "    insert into _quotas_oracle_journal\n"
    "      (txid, txts, tbl, op, new_json, new_nulls) values\n"
    "      (txid_current(), transaction_timestamp(), tg_table_name, tg_op,\n"
    "       to_jsonb(new), new_nulls);\n"
    "  elsif tg_op = 'UPDATE' then\n"
    "    insert into _quotas_oracle_journal\n"
    "      (txid, txts, tbl, op, new_json, old_json, new_nulls, old_nulls) values\n"
    "      (txid_current(), transaction_timestamp(), tg_table_name, tg_op,\n"
    "       to_jsonb(new), to_jsonb(old), new_nulls, old_nulls);\n"
    "  else\n"
    "    insert into _quotas_oracle_journal\n"
    "      (txid, txts, tbl, op, old_json, old_nulls) values\n"
    "      (txid_current(), transaction_timestamp(), tg_table_name, tg_op,\n"
    "       to_jsonb(old), old_nulls);\n"
    "  end if;\n"
    "  return null;\n"
    "end\n"
    "$fn$",
)
_JOURNAL_TABLES_SQL = (
    "select tablename from pg_tables where schemaname = 'public'"
    " and tablename <> '_quotas_oracle_journal' order by tablename"
)
_JOURNAL_JSONB_SQL = (
    "select table_name, column_name from information_schema.columns"
    " where table_schema = 'public' and data_type = 'jsonb'"
    " order by table_name, ordinal_position"
)
_JOURNAL_ROW_TRIGGER_SQL = (
    'create trigger _quotas_oracle_journal_trg after insert or update or delete on "{0}"'
    " for each row execute function _quotas_oracle_journal_fn({1})"
)
_JOURNAL_TRUNCATE_TRIGGER_SQL = (
    'create trigger _quotas_oracle_journal_trg_truncate after truncate on "{0}"'
    " for each statement execute function _quotas_oracle_journal_fn()"
)
_JOURNAL_UNINSTALL_SQL = (
    "drop function if exists _quotas_oracle_journal_fn() cascade",
    "drop table if exists _quotas_oracle_journal",
)
_JOURNAL_INSTALLED_SQL = (
    "select to_regclass('public._quotas_oracle_journal') is not null"
)
# The read cursor is (max seq, the transactions in flight), taken in ONE
# statement so both come from one snapshot. ``seq`` is a bigserial: it is
# allocated at INSERT, not at COMMIT, so a transaction in flight when the
# snapshot is taken can own a seq BELOW max(seq) and commit later. A bare
# ``seq > max`` cursor would never read that line (review of #356, finding
# 1). The next read takes ``seq > since`` OR a txid that was in flight: a
# line of an in-flight transaction was invisible then, so it is read once.
_JOURNAL_SEQ_SQL = (
    "select coalesce(max(seq), 0),"
    " array(select x::text::bigint"
    " from pg_snapshot_xip(pg_current_snapshot()) x order by 1)"
    " from _quotas_oracle_journal"
)
_JOURNAL_COLUMNS = (
    "seq",
    "txid",
    "txts",
    "table",
    "op",
    "new",
    "old",
    "new_nulls",
    "old_nulls",
)
_JOURNAL_SQL = (
    "select seq, txid, txts, tbl, op, new_json, old_json, new_nulls, old_nulls"
    " from _quotas_oracle_journal"
    " where seq > :since or txid = any(cast(:pending as bigint[]))"
    " order by seq"
)
_LOCK_TIMEOUT_SQL = "set local lock_timeout = '{0}ms'"

METRICS_LOGGER_NAME = "metricsLogger"
CONSOLE_LOGGER_NAME = "consoleLogger"

# Beside the golden harness's HEADER_CONTRACT (test_golden_responses.py).
EXTRA_HEADER_NAMES = ("Location",)

FACETS = (
    "status",
    "body",
    "headers",
    "state_diff",
    "journal",
    "gap",
    "stamp_order",
    "metrics_lines",
    "console_lines",
)
_PATH_FACETS = ("headers", "state_diff", "journal", "gap")
_LINE_FACETS = ("metrics_lines", "console_lines")

# One thing a case does not compare: see "Ignoring" in the module docstring.
Ignore = namedtuple("Ignore", "facet path reason")

# The least an Ignore's path must name, per path facet: ONE value.
_STATE_PATH = r"(?:{0})\.(?:added|removed|changed)\.[^.\[\]]+\.[^.\[\]]+".format(
    "|".join(TABLES)
)
_JOURNAL_PATH = r"\[\d+\]\[\d+\]\.(?:image|changed)\.[^.\[\]]+"
_IGNORE_PATH_RE = {
    "headers": re.compile(r"[^.\[\]\s]+\Z"),
    "state_diff": re.compile(_STATE_PATH + r"(?:\[[01]\])?\Z"),
    "journal": re.compile(_JOURNAL_PATH + r"(?:\[[01]\])?\Z"),
    "gap": re.compile(
        r"(?:state_diff\.{0}|journal{1})(?:\[[01]\])?\Z".format(
            _STATE_PATH, _JOURNAL_PATH
        )
    ),
}

_UUID4_RE = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}"
)
# An ISO stamp WITH a UTC designator: what ``isoformat()`` renders for the
# aware datetimes both stacks hold. A naive rendering is never masked.
_ISO_RE = re.compile(
    r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:[+-]\d{2}:\d{2}|Z)"
)
_OWNER_RE = re.compile(r"\b(api|worker):[^:\s\"']+:\d+")
_JOB_ID_RE = re.compile(r"\bjob id=(\d+)")
_DIGIT_RE = re.compile(r"[0-9]")

_BORN_LABEL = {
    "quotas": "quota",
    "fabric_operations": "op",
    "job_queue": "job",
    "service_tokens": "token",
}
OLD_STAMP = "<stamp>"
OLD_TXN = "<txn>"
OLD_ID = "<id>"
ABSENT = "<absent>"


class _JsonNull:
    """A JSON ``null`` stored in a JSONB column -- not SQL NULL (``None``)."""

    def __repr__(self):
        return "JSON_NULL"

    def __eq__(self, other):
        return isinstance(other, _JsonNull)

    def __hash__(self):
        return hash("JSON_NULL")

    def __deepcopy__(self, memo):
        return self


JSON_NULL = _JsonNull()


# --------------------------------------------------------------------------
# strict values
# --------------------------------------------------------------------------


def strict(value):
    """A comparable form of ``value`` that keeps what ``==`` forgets:
    ``7`` / ``7.0`` / ``True`` are three different things and floats compare
    by ``repr`` (the serialization both stacks use), so ``0.3`` is not
    ``0.30000000000000004`` and ``-0.0`` is not ``0.0``."""
    if isinstance(value, bool):
        return ("bool", value)
    if isinstance(value, int):
        return ("int", value)
    if isinstance(value, float):
        return ("float", repr(value))
    if isinstance(value, dict):
        return ("dict", tuple(sorted((str(k), strict(v)) for k, v in value.items())))
    if isinstance(value, (list, tuple)):
        return ("list", tuple(strict(v) for v in value))
    return (type(value).__name__, value)


def strict_equal(a, b):
    return strict(a) == strict(b)


# --------------------------------------------------------------------------
# the write journal
# --------------------------------------------------------------------------


def _execute(db, flask_app, statements, lock_timeout_ms):
    """Run DDL in one transaction that gives up on a lock after
    ``lock_timeout_ms`` instead of hanging the teardown."""
    from sqlalchemy import text

    with flask_app.app_context():
        try:
            db.session.execute(text(_LOCK_TIMEOUT_SQL.format(int(lock_timeout_ms))))
            for statement in statements:
                db.session.execute(text(statement))
            db.session.commit()
        except Exception as exc:
            if "lock timeout" not in str(exc).lower():
                raise
            raise RuntimeError(
                "the quotas oracle's journal could not take its table locks within"
                " {0} ms. Installing and removing the journal needs ACCESS"
                " EXCLUSIVE on every table for an instant; the usual cause is a"
                " connection left idle in a transaction (a session or a pool"
                " connection of the stack under test that was not closed or"
                " rolled back). Statement: {1}".format(
                    int(lock_timeout_ms), str(exc).splitlines()[0]
                )
            ) from exc
        finally:
            db.session.rollback()


def _app(flask_app):
    if flask_app is not None:
        return flask_app
    from flask import current_app

    return current_app._get_current_object()


def install_journal(db, flask_app=None, lock_timeout_ms=DEFAULT_LOCK_TIMEOUT_MS):
    """Create the journal table and its function, and put the triggers on
    every table the ``public`` schema holds NOW (so: after the schema is
    created, before the cases run). Starts from ``uninstall_journal``, so it
    is safe over what a killed run left behind. For a throwaway test
    database only."""
    from sqlalchemy import text

    flask_app = _app(flask_app)
    uninstall_journal(db, flask_app, lock_timeout_ms)
    with flask_app.app_context():
        try:
            tables = db.session.execute(text(_JOURNAL_TABLES_SQL)).scalars().all()
            jsonb = db.session.execute(text(_JOURNAL_JSONB_SQL)).all()
        finally:
            db.session.rollback()
    statements = list(_JOURNAL_DDL)
    for table in tables:
        columns = ", ".join(
            "'{0}'".format(column) for owner, column in jsonb if owner == table
        )
        statements.append(_JOURNAL_ROW_TRIGGER_SQL.format(table, columns))
        statements.append(_JOURNAL_TRUNCATE_TRIGGER_SQL.format(table))
    _execute(db, flask_app, statements, lock_timeout_ms)
    return list(tables)


def uninstall_journal(db, flask_app=None, lock_timeout_ms=DEFAULT_LOCK_TIMEOUT_MS):
    """Drop the journal's function (and with it every trigger) and its
    table. Idempotent."""
    _execute(db, _app(flask_app), _JOURNAL_UNINSTALL_SQL, lock_timeout_ms)


def journal_leftovers(db, flask_app=None):
    """What of the journal the database still holds: trigger, function and
    table names. ``[]`` after ``uninstall_journal``."""
    from sqlalchemy import text

    with _app(flask_app).app_context():
        try:
            return list(
                db.session.execute(
                    text(
                        "select 'trigger ' || tgname || ' on ' || tgrelid::regclass::text"
                        " from pg_trigger where tgname like :trg"
                        " union all select 'function ' || proname from pg_proc"
                        " where proname = :fn"
                        " union all select 'table ' || tablename from pg_tables"
                        " where tablename = :tbl order by 1"
                    ),
                    {
                        "trg": JOURNAL_TRIGGER + "%",
                        "fn": JOURNAL_FUNCTION,
                        "tbl": JOURNAL_TABLE,
                    },
                )
                .scalars()
                .all()
            )
        finally:
            db.session.rollback()


def row_image(table, document, sql_nulls=()):
    """A journaled row (``to_jsonb(row)``, or the same thing already typed)
    as the snapshot would have read it: stamps as datetimes, float8 columns
    as floats, a JSON ``null`` as ``JSON_NULL`` unless the trigger recorded
    the column as SQL NULL, and ``id`` as ``_id``. For ``service_tokens``
    every column of the row is kept."""
    if document is None:
        return None
    sql_nulls = sql_nulls or ()
    names = (
        IMAGE_COLUMNS[table][:-1]
        if table in TABLES
        else sorted(k for k in document if k not in ("id", "uuid"))
    )
    image = {}
    for name in names:
        value = document.get(name)
        if value is None:
            if name in JSON_COLUMNS.get(table, ()) and name not in sql_nulls:
                value = JSON_NULL
        elif name in STAMP_COLUMNS.get(table, ()) and isinstance(value, str):
            value = datetime.fromisoformat(value)
        elif name in FLOAT_COLUMNS.get(table, ()):
            value = float(value)
        image[name] = value
    image[ID] = document.get("id")
    return image


def group_journal(rows):
    """Journal rows (dicts keyed by ``_JOURNAL_COLUMNS``, in ``seq`` order)
    as ``[[write, ...], ...]``: one list per transaction, in the order each
    transaction first wrote. A write on one of ``IMAGE_TABLES`` is
    ``{"table", "op", "row", "new", "old"}`` with the typed row images
    (``row_image``); on any other table, and for a TRUNCATE, ``{"table",
    "op"}``."""
    order, groups = [], {}
    for row in rows:
        table = row["table"]
        write = {"table": table, "op": row["op"]}
        if table in IMAGE_TABLES and row["op"] != "TRUNCATE":
            write["row"] = (row["new"] or row["old"] or {}).get("uuid")
            write["new"] = row_image(table, row["new"], row["new_nulls"])
            write["old"] = row_image(table, row["old"], row["old_nulls"])
        if row["txid"] not in groups:
            groups[row["txid"]] = []
            order.append(row["txid"])
        groups[row["txid"]].append(write)
    return [groups[txid] for txid in order]


def changed_columns(write):
    """The columns an UPDATE line changed, in image order."""
    return [
        column
        for column in write["new"]
        if not strict_equal(write["old"].get(column), write["new"][column])
    ]


# --------------------------------------------------------------------------
# snapshot / diff
# --------------------------------------------------------------------------


def empty_state(
    py_clock=None, db_clock=None, journal_seq=None, journal=None, journal_pending=()
):
    """A state with no rows. The clocks are what the snapshot read when it
    was taken. ``journal_seq`` is the journal's last ``seq`` (``None``: no
    journal installed) and ``journal_pending`` the txids in flight at the
    snapshot (see ``_JOURNAL_SEQ_SQL``): together they are the read cursor.
    ``journal`` is the rows after the ``journal_since`` cursor the snapshot
    was asked for."""
    state = {table: {} for table in TABLES}
    state[META] = {
        "py_clock": py_clock,
        "db_clock": db_clock,
        "journal_seq": journal_seq,
        "journal_pending": tuple(journal_pending),
        "journal": journal,
    }
    return state


def snapshot_quotas_state(db, flask_app=None, journal_since=None, journal_pending=()):
    """``{table: {uuid: {column: value}}}`` for the three tables, every row,
    in ``id`` order (so the dict order is deterministic), plus ``_meta``
    (the two clocks and the journal: see ``empty_state``).

    ``quotas.uuid`` has no unique constraint (parity-cases Q6): a second row
    with a uuid already seen is keyed ``<uuid>#2`` (``#3`` ...) in id order,
    so a duplicate is a row of its own and never overwrites the first.

    Reads inside a fresh ``flask_app.app_context()`` and ends its transaction
    with ``rollback`` (see ``_storage_oracle.snapshot_storage_state``).
    """
    from sqlalchemy import text

    with _app(flask_app).app_context():
        try:
            # one snapshot for every read: the three tables and the journal
            # cursor must agree (review of #356, finding 2)
            db.session.execute(
                text("set transaction isolation level repeatable read")
            )
            fetched = {t: db.session.execute(text(_SQL[t])).all() for t in TABLES}
            db_clock = db.session.execute(text("select clock_timestamp()")).scalar()
            journal_seq = journal = None
            pending = ()
            if db.session.execute(text(_JOURNAL_INSTALLED_SQL)).scalar():
                journal_seq, pending = db.session.execute(
                    text(_JOURNAL_SEQ_SQL)
                ).one()
                if journal_since is not None:
                    journal = [
                        dict(zip(_JOURNAL_COLUMNS, row))
                        for row in db.session.execute(
                            text(_JOURNAL_SQL),
                            {
                                "since": journal_since,
                                "pending": list(journal_pending),
                            },
                        ).all()
                    ]
        finally:
            db.session.rollback()

    state = empty_state(
        py_clock=datetime.now(timezone.utc),
        db_clock=db_clock,
        journal_seq=journal_seq,
        journal=journal,
        journal_pending=pending or (),
    )
    for table in TABLES:
        names = COLUMNS[table][:-2]
        typeof_at = 3 + len(names)
        for row in fetched[table]:
            key = row_key(state[table], str(row[0]))
            values = dict(zip(names, row[3:typeof_at]))
            for column, typeof in zip(JSON_COLUMNS[table], row[typeof_at:]):
                if typeof == "null":
                    values[column] = JSON_NULL
            values[ID] = row[1]
            values[TXN] = row[2]
            state[table][key] = values
    return state


def row_key(rows, uuid):
    """``uuid``, or ``uuid#N`` for the N-th row carrying a uuid already in
    ``rows``."""
    if uuid not in rows:
        return uuid
    n = 2
    while "{0}#{1}".format(uuid, n) in rows:
        n += 1
    return "{0}#{1}".format(uuid, n)


def diff_state(before, after):
    """Named differences between two snapshots.

    ``{table: {"added": {uuid: row}, "removed": {uuid: row},
    "changed": {uuid: {column: (before, after)}}}}``

    Tables and facets with nothing to say are omitted, so an unchanged world
    diffs to ``{}``. ``_id`` and ``_txn`` are columns like any other here: a
    row rewritten with the values it already had is a changed row, and so
    is a row re-made under its uuid.
    """
    out = {}
    for table in TABLES:
        b_rows, a_rows = before[table], after[table]
        entry = {}
        added = {k: a_rows[k] for k in a_rows if k not in b_rows}
        removed = {k: b_rows[k] for k in b_rows if k not in a_rows}
        changed = {}
        for k in a_rows:
            if k not in b_rows:
                continue
            cols = {
                col: (b_rows[k][col], a_rows[k][col])
                for col in COLUMNS[table]
                if not strict_equal(b_rows[k][col], a_rows[k][col])
            }
            if cols:
                changed[k] = cols
        if added:
            entry["added"] = added
        if removed:
            entry["removed"] = removed
        if changed:
            entry["changed"] = changed
        if entry:
            out[table] = entry
    return out


def without_columns(diff, columns=(ID, TXN)):
    """``diff`` with ``columns`` taken out of its CHANGED rows, and a changed
    row with nothing left dropped. For "the world is as seeded" checks after
    a restore that re-inserts rows; never used by ``compare_observations``."""
    out = {}
    for table, entry in diff.items():
        kept = dict((k, v) for k, v in entry.items() if k != "changed")
        changed = {}
        for key, cols in entry.get("changed", {}).items():
            left = {c: v for c, v in cols.items() if c not in columns}
            if left:
                changed[key] = left
        if changed:
            kept["changed"] = changed
        if kept:
            out[table] = kept
    return out


# --------------------------------------------------------------------------
# log lines
# --------------------------------------------------------------------------


@contextmanager
def capture_log_lines(metrics_prefixes=None):
    """Yield ``(metrics_lines, console_lines)``, two lists that fill while
    the block runs with the records of ``metricsLogger`` (every one, or only
    those whose message starts with one of ``metrics_prefixes``) and of
    ``consoleLogger``, each as ``"<LEVEL> <message>"``. Loggers are taken by
    name so this module imports without the app; the levels are the app's
    (``logging.ini``)."""
    metrics, console = [], []

    class _Capture(logging.Handler):
        def __init__(self, sink, prefixes):
            super().__init__(level=logging.DEBUG)
            self.sink, self.prefixes = sink, prefixes

        def emit(self, record):
            message = record.getMessage()
            if self.prefixes is None or message.startswith(self.prefixes):
                self.sink.append("{0} {1}".format(record.levelname, message))

    pairs = (
        (logging.getLogger(METRICS_LOGGER_NAME), _Capture(metrics, metrics_prefixes)),
        (logging.getLogger(CONSOLE_LOGGER_NAME), _Capture(console, None)),
    )
    for logger, handler in pairs:
        logger.addHandler(handler)
    try:
        yield metrics, console
    finally:
        for logger, handler in pairs:
            logger.removeHandler(handler)


# --------------------------------------------------------------------------
# the ledger of generated values
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class Ledger:
    """What one case has generated so far; append-only across its steps, so
    a token means the same thing in every step of the case.

    * ``born``: ``{table: (row key, ...)}`` in the order the rows appeared.
    * ``ids``: ``{table: {id: row key}}`` for born rows whose id came off
      the sequence (above every id the table held before the step).
    * ``stamps``: ``((value, (table, row key, column), clock, n), ...)``:
      each distinct in-window timestamp written, with the first column that
      held it, ``"db"`` when it is a transaction's ``now()`` (else
      ``"app"``), and ``n``: it is the n-th value that column was first to
      hold.
    * ``offsets``: ``((value, base value, seconds), ...)``: out-of-window
      stamps that are a registered stamp plus a length (``OFFSET_BASES``).
    * ``steps``: ``((value, seconds), ...)``: stamps a whole number of
      seconds after the step's app clock.
    * ``txns``: ``((xmin, (table, row key)), ...)``: each transaction that
      wrote a born or changed row, with the first row it wrote.
    * ``window``: ``(py_start, db_start, py_end, db_end)`` of the LAST step:
      the clocks its two snapshots read.
    """

    born: dict = field(default_factory=lambda: {t: () for t in TABLES})
    ids: dict = field(default_factory=lambda: {t: {} for t in TABLES})
    stamps: tuple = ()
    offsets: tuple = ()
    steps: tuple = ()
    txns: tuple = ()
    window: tuple = (None, None, None, None)

    def uuid_tokens(self):
        """``{row key: token}`` for born rows. The masks replace a key only
        where ``_UUID4_RE`` finds it, so a key that is not a uuid4 keeps
        its ordinal here and is never replaced."""
        tokens = {}
        for table in TABLES:
            for n, key in enumerate(self.born[table], start=1):
                tokens[key] = "<new-{0}-{1}>".format(_BORN_LABEL[table], n)
        return tokens

    def stamp_tokens(self):
        uuids = self.uuid_tokens()
        tokens = {
            value: stamp_token(table, uuids.get(key, key), column, clock, n)
            for value, (table, key, column), clock, n in self.stamps
        }
        for value, base, seconds in self.offsets:
            if value not in tokens and base in tokens:
                tokens[value] = "{0}+{1!r}s>".format(tokens[base][:-1], seconds)
        for value, seconds in self.steps:
            if value not in tokens:
                tokens[value] = "<step+{0}s>".format(seconds)
        return tokens

    def txn_tokens(self):
        uuids = self.uuid_tokens()
        return {
            value: txn_token(table, uuids.get(key, key))
            for value, (table, key) in self.txns
        }

    def id_tokens(self):
        uuids = self.uuid_tokens()
        return {
            table: {
                row_id: "<id:{0}>".format(uuids.get(key, key))
                for row_id, key in self.ids[table].items()
            }
            for table in TABLES
        }


def stamp_token(table, key, column, clock="app", n=1):
    """The token of a generated stamp first held by ``column`` of the row
    ``key`` (a uuid, or a born row's ``<new-...>`` token) of ``table``;
    ``clock`` is ``"app"`` or ``"db"``; ``n`` > 1 for the n-th value that
    column was the first to hold."""
    return "<t{0}:{1}/{2}/{3}{4}>".format(
        "" if clock == "app" else "." + clock,
        _BORN_LABEL[table],
        key,
        column,
        "" if n == 1 else "#{0}".format(n),
    )


def txn_token(table, key):
    """The token of a transaction whose first written row is ``key``."""
    return "<txn:{0}/{1}>".format(_BORN_LABEL[table], key)


def in_window(value, window):
    """True when the stamp lies inside the step's clock window on either
    clock. Stamps come from the app's clock (``datetime.now``) or from the
    database's (``now()``), and the two may be skewed, so each is tested
    against its own readings."""
    py_start, db_start, py_end, db_end = window
    for start, end in ((py_start, py_end), (db_start, db_end)):
        if start is not None and end is not None and start <= value <= end:
            return True
    return False


def whole_seconds_after(value, window):
    """``N`` when ``value`` is ``N`` whole seconds after some instant of the
    step's APP-clock window and no other whole number fits; else ``None``
    (not after the window, or the step lasted a second or more)."""
    py_start, _db_start, py_end, _db_end = window
    if py_start is None or py_end is None or value <= py_end:
        return None
    low = math.ceil((value - py_end).total_seconds())
    high = math.floor((value - py_start).total_seconds())
    return low if low == high and low > 0 else None


def _table_rank(table):
    return (TABLES.index(table) if table in TABLES else len(TABLES), table)


def extend_ledger(previous, before, after, diff, journal=None):
    """The ledger after one more step: ``previous`` plus the rows born, the
    stamps written and the transactions seen in this step. Stamps are taken
    first from the journal (``group_journal`` output), transaction by
    transaction and, inside one, in table order then write order -- so a
    value held only by a state the step overwrote is registered too -- and
    then from the rows at rest, in table / id / column order."""
    previous = previous or Ledger()
    window = (
        before[META]["py_clock"],
        before[META]["db_clock"],
        after[META]["py_clock"],
        after[META]["db_clock"],
    )
    db_nows = {row["txts"] for row in after[META]["journal"] or ()}
    stamps = list(previous.stamps)
    offsets = list(previous.offsets)
    steps = list(previous.steps)
    txns = list(previous.txns)
    seen_stamps = [entry[0] for entry in stamps]
    seen_txns = [value for value, _origin in txns]

    def register(table, key, column, image):
        value = image.get(column)
        if not isinstance(value, datetime) or value in seen_stamps:
            return
        if in_window(value, window):
            seen_stamps.append(value)
            origin = (table, key, column)
            nth = 1 + len([1 for entry in stamps if entry[1] == origin])
            clock = "db" if value in db_nows else "app"
            stamps.append((value, origin, clock, nth))
            return
        base = image.get(OFFSET_BASES.get(table, {}).get(column))
        if isinstance(base, datetime) and base in seen_stamps:
            offsets.append((value, base, (value - base).total_seconds()))
            return
        seconds = whole_seconds_after(value, window)
        if seconds is not None:
            steps.append((value, seconds))

    born = {t: list(previous.born[t]) for t in TABLES}
    ids = {t: dict(previous.ids[t]) for t in TABLES}
    held = {t: [row[ID] for row in before[t].values()] for t in TABLES}

    def bear(table, key, row_id):
        if key not in born[table]:
            born[table].append(key)
        if row_id is not None and (not held[table] or row_id > max(held[table])):
            ids[table].setdefault(row_id, key)

    new = {t: [k for k in after[t] if k not in before[t]] for t in TABLES}
    for table in TABLES:
        for key in new[table]:
            bear(table, key, after[table][key][ID])

    for txn in journal or ():
        for write in sorted(txn, key=lambda w: _table_rank(w["table"])):
            table = write["table"]
            if table not in IMAGE_TABLES or write.get("new") is None:
                continue
            if write["op"] == "INSERT":
                columns = STAMP_COLUMNS[table]
                if table in TABLES and write["row"] not in before[table]:
                    bear(table, write["row"], write["new"][ID])
            else:
                changed = changed_columns(write)
                columns = [c for c in STAMP_COLUMNS[table] if c in changed]
            for column in columns:
                register(table, write["row"], column, write["new"])

    for table in TABLES:
        changed = diff.get(table, {}).get("changed", {})
        for key, row in after[table].items():
            if key in new[table]:
                stamp_cols, wrote = STAMP_COLUMNS[table], True
            elif key in changed:
                stamp_cols = [c for c in STAMP_COLUMNS[table] if c in changed[key]]
                wrote = TXN in changed[key]
            else:
                continue
            for column in stamp_cols:
                register(table, key, column, row)
            if wrote and row[TXN] not in seen_txns:
                seen_txns.append(row[TXN])
                txns.append((row[TXN], (table, key)))
    return Ledger(
        born={t: tuple(born[t]) for t in TABLES},
        ids=ids,
        stamps=tuple(stamps),
        offsets=tuple(offsets),
        steps=tuple(steps),
        txns=tuple(txns),
        window=window,
    )


# --------------------------------------------------------------------------
# observation
# --------------------------------------------------------------------------


@dataclass
class Observation:
    status: object  # int, or None for a step that is not a request
    body_bytes: bytes
    md5: str
    headers: dict
    state_diff: dict
    journal: object  # [[write, ...], ...], or None when no journal was read
    gap: dict  # what happened between the carried step and this one
    stamp_order: dict  # {"app": [stamp, ...], "db": [...]}, in time order
    metrics_lines: list
    console_lines: list
    ledger: Ledger = field(default_factory=Ledger)
    # the step's after-snapshot: where the next step of the case starts from
    at_rest: object = None

    def with_facets(self, **changes):
        """A copy with some facets replaced (tests build a fake 'port' with it)."""
        return replace(self, **changes)


def _response_parts(resp):
    """``(status, body bytes, headers)`` from a Flask response, an httpx
    response, a ``(status, bytes[, headers])`` tuple, or anything else (a
    step that is not a request: status ``None``, body its ``repr``)."""
    if isinstance(resp, tuple):
        headers = resp[2] if len(resp) > 2 else {}
        return int(resp[0]), bytes(resp[1]), _pick_headers(headers)
    if hasattr(resp, "get_data"):
        return resp.status_code, resp.get_data(), _pick_headers(resp.headers)
    if hasattr(resp, "status_code") and hasattr(resp, "content"):
        return resp.status_code, resp.content, _pick_headers(resp.headers)
    return None, repr(resp).encode("utf-8"), {}


def _pick_headers(headers):
    """The golden harness's contract subset (``{lower-name: value}``) plus
    ``EXTRA_HEADER_NAMES``."""
    from swagger_server.test.test_golden_responses import contract_headers

    picked = contract_headers(headers)
    lowered = {str(k).lower(): headers[k] for k in headers.keys()}
    for name in EXTRA_HEADER_NAMES:
        if name.lower() in lowered:
            picked[name.lower()] = lowered[name.lower()]
    return picked


def build_observation(
    before, after, response, metrics_lines=(), console_lines=(), carry=None
):
    """The observation of one step from its two snapshots, whatever ``fn``
    returned and the lines captured -- ``observe`` without the I/O. With
    ``carry``, ``before`` is also compared with where the carried step
    ended, and ``before``'s own journal slice is what was written between
    the two (the gap)."""
    status, body, headers = _response_parts(response)
    diff = diff_state(before, after)
    rows = after[META]["journal"]
    journal = None if rows is None else group_journal(rows)
    previous = carry.ledger if carry else None
    ledger = extend_ledger(previous, before, after, diff, journal)
    fresh = ledger.stamps[len(previous.stamps) if previous else 0 :]
    gap = {"state_diff": {}, "journal": []}
    if carry is not None and carry.at_rest is not None:
        gap = {
            "state_diff": diff_state(carry.at_rest, before),
            "journal": group_journal(before[META]["journal"] or ()),
        }
    return Observation(
        status=status,
        body_bytes=body,
        md5=hashlib.md5(body).hexdigest(),
        headers=headers,
        state_diff=diff,
        journal=journal,
        gap=gap,
        stamp_order={
            clock: sorted(entry[0] for entry in fresh if entry[2] == clock)
            for clock in ("app", "db")
        },
        metrics_lines=list(metrics_lines),
        console_lines=list(console_lines),
        ledger=ledger,
        at_rest=after,
    )


def observe(db, fn, flask_app=None, carry=None, metrics_prefixes=None, journal=True):
    """Snapshot, run ``fn()``, capture the lines it logged, snapshot again.

    ``fn`` returns a Flask response, an httpx response, ``(status, bytes[,
    headers])``, or anything else for a step that is not a request. Pass the
    previous step's observation as ``carry`` when the step belongs to the
    same case (the 202, then the drain; the create, then its replay): the
    case's tokens carry over, and the gap between the two steps is observed.

    The journal must be installed (``install_journal``): observing without
    it is observing without the commit structure, the committed states and
    the other-table tripwire, so it has to be asked for with
    ``journal=False``.
    """
    ended = carry.at_rest[META] if carry and carry.at_rest else None
    before = snapshot_quotas_state(
        db,
        flask_app,
        ended["journal_seq"] if journal and ended else None,
        ended["journal_pending"] if journal and ended else (),
    )
    since = before[META]["journal_seq"]
    if journal and since is None:
        raise RuntimeError(
            "the write journal is not installed: call install_journal(db, app)"
            " after the schema is created, or pass journal=False"
        )
    with capture_log_lines(metrics_prefixes) as (metrics, console):
        resp = fn()
    after = snapshot_quotas_state(
        db,
        flask_app,
        since if journal else None,
        before[META]["journal_pending"] if journal else (),
    )
    return build_observation(before, after, resp, metrics, console, carry)


# --------------------------------------------------------------------------
# masking + comparison
# --------------------------------------------------------------------------


class _Masker:
    def __init__(self, ledger, found=False):
        # ``found``: everything is something the step FOUND, not something
        # it made -- the gap. A stamp, id or transaction without a token is
        # then a placeholder on both sides.
        self.found = found
        self.uuids = ledger.uuid_tokens()
        self.stamps = ledger.stamp_tokens()
        self.txns = ledger.txn_tokens()
        self.ids = ledger.id_tokens()

    def _iso(self, match):
        rendered = match.group(0)
        try:
            value = datetime.fromisoformat(rendered)
        except ValueError:
            return rendered
        token = self.stamps.get(value)
        if token is None:
            return rendered
        return "{0}|{1}>".format(token[:-1], _DIGIT_RE.sub("N", rendered))

    def _job_id(self, match):
        token = self.ids["job_queue"].get(int(match.group(1)))
        return match.group(0) if token is None else "job id=" + token

    def text(self, text):
        text = _OWNER_RE.sub(lambda m: m.group(1) + ":<host>:<pid>", text)
        text = _JOB_ID_RE.sub(self._job_id, text)
        text = _UUID4_RE.sub(lambda m: self.uuids.get(m.group(0), m.group(0)), text)
        return _ISO_RE.sub(self._iso, text)

    def value(self, table, column, value, side):
        """One column value. ``side`` is ``"after"`` for a value the step
        left behind (an added row, the after half of a change) and
        ``"before"`` for one it found (a removed row, the before half)."""
        if value is None:
            return None
        if column == ID:
            token = self.ids.get(table, {}).get(value)
            if token is not None:
                return token
            return OLD_ID if side == "before" or self.found else value
        if column == TXN:
            token = self.txns.get(value)
            if token is not None:
                return token
            return OLD_TXN if side == "before" or self.found else value
        if column in STAMP_COLUMNS.get(table, ()):
            token = self.stamps.get(value)
            if token is not None:
                return token
            return OLD_STAMP if side == "before" or self.found else value
        if column in JSON_COLUMNS.get(table, ()):
            if value == JSON_NULL:
                return "null"
            return self.text(json.dumps(value, sort_keys=True))
        if isinstance(value, str):
            return self.text(value)
        return value

    def row(self, table, row, side):
        return {c: self.value(table, c, v, side) for c, v in row.items()}

    def write(self, write):
        """One journal line as it is compared: the row key and its content
        masked like the state diff -- an INSERT's whole image (after side),
        a DELETE's (before side), an UPDATE's changed columns (both)."""
        table = write["table"]
        line = {"table": table, "op": write["op"]}
        if "row" not in write:
            return line
        row = write["row"]
        line["row"] = self.text(row) if isinstance(row, str) else row
        if write["op"] == "INSERT":
            line["image"] = self.row(table, write["new"], "after")
        elif write["op"] == "DELETE":
            line["image"] = self.row(table, write["old"], "before")
        else:
            line["changed"] = {
                column: (
                    self.value(table, column, write["old"].get(column), "before"),
                    self.value(table, column, write["new"][column], "after"),
                )
                for column in changed_columns(write)
            }
        return line


def mask_state_diff(diff, ledger, found=False):
    """The diff with the case's generated values replaced by their tokens
    (the mask rule in the module docstring). Same shape as ``diff_state``;
    no row, column or NULL is dropped. JSON columns become their canonical
    text (``sort_keys``), which keeps ``7`` and ``7.0`` apart; a JSON null
    is the text ``null``, SQL NULL stays ``None``."""
    masker = _Masker(ledger, found)
    out = {}
    for table in TABLES:
        entry = diff.get(table)
        if not entry:
            continue
        masked = {}
        if "added" in entry:
            masked["added"] = {
                masker.text(k): masker.row(table, row, "after")
                for k, row in entry["added"].items()
            }
        if "removed" in entry:
            masked["removed"] = {
                masker.text(k): masker.row(table, row, "before")
                for k, row in entry["removed"].items()
            }
        if "changed" in entry:
            masked["changed"] = {
                masker.text(k): {
                    c: (
                        masker.value(table, c, b, "before"),
                        masker.value(table, c, a, "after"),
                    )
                    for c, (b, a) in cols.items()
                }
                for k, cols in entry["changed"].items()
            }
        out[table] = masked
    return out


def mask_journal(journal, ledger, found=False):
    """The journal as it is compared; ``None`` stays ``None``. Transactions
    keep their order. Inside one, the lines are put in a canonical order --
    by table, then by masked row key -- that keeps the relative order of
    two writes to the SAME row and forgets the order of writes to different
    rows."""
    if journal is None:
        return None
    masker = _Masker(ledger, found)
    out = []
    for txn in journal:
        lines = [masker.write(write) for write in txn]
        lines.sort(key=lambda w: (_table_rank(w["table"]), str(w.get("row") or "")))
        out.append(lines)
    return out


def mask_gap(gap, ledger):
    """The gap as it is compared. Nothing in it was made by the step, so a
    stamp, an id or a transaction the case has no token for is a
    placeholder: which rows and columns were written between the steps, and
    every other value, is what is compared."""
    return {
        "state_diff": mask_state_diff(gap["state_diff"], ledger, found=True),
        "journal": mask_journal(gap["journal"], ledger, found=True),
    }


def mask_stamp_order(stamp_order, ledger):
    tokens = ledger.stamp_tokens()
    return {
        clock: [tokens.get(value, value) for value in values]
        for clock, values in stamp_order.items()
    }


def mask_text(text, ledger):
    return _Masker(ledger).text(text)


def mask_lines(lines, ledger):
    masker = _Masker(ledger)
    return [masker.text(line) for line in lines]


def mask_body(body_bytes, ledger):
    return mask_text(body_bytes.decode("utf-8", "replace"), ledger).encode("utf-8")


def mask_headers(headers, ledger):
    masker = _Masker(ledger)
    return {name: masker.text(str(value)) for name, value in headers.items()}


def masked_view(obs):
    """Every facet of ``obs`` as ``compare_observations`` compares it."""
    return {
        "status": obs.status,
        "body": mask_body(obs.body_bytes, obs.ledger),
        "headers": mask_headers(obs.headers, obs.ledger),
        "state_diff": mask_state_diff(obs.state_diff, obs.ledger),
        "journal": mask_journal(obs.journal, obs.ledger),
        "gap": mask_gap(obs.gap, obs.ledger),
        "stamp_order": mask_stamp_order(obs.stamp_order, obs.ledger),
        "metrics_lines": mask_lines(obs.metrics_lines, obs.ledger),
        "console_lines": mask_lines(obs.console_lines, obs.ledger),
    }


def masked_md5(obs):
    return hashlib.md5(mask_body(obs.body_bytes, obs.ledger)).hexdigest()


def differing_paths(legacy, port, prefix=""):
    """``[(path, legacy value, port value), ...]`` for every leaf on which
    two masked structures differ, compared with ``strict``. Dicts recurse by
    key and sequences by position (a key or position one side lacks reads
    ``<absent>``)."""
    if isinstance(legacy, dict) and isinstance(port, dict):
        out = []
        for key in sorted(set(legacy) | set(port), key=str):
            out.extend(
                differing_paths(
                    legacy.get(key, ABSENT),
                    port.get(key, ABSENT),
                    "{0}.{1}".format(prefix, key) if prefix else str(key),
                )
            )
        return out
    if isinstance(legacy, (list, tuple)) and isinstance(port, (list, tuple)):
        out = []
        for n in range(max(len(legacy), len(port))):
            out.extend(
                differing_paths(
                    legacy[n] if n < len(legacy) else ABSENT,
                    port[n] if n < len(port) else ABSENT,
                    "{0}[{1}]".format(prefix, n),
                )
            )
        return out
    if strict_equal(legacy, port):
        return []
    return [(prefix, legacy, port)]


def _check_ignore(ignore):
    checked = []
    for entry in ignore:
        if not isinstance(entry, Ignore):
            raise ValueError(
                "ignore takes Ignore(facet, path, reason) entries, not {0!r}".format(
                    entry
                )
            )
        if entry.facet not in _PATH_FACETS + _LINE_FACETS:
            raise ValueError("{0!r} cannot be ignored".format(entry.facet))
        if not entry.reason or not str(entry.reason).strip():
            raise ValueError("ignoring {0} needs a reason".format(entry.facet))
        path = entry.path if isinstance(entry.path, str) else ""
        if entry.facet in _PATH_FACETS:
            if not _IGNORE_PATH_RE[entry.facet].match(path):
                raise ValueError(
                    "ignoring {0} needs the path of ONE value (a row's column, a"
                    " journal line's field, a header's name), not {1!r}: a whole"
                    " facet, table, row or transaction is never ignored".format(
                        entry.facet, entry.path
                    )
                )
        else:
            if not path or re.compile(path).search("") is not None:
                raise ValueError(
                    "ignoring {0} needs a pattern that does not match the empty"
                    " line, not {1!r}: a whole facet is never ignored".format(
                        entry.facet, entry.path
                    )
                )
        checked.append(entry)
    return checked


def _under(path, prefix):
    return path == prefix or path.startswith((prefix + ".", prefix + "["))


class Differences(list):
    """What ``compare_observations`` returns: the facet lines, plus
    ``ignored`` -- ``{Ignore: how many paths or lines it swallowed}``."""

    def __init__(self, lines=(), ignored=None):
        super().__init__(lines)
        self.ignored = dict(ignored or {})


def compare_observations(legacy, port, ignore=()):
    """Names of the facets on which ``port`` differs from ``legacy`` under
    the mask rule: a subset of ``FACETS`` in that order, each followed by the
    differing paths (``facet: path: legacy X port Y; ...``). Empty means
    parity. ``ignore`` is a list of ``Ignore(facet, path, reason)``: see
    "Ignoring" in the module docstring. The result's ``ignored`` counts what
    each ``Ignore`` swallowed; one that swallowed nothing raises.
    """
    ignore = _check_ignore(ignore)
    left, right = masked_view(legacy), masked_view(port)
    names = Differences(ignored={entry: 0 for entry in ignore})
    for facet in FACETS:
        mine = [entry for entry in ignore if entry.facet == facet]
        l_facet, r_facet = left[facet], right[facet]
        if facet in _LINE_FACETS and mine:
            kept = []
            for lines in (l_facet, r_facet):
                survivors = []
                for line in lines:
                    hit = [e for e in mine if re.compile(e.path).search(line)]
                    for entry in hit:
                        names.ignored[entry] += 1
                    if not hit:
                        survivors.append(line)
                kept.append(survivors)
            l_facet, r_facet = kept
        paths = differing_paths(l_facet, r_facet)
        if facet in _PATH_FACETS and mine:
            survivors = []
            for found in paths:
                hit = [entry for entry in mine if _under(found[0], entry.path)]
                for entry in hit:
                    names.ignored[entry] += 1
                if not hit:
                    survivors.append(found)
            paths = survivors
        if paths:
            names.append(
                "{0}: {1}".format(
                    facet,
                    "; ".join(
                        "{0}: legacy {1!r} port {2!r}".format(path or facet, lv, pv)
                        for path, lv, pv in paths
                    ),
                )
            )
    unused = [entry for entry, count in names.ignored.items() if count == 0]
    if unused:
        raise ValueError(
            "unused Ignore (it swallowed nothing; remove it or fix its path):"
            " {0!r}".format(unused)
        )
    return names


def facet_names(differences):
    """``["status", "state_diff"]`` from ``compare_observations`` output."""
    return [d.split(":", 1)[0] for d in differences]
