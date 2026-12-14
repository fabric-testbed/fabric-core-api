"""17f-2: the quotas state oracle's pure half, pinned without a database.

``_quotas_oracle`` reduces one step of a case to an ``Observation`` and
compares two of them under its mask rule. ``test_quotas_oracle_live.py``
proves it against the legacy stack; this module pins everything that never
needs one -- ``strict``, ``diff_state``, the ledger, the journal's images
and grouping, the gap, the masks, ``compare_observations`` and its
``Ignore`` -- on hand-built snapshots, and the snapshot and the journal DDL
themselves on a fake session, so a change to any of them is red in the
default ``uv run pytest``. (What a fake session can pin of SQL is its TEXT;
that the SQL does what it says is the live module's to show.)

The snapshots are built by ``Stack``: one stack's run of a case, with its
own uuids, ids, clocks and transaction ids, shaped like what legacy leaves
(the live module measures that shape, journal included). Two ``Stack`` runs
of one case must compare equal; each test then breaks ONE thing on the
second run and names the facet and path that must go red. Every claim of
the oracle's docstring has a test here that fails when the claim is false
(``_mutate_quotas_oracle.py`` checks that, mutation by mutation).
"""

import copy
import hashlib
import json
import logging
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from swagger_server.test import _quotas_oracle as oracle

Ignore = oracle.Ignore
UTC = timezone.utc
TARGET = "f1000000-0000-4000-8000-000000000001"
BYSTANDER = "f1000000-0000-4000-8000-000000000002"
PROJECT = "e0000000-0000-4000-8000-0000000000a1"
OTHER_PROJECT = "e5000000-0000-4000-8000-0000000000b1"
PERSON = "d0000000-0000-4000-8000-000000000006"
TOKEN_ROW = "e0000000-0000-4000-8000-0000000000d1"
ELSEWHERE = "0f3f5b1e-7c2a-4d9b-8e4f-1a2b3c4d5e6f"
FIXED = datetime(2026, 1, 1, tzinfo=UTC)
SERVER = "https://127.0.0.1:8443"
ID, TXN = oracle.ID, oracle.TXN

OP1, JOB1, QUOTA1 = "<new-op-1>", "<new-job-1>", "<new-quota-1>"
API, WORKER = "api:<host>:<pid>", "worker:<host>:<pid>"
JSON_HEADERS = {"Content-Type": "application/json"}

# stamps of a sync write, as tokens
OP_CREATED = "<t.db:op/<new-op-1>/created_at>"
OP_STARTED = "<t:op/<new-op-1>/updated_at>"
OP_ENDED = "<t:op/<new-op-1>/updated_at#2>"
Q_UPDATED = "<t:quota/{0}/updated_at>".format(TARGET)


def _quota(**overrides):
    row = {
        "project_uuid": PROJECT,
        "resource_type": "core",
        "resource_unit": "hours",
        "quota_limit": 1000.0,
        "quota_used": 250.5,
        "created_at": FIXED,
        "updated_at": FIXED,
        ID: 1,
        TXN: "700",
    }
    row.update(overrides)
    return row


def _put_request_json(**fields):
    doc = dict.fromkeys(
        ("project_uuid", "quota_limit", "quota_used", "resource_type", "resource_unit")
    )
    doc.update(fields)
    return doc


def _document(key, row):
    """A row as ``to_jsonb(row)`` hands it to the journal (already typed),
    and the JSONB columns that were SQL NULL."""
    doc = {k: v for k, v in row.items() if k not in (ID, TXN)}
    doc.update(uuid=key, id=row.get(ID))
    nulls = [k for k, v in doc.items() if v is None]
    for k, v in doc.items():
        if v == oracle.JSON_NULL:
            doc[k] = None
    return copy.deepcopy(doc), nulls


class Stack:
    """One stack's run of a case. ``n`` separates two runs in everything a
    run generates: uuids, row ids, the clocks (hours apart), transaction
    ids and the lease owner's host and pid. Every write goes through
    ``insert`` / ``update`` / ``delete``, which stamp the row's ``_txn`` with
    the open transaction and append the journal row a trigger would."""

    def __init__(self, n, db_skew=timedelta(seconds=7)):
        self.n = n
        self.now = datetime(2026, 11, 19, 12 + n, 0, 0, 123457, tzinfo=UTC)
        self.db_skew = db_skew
        self.xid = 1000 * n
        self.txts = None
        self.seq = 100 * n
        self.journal = []
        self.serial = 0
        self.state = {table: {} for table in oracle.TABLES}
        self.state["quotas"][TARGET] = _quota()
        self.state["quotas"][BYSTANDER] = _quota(
            resource_type="gpu_a30",
            quota_limit=64.0,
            quota_used=8.0,
            **{ID: 2, TXN: "701"},
        )
        self.next_id = {table: 10 * n for table in oracle.TABLES}
        self.owner = "api:host-{0}:{1}".format(n, 4000 + n)
        self.worker = "worker:w-{0}:{1}".format(n, 5000 + n)

    # -- generated values --------------------------------------------------
    def uuid(self):
        self.serial += 1
        return "{0:08x}-0000-4000-8000-{1:012x}".format(self.n, self.serial)

    def tick(self):
        """The app clock, one millisecond on."""
        self.now += timedelta(milliseconds=1)
        return self.now

    def db_now(self):
        """The database clock: the app's plus a skew."""
        return self.tick() + self.db_skew

    def begin(self):
        """Open the next transaction; its ``now()`` is ``self.txts``."""
        self.xid += 1
        self.txts = self.db_now()

    # -- writes ----------------------------------------------------------------
    def log(self, table, op, new=None, old=None, new_nulls=None, old_nulls=None):
        self.seq += 1
        self.journal.append(
            {
                "seq": self.seq,
                "txid": self.xid,
                "txts": self.txts,
                "table": table,
                "op": op,
                "new": new,
                "old": old,
                "new_nulls": new_nulls,
                "old_nulls": old_nulls,
            }
        )

    def insert(self, table, key, row, row_id=None):
        if row_id is None:
            self.next_id[table] += 1
            row_id = self.next_id[table]
        row[ID], row[TXN] = row_id, str(self.xid)
        self.state[table][key] = row
        new, nulls = _document(key, row)
        self.log(table, "INSERT", new=new, new_nulls=nulls)

    def update(self, table, key, **changes):
        row = self.state[table][key]
        old, old_nulls = _document(key, row)
        row.update(changes)
        row[TXN] = str(self.xid)
        new, new_nulls = _document(key, row)
        self.log(table, "UPDATE", new, old, new_nulls, old_nulls)

    def delete(self, table, key):
        old, nulls = _document(key, self.state[table].pop(key))
        self.log(table, "DELETE", old=old, old_nulls=nulls)

    def stamp_token_row(self, stamp):
        """The UPDATE a managed-token request makes, in its own transaction."""
        row = {"uuid": TOKEN_ROW, "id": 1, "name": "services", "last_used_at": None}
        self.log("service_tokens", "UPDATE", dict(row, last_used_at=stamp), row)

    # -- snapshots -----------------------------------------------------------
    def snapshot(self, journal_since=None):
        state = oracle.empty_state(
            py_clock=self.tick(),
            db_clock=self.db_now(),
            journal_seq=self.seq,
            journal=None
            if journal_since is None
            else [copy.deepcopy(r) for r in self.journal if r["seq"] > journal_since],
        )
        for table in oracle.TABLES:
            state[table] = copy.deepcopy(self.state[table])
        return state

    def step(self, action, carry=None, response=None, metrics=(), console=()):
        """Observe ``action`` (which writes), as ``oracle.observe`` does: with
        ``carry`` the before-snapshot also reads the journal since the
        carried step ended. ``response``, ``metrics`` and ``console`` may be
        callables evaluated after the action."""
        ended = carry.at_rest[oracle.META]["journal_seq"] if carry else None
        before = self.snapshot(ended)
        action()
        after = self.snapshot(before[oracle.META]["journal_seq"])

        def late(value):
            return value() if callable(value) else value

        return oracle.build_observation(
            before, after, late(response), late(metrics), late(console), carry
        )

    # -- what legacy leaves --------------------------------------------------
    def op_row(self, **overrides):
        row = {
            "operation_type": "quotas_update",
            "resource_type": "quotas",
            "resource_uuid": TARGET,
            "requested_by_uuid": PERSON,
            "idempotency_key": None,
            "status": "pending",
            "current_step": None,
            "request_json": _put_request_json(quota_used=7.5),
            "result_json": None,
            "error_json": None,
            "lock_owner": None,
            "lock_expires_at": None,
            "created_at": self.txts,
            "updated_at": None,
        }
        row.update(overrides)
        return row

    def _admit_and_lease(self, op_uuid, defects, **op_fields):
        """Transactions one and two of a sync write: admit ``pending``, then
        ``running`` under the lease (both stamped from one ``now``)."""
        one = defects.get("one_transaction")
        if defects.get("token_stamped"):
            self.begin()
            self.stamp_token_row(
                self.tick() + defects.get("token_stamp_off", timedelta(0))
            )
        self.begin()
        row = self.op_row(**op_fields)
        self._truth = {k: row[k] for k in defects.get("wrong_until_terminal", {})}
        row.update(defects.get("wrong_until_terminal", {}))
        self.insert("fabric_operations", op_uuid, row)
        if not one:
            self.begin()
        started = self.tick() + defects.get("lease_anchor", timedelta(0))
        self.update(
            "fabric_operations",
            op_uuid,
            status="running",
            lock_owner=defects.get("lease_owner", self.owner),
            lock_expires_at=started + timedelta(seconds=defects.get("lease", 300)),
            updated_at=started,
        )
        if not one:
            self.begin()

    def _finish(self, op_uuid, defects, **result):
        if defects.get("split_commit"):
            self.begin()
        fields = dict(
            status="succeeded",
            result_json={"http_status": 200, "response_body": {"status": 200}},
            lock_owner=None,
            lock_expires_at=None,
            updated_at=self.tick(),
        )
        fields.update(result)
        fields.update(self._truth)  # the terminal UPDATE repairs the row
        fields.update(defects.get("op", {}))
        self.update("fabric_operations", op_uuid, **fields)
        if defects.get("no_op_row"):
            self.state["fabric_operations"].pop(op_uuid)
            self.journal = [
                r for r in self.journal if (r["new"] or r["old"])["uuid"] != op_uuid
            ]
        for table, key, row in defects.get("strays", ()):
            self.insert(table, key, row)
        for table in defects.get("other_tables", ()):
            self.log(table, "INSERT", new={"id": 1, "status": "x", "attempts": "many"})
        for table in defects.get("truncated", ()):
            self.log(table, "TRUNCATE")

    def sync_put(self, used=7.5, **defects):
        """A sync PUT: admit, lease, then the quota row and the operation's
        terminal transition in ONE transaction; one audit line. ``defects``
        name what a broken port does instead (see each test)."""
        op_uuid = self.uuid()

        def action():
            self._admit_and_lease(
                op_uuid, defects, request_json=_put_request_json(quota_used=used)
            )
            if defects.get("stop_after_lease"):
                return
            swapped = defects.get("terminal_order_swapped")
            if swapped:
                self._finish(op_uuid, defects)
            if not defects.get("quota_untouched"):
                changes = {"quota_used": defects.get("stored_used", used)}
                if not defects.get("no_bump"):
                    stamp = self.tick()
                    changes["updated_at"] = defects.get("quota_stamp", lambda s: s)(
                        stamp
                    )
                    if defects.get("db_clock"):
                        changes["updated_at"] = self.txts
                self.update("quotas", TARGET, **changes)
                if defects.get("remade"):
                    row = self.state["quotas"].pop(TARGET)
                    self.journal.pop()
                    self.seq -= 1
                    self.insert("quotas", TARGET, row)
            if not swapped:
                self._finish(op_uuid, defects)

        return self.step(
            action,
            response=(200, b'{"details": "updated"}', JSON_HEADERS),
            metrics=[
                "INFO Quotas operation opn:{0} quotas_update succeeded by usr:{1}".format(
                    op_uuid, PERSON
                )
            ],
        )

    def sync_delete(self, **defects):
        """A sync DELETE of the bystander: the row leaves in the terminal
        transition's commit, and leaves nothing at rest to say so."""
        op_uuid = self.uuid()

        def action():
            self._admit_and_lease(
                op_uuid, defects, operation_type="quotas_delete", request_json={}
            )
            self.delete("quotas", BYSTANDER)
            self._finish(op_uuid, defects)

        return self.step(
            action, response=(200, b'{"details": "deleted"}', JSON_HEADERS)
        )

    def async_put(self, **defects):
        """An async PUT: 202 with the operation ``pending`` and its job
        ``queued`` in ONE transaction, then the worker drain. Returns
        ``[accepted, drained]``; ``between`` (a callable) runs between the
        two steps, outside both."""
        op_uuid, job_uuid = self.uuid(), self.uuid()
        location = "{0}/admin/operations/{1}".format(
            SERVER, defects.get("location_uuid", op_uuid)
        )

        def admit():
            self.begin()
            self.insert("fabric_operations", op_uuid, self.op_row())
            if defects.get("no_job"):
                return
            if defects.get("job_committed_apart"):
                self.begin()
            job = {
                "job_type": "quotas_operation",
                "status": "queued",
                "resource_key": defects.get("resource_key", op_uuid),
                "payload_json": {"operation_uuid": op_uuid},
                "attempts": 0,
                "max_attempts": 5,
                "priority": 0,
                "locked_by": None,
                "locked_until": None,
                "last_error_json": None,
                "enqueued_at": self.txts,
                "run_after": self.tick(),
                "finished_at": None,
            }
            self.insert("job_queue", job_uuid, job)

        accepted = self.step(
            admit,
            response=(
                202,
                json.dumps({"details": "accepted; poll " + location}).encode(),
                dict(JSON_HEADERS, Location=location),
            ),
        )
        if defects.get("between"):
            defects["between"](self)

        def drain():
            has_job = job_uuid in self.state["job_queue"]
            if has_job:
                self.begin()
                claimed = self.tick()
                self.update(
                    "job_queue",
                    job_uuid,
                    status="claimed",
                    attempts=1,
                    locked_by=self.worker,
                    locked_until=claimed
                    + timedelta(seconds=defects.get("claim_lease", 300)),
                )
            self.begin()
            started = self.tick()
            self.update(
                "fabric_operations",
                op_uuid,
                status="running",
                lock_owner=self.worker,
                lock_expires_at=started + timedelta(seconds=300),
                updated_at=started,
            )
            self.begin()
            self.update("quotas", TARGET, quota_used=7.5, updated_at=self.tick())
            self.update(
                "fabric_operations",
                op_uuid,
                status=defects.get("drained_op_status", "succeeded"),
                result_json={"http_status": 200},
                lock_owner=None,
                lock_expires_at=None,
                updated_at=self.tick(),
            )
            if has_job:
                self.begin()
                if defects.get("drained_job_status"):
                    self.update(
                        "job_queue", job_uuid, status=defects["drained_job_status"]
                    )
                else:
                    self.update(
                        "job_queue",
                        job_uuid,
                        status="succeeded",
                        locked_by=None,
                        locked_until=None,
                        finished_at=self.tick(),
                        **defects.get("drained_job", {}),
                    )

        drained = self.step(
            drain,
            carry=accepted,
            response=True,
            metrics=[
                "INFO Quotas operation opn:{0} quotas_update succeeded".format(op_uuid)
            ],
            console=lambda: [
                "INFO Core API job_queue: job id={0} type=quotas_operation succeeded".format(
                    self.state["job_queue"].get(job_uuid, {}).get(ID, 0)
                )
            ],
        )
        return [accepted, drained]

    def post(self, **defects):
        """A POST: a born quota whose two stamps are one ``now()``, the
        operation recording the response body it answered."""
        quota_uuid, op_uuid = self.uuid(), self.uuid()
        holder = {}

        def action():
            self._admit_and_lease(
                op_uuid,
                defects,
                operation_type="quotas_create",
                resource_uuid=defects.get("op_resource_uuid"),
                request_json={"quota_limit": 10.0, "quota_used": 0.30000000000000004},
            )
            now = self.tick()
            if defects.get("created_before_admission"):
                now = self.now - timedelta(milliseconds=5, microseconds=500)
            rendered = defects.get("render", lambda stamp: stamp.isoformat())(
                now + defects.get("body_stamp_off", timedelta(0))
            )
            body = {
                "created_at": rendered,
                "note": defects.get("note", "café"),
                "quota_used": 0.30000000000000004,
                "updated_at": rendered,
                "uuid": defects.get("body_uuid", quota_uuid),
            }
            holder["body"] = json.dumps(
                body, sort_keys=True, ensure_ascii=False
            ).encode("utf-8")
            row = _quota(
                project_uuid=OTHER_PROJECT,
                quota_limit=10.0,
                quota_used=0.30000000000000004,
                created_at=now,
                updated_at=self.tick() if defects.get("two_nows") else now,
            )
            self.insert("quotas", quota_uuid, row, row_id=defects.get("quota_id"))
            self._finish(
                op_uuid,
                defects,
                result_json={"http_status": 200, "response_body": body},
            )

        return self.step(
            action,
            response=lambda: (200, holder["body"], JSON_HEADERS),
            metrics=[
                "INFO Quotas operation opn:{0} quotas_create succeeded".format(op_uuid)
            ],
        )


def _names(legacy, port, **kwargs):
    return oracle.facet_names(oracle.compare_observations(legacy, port, **kwargs))


def _paths(legacy, port, facet="state_diff"):
    left, right = oracle.masked_view(legacy), oracle.masked_view(port)
    return {p for p, _l, _r in oracle.differing_paths(left[facet], right[facet])}


def _op_uuid(n, serial):
    return "{0:08x}-0000-4000-8000-{1:012x}".format(n, serial)


def _brief(write):
    """(table, op, row, the status the write left) of a masked journal line."""
    status = None
    if "image" in write:
        status = write["image"].get("status")
    elif "status" in write.get("changed", {}):
        status = write["changed"]["status"][1]
    return (write["table"], write["op"], write.get("row"), status)


def _shape(obs, facet="journal"):
    view = oracle.masked_view(obs)
    journal = view["gap"]["journal"] if facet == "gap" else view["journal"]
    return [[_brief(write) for write in txn] for txn in journal]


SYNC_PUT_SHAPE = [
    [("fabric_operations", "INSERT", OP1, "pending")],
    [("fabric_operations", "UPDATE", OP1, "running")],
    [
        ("quotas", "UPDATE", TARGET, None),
        ("fabric_operations", "UPDATE", OP1, "succeeded"),
    ],
]

_T = "quotas.changed." + TARGET
_OP = "fabric_operations.added." + OP1
_JOB = "job_queue.added." + JOB1


# --------------------------------------------------------------------------
# strict values
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "a, b",
    [
        (7, 7.0),
        (1, True),
        (0, False),
        (0.3, 0.30000000000000004),
        (0.0, -0.0),
        (10000000000000000, 1e16),
        ({"quota_used": 7}, {"quota_used": 7.0}),
        ([1, 2], [2, 1]),
        ({"a": [7]}, {"a": [7.0]}),
        (None, 0),
        ("7", 7),
        (None, oracle.JSON_NULL),
    ],
)
def test_strict_keeps_apart_what_python_equality_merges(a, b):
    assert not oracle.strict_equal(a, b)
    assert oracle.strict_equal(a, a) and oracle.strict_equal(b, b)


def test_strict_is_insensitive_to_key_order_and_to_equal_copies():
    assert oracle.strict_equal({"a": 1, "b": [2.5]}, {"b": [2.5], "a": 1})
    assert oracle.strict_equal(FIXED, datetime(2026, 1, 1, tzinfo=UTC))
    assert oracle.strict_equal(float("nan"), float("nan"))


# --------------------------------------------------------------------------
# what the snapshot and the journal image cover
# --------------------------------------------------------------------------


def test_snapshot_and_journal_image_read_every_model_column_of_the_three_tables():
    """A column added to one of the three models and not to the oracle is a
    column a port may get wrong unseen -- at rest, or in a state only the
    journal holds. ``id`` orders the rows and rides as ``_id``; ``uuid``
    keys them; ``xmin`` rides as ``_txn`` (the snapshot only)."""
    from swagger_server.database.models.job_queue import JobQueue
    from swagger_server.database.models.operations import FabricOperation
    from swagger_server.database.models.quotas import FabricQuotas

    models = {
        "quotas": FabricQuotas,
        "fabric_operations": FabricOperation,
        "job_queue": JobQueue,
    }
    assert set(models) == set(oracle.TABLES)
    assert oracle.TABLES == ("quotas", "fabric_operations", "job_queue")
    assert oracle.IMAGE_TABLES == oracle.TABLES + ("service_tokens",)
    for table, model in models.items():
        assert model.__tablename__ == table
        columns = list(model.__table__.columns)
        model_columns = {c.name for c in columns} - {"id", "uuid"}
        assert set(oracle.COLUMNS[table]) == model_columns | {ID, TXN}, table
        assert set(oracle.IMAGE_COLUMNS[table]) == model_columns | {ID}, table
        # ... and the image really is built from every one of them
        document = {c.name: None for c in columns}
        document.update(id=5, uuid="u")
        assert set(oracle.row_image(table, document)) == model_columns | {ID}, table
        sql = oracle._SQL[table]
        assert sql.startswith("select uuid, id, xmin::text, "), sql
        assert sql.endswith(" from {0} order by id".format(table)), sql
        assert " where " not in sql  # every row: no project, no type filter

        def of_type(name):
            return {c.name for c in columns if c.type.__class__.__name__ == name}

        assert set(oracle.STAMP_COLUMNS[table]) == of_type("DateTime"), table
        assert set(oracle.JSON_COLUMNS[table]) == of_type("JSONB"), table
        assert set(oracle.FLOAT_COLUMNS.get(table, ())) == of_type("Float"), table
        # each JSON column's jsonb_typeof is read too, after the columns
        typeofs = "".join(
            ", jsonb_typeof({0})".format(c) for c in oracle.JSON_COLUMNS[table]
        )
        assert sql.endswith(typeofs + " from {0} order by id".format(table)), sql
        for column, base in oracle.OFFSET_BASES.get(table, {}).items():
            assert {column, base} <= set(oracle.STAMP_COLUMNS[table])
    from swagger_server.database.models.service_tokens import ServiceToken

    assert ServiceToken.__tablename__ == "service_tokens"
    assert "last_used_at" in {c.name for c in ServiceToken.__table__.columns}
    assert oracle.STAMP_COLUMNS["service_tokens"] == ("last_used_at",)


def test_row_image_types_a_journaled_row_as_the_snapshot_reads_it():
    """``to_jsonb(row)`` renders a stamp as text, 50.0 as 50 and both nulls
    as null; the image must say what the snapshot would."""
    document = {
        "id": 232,
        "uuid": TARGET,
        "project_uuid": PROJECT,
        "resource_type": "p4",
        "resource_unit": "hours",
        "quota_limit": 50,
        "quota_used": 7.5,
        "created_at": "2026-01-01T00:00:00+00:00",
        "updated_at": "2026-11-20T00:46:04.48762+00:00",
        "a_column_the_oracle_does_not_know": "ignored until the pin above is red",
    }
    image = oracle.row_image("quotas", document)
    assert image == {
        "project_uuid": PROJECT,
        "resource_type": "p4",
        "resource_unit": "hours",
        "quota_limit": 50.0,
        "quota_used": 7.5,
        "created_at": FIXED,
        "updated_at": datetime(2026, 11, 20, 0, 46, 4, 487620, tzinfo=UTC),
        ID: 232,
    }
    assert isinstance(image["quota_limit"], float)
    assert oracle.row_image("quotas", None) is None

    op = dict.fromkeys(oracle.IMAGE_COLUMNS["fabric_operations"][:-1])
    op.update(id=7, uuid="o", request_json={"quota_used": 7}, attempts="n/a")
    image = oracle.row_image("fabric_operations", op, ["error_json"])
    assert image["error_json"] is None  # the trigger said SQL NULL
    assert image["result_json"] == oracle.JSON_NULL  # it did not: a JSON null
    assert image["request_json"] == {"quota_used": 7}
    assert isinstance(image["request_json"]["quota_used"], int)
    assert image["lock_owner"] is None and image["updated_at"] is None
    assert "attempts" not in image and image[ID] == 7

    # a token row: every column it has, the stamp typed
    token = {
        "id": 3,
        "uuid": TOKEN_ROW,
        "name": "n",
        "last_used_at": "2026-01-01T00:00:00+00:00",
    }
    assert oracle.row_image("service_tokens", token) == {
        "name": "n",
        "last_used_at": FIXED,
        ID: 3,
    }


class _FakeResult:
    def __init__(self, rows):
        self.rows = rows

    def all(self):
        return self.rows

    def scalar(self):
        return self.rows[0][0] if self.rows else None

    def scalars(self):
        return _FakeResult([row[0] for row in self.rows])

    def one(self):
        assert len(self.rows) == 1, self.rows
        return self.rows[0]


class _FakeDb:
    """Answers the oracle's own SQL from canned rows and records every
    statement: ``snapshot_quotas_state`` and the journal DDL without a
    database."""

    def __init__(self, tables=None, journal=None, installed=True, public=(), jsonb=()):
        self.tables = tables or {t: [] for t in oracle.TABLES}
        self.journal, self.installed, self.public = journal or [], installed, public
        self.jsonb = jsonb
        self.pending = []  # txids in flight at the snapshot (the cursor's half)
        self.fail_on = None
        self.statements = []
        self.commits = self.rollbacks = 0
        self.session = self

    def execute(self, statement, params=None):
        sql = str(statement)
        self.statements.append(sql)
        if self.fail_on and sql.startswith(self.fail_on):
            raise Exception(
                "(psycopg2.errors.LockNotAvailable) canceling statement due to"
                " lock timeout\n[SQL: ...]"
            )
        for table in oracle.TABLES:
            if sql == oracle._SQL[table]:
                return _FakeResult(self.tables[table])
        if sql == oracle._JOURNAL_INSTALLED_SQL:
            return _FakeResult([(self.installed,)])
        if sql == oracle._JOURNAL_SEQ_SQL:
            top = max([r[0] for r in self.journal] or [0])
            return _FakeResult([(top, list(self.pending))])
        if sql == oracle._JOURNAL_SQL:
            return _FakeResult(
                [
                    r
                    for r in self.journal
                    if r[0] > params["since"] or r[1] in params["pending"]
                ]
            )
        if sql == oracle._JOURNAL_TABLES_SQL:
            return _FakeResult([(name,) for name in self.public])
        if sql == oracle._JOURNAL_JSONB_SQL:
            return _FakeResult(list(self.jsonb))
        if sql == "select clock_timestamp()":
            return _FakeResult([(FIXED,)])
        return _FakeResult([])

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1


class _FakeApp:
    @staticmethod
    def app_context():
        class _Context:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        return _Context()


def _op_tuple(uuid, row_id, xmin, error_json=None, error_typeof=None):
    values = ["quotas_update", "quotas", TARGET, None, None, "succeeded", None]
    values += [{"quota_used": 7.5}, {"http_status": 200}, error_json, None, None]
    values += [FIXED, FIXED]
    return (uuid, row_id, xmin, *values, "object", "object", error_typeof)


_JOURNAL_ROW = (
    7,
    55,
    FIXED,
    "quotas",
    "DELETE",
    None,
    {"id": 5, "uuid": TARGET},
    None,
    [],
)


def test_snapshot_keys_rows_by_uuid_with_their_id_their_xmin_and_json_nulls():
    quota = (PROJECT, "core", "hours", 1000.0, 250.5, FIXED, FIXED)
    db = _FakeDb(
        tables={
            "quotas": [(TARGET, 5, "801", *quota), (TARGET, 9, "802", *quota)],
            "fabric_operations": [
                _op_tuple("op-sql-null", 3, "803"),
                _op_tuple("op-json-null", 4, "804", error_typeof="null"),
            ],
            "job_queue": [],
        },
        journal=[_JOURNAL_ROW],
    )
    state = oracle.snapshot_quotas_state(db, _FakeApp(), journal_since=3)
    assert list(state["quotas"]) == [TARGET, TARGET + "#2"]  # Q6: both kept
    assert state["quotas"][TARGET][ID] == 5 and state["quotas"][TARGET][TXN] == "801"
    assert state["quotas"][TARGET + "#2"][ID] == 9
    assert state["quotas"][TARGET + "#2"][TXN] == "802"
    assert set(state["quotas"][TARGET]) == set(oracle.COLUMNS["quotas"])
    ops = state["fabric_operations"]
    assert set(ops["op-sql-null"]) == set(oracle.COLUMNS["fabric_operations"])
    assert ops["op-sql-null"]["error_json"] is None
    assert ops["op-json-null"]["error_json"] is oracle.JSON_NULL
    assert ops["op-json-null"]["request_json"] == {"quota_used": 7.5}
    assert ops["op-json-null"]["updated_at"] == FIXED
    meta = state[oracle.META]
    assert meta["db_clock"] == FIXED and meta["journal_seq"] == 7
    assert meta["journal"] == [dict(zip(oracle._JOURNAL_COLUMNS, _JOURNAL_ROW))]
    assert oracle._JOURNAL_COLUMNS == (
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
    assert db.rollbacks == 1 and db.commits == 0  # read-only
    # one snapshot for every read (review of #356, finding 2)
    assert db.statements[0] == "set transaction isolation level repeatable read"
    assert meta["journal_pending"] == ()

    # asked for no slice: the journal's position, no rows
    state = oracle.snapshot_quotas_state(db, _FakeApp())
    assert state[oracle.META]["journal"] is None
    assert state[oracle.META]["journal_seq"] == 7
    # no journal installed: neither
    state = oracle.snapshot_quotas_state(_FakeDb(installed=False), _FakeApp(), 0)
    assert state[oracle.META]["journal_seq"] is None
    assert state[oracle.META]["journal"] is None


def test_the_journal_cursor_carries_the_transactions_in_flight():
    """Review of #356, finding 1: ``seq`` is allocated at INSERT, so a line
    with a seq at or below the cursor can still commit later. The cursor
    carries the snapshot's in-flight txids, and the next read takes them
    whatever their seq; a cursor of ``max(seq)`` alone would drop them."""
    early = (2, 900) + _JOURNAL_ROW[2:]  # T1: low seq, committed late
    late = (7, 901) + _JOURNAL_ROW[2:]  # T2: high seq, already committed
    db = _FakeDb(journal=[late])
    db.pending = [900]
    first = oracle.snapshot_quotas_state(db, _FakeApp())
    assert first[oracle.META]["journal_seq"] == 7
    assert first[oracle.META]["journal_pending"] == (900,)
    db.journal, db.pending = [early, late], []
    second = oracle.snapshot_quotas_state(
        db,
        _FakeApp(),
        first[oracle.META]["journal_seq"],
        first[oracle.META]["journal_pending"],
    )
    assert [row["seq"] for row in second[oracle.META]["journal"]] == [2]
    assert "txid = any(" in oracle._JOURNAL_SQL
    assert "pg_snapshot_xip(pg_current_snapshot())" in oracle._JOURNAL_SEQ_SQL


def test_observe_refuses_a_database_without_the_journal_unless_told_to():
    db = _FakeDb(installed=False)
    with pytest.raises(RuntimeError, match="install_journal"):
        oracle.observe(db, lambda: None, flask_app=_FakeApp())
    obs = oracle.observe(db, lambda: None, flask_app=_FakeApp(), journal=False)
    assert obs.journal is None
    obs = oracle.observe(_FakeDb(), lambda: None, flask_app=_FakeApp())
    assert obs.journal == []
    # journal=False reads no journal row even where one is installed
    db = _FakeDb(journal=[_JOURNAL_ROW])
    obs = oracle.observe(db, lambda: None, flask_app=_FakeApp(), journal=False)
    assert obs.journal is None and oracle._JOURNAL_SQL not in db.statements
    carried = oracle.observe(
        db, lambda: None, flask_app=_FakeApp(), journal=False, carry=obs
    )
    assert carried.journal is None and oracle._JOURNAL_SQL not in db.statements
    assert carried.gap == {"state_diff": {}, "journal": []}


def test_observe_with_carry_reads_the_journal_since_the_carried_step_ended():
    db = _FakeDb(journal=[_JOURNAL_ROW])
    first = oracle.observe(db, lambda: None, flask_app=_FakeApp())
    assert first.at_rest[oracle.META]["journal_seq"] == 7
    db.journal.append((8, 56, FIXED, "people", "INSERT", {"id": 1}, None, [], None))
    second = oracle.observe(db, lambda: None, flask_app=_FakeApp(), carry=first)
    assert second.gap["journal"] == [[{"table": "people", "op": "INSERT"}]]
    assert second.journal == []  # the step itself wrote nothing


def test_journal_sql_is_what_this_module_was_reviewed_against():
    """A fake session cannot run SQL, so these pin the TEXT; that the text
    does what it says is the live module's to show (each has a case there).
    A mutation of any of them must be red here and is behaviourally red in
    the live column of the mutation run."""
    assert oracle._JOURNAL_TABLES_SQL == (
        "select tablename from pg_tables where schemaname = 'public'"
        " and tablename <> '_quotas_oracle_journal' order by tablename"
    )
    assert oracle._JOURNAL_SEQ_SQL == (
        "select coalesce(max(seq), 0),"
        " array(select x::text::bigint"
        " from pg_snapshot_xip(pg_current_snapshot()) x order by 1)"
        " from _quotas_oracle_journal"
    )
    assert oracle._JOURNAL_SQL == (
        "select seq, txid, txts, tbl, op, new_json, old_json, new_nulls, old_nulls"
        " from _quotas_oracle_journal"
        " where seq > :since or txid = any(cast(:pending as bigint[]))"
        " order by seq"
    )
    assert oracle._JOURNAL_INSTALLED_SQL == (
        "select to_regclass('public._quotas_oracle_journal') is not null"
    )
    assert oracle._JOURNAL_JSONB_SQL == (
        "select table_name, column_name from information_schema.columns"
        " where table_schema = 'public' and data_type = 'jsonb'"
        " order by table_name, ordinal_position"
    )
    assert oracle._JOURNAL_UNINSTALL_SQL == (
        "drop function if exists _quotas_oracle_journal_fn() cascade",
        "drop table if exists _quotas_oracle_journal",
    )
    assert oracle._LOCK_TIMEOUT_SQL == "set local lock_timeout = '{0}ms'"
    assert (oracle.JOURNAL_TABLE, oracle.JOURNAL_FUNCTION, oracle.JOURNAL_TRIGGER) == (
        "_quotas_oracle_journal",
        "_quotas_oracle_journal_fn",
        "_quotas_oracle_journal_trg",
    )
    table, function = oracle._JOURNAL_DDL
    assert table.startswith("create table _quotas_oracle_journal (seq bigserial")
    for column in (
        "txid bigint",
        "txts timestamptz",
        "new_json jsonb",
        "old_json jsonb",
    ):
        assert column in table
    # what makes the journal a journal of COMMITTED writes, per transaction,
    # holding the row that was written (or that left)
    assert function.count("txid_current(), transaction_timestamp(), tg_table_name") == 4
    assert "to_jsonb(new), new_nulls);" in function
    assert "to_jsonb(new), to_jsonb(old), new_nulls, old_nulls);" in function
    assert "to_jsonb(old), old_nulls);" in function
    assert "if tg_op = 'TRUNCATE' then" in function
    assert (
        "execute format('select ($1).%I is null', col) into is_null using new;"
        in function
    )
    assert (
        "execute format('select ($1).%I is null', col) into is_null using old;"
        in function
    )
    assert function.count("return null;") == 2  # AFTER triggers: no row changed


def test_journal_ddl_is_a_row_and_a_truncate_trigger_per_table_under_a_lock_timeout():
    db = _FakeDb(
        public=("fabric_operations", "people", "quotas"),
        jsonb=(
            ("fabric_operations", "request_json"),
            ("fabric_operations", "result_json"),
            ("job_queue", "payload_json"),
        ),
    )
    tables = oracle.install_journal(db, _FakeApp())
    assert tables == ["fabric_operations", "people", "quotas"]  # every table
    timeout = "set local lock_timeout = '5000ms'"
    assert oracle.DEFAULT_LOCK_TIMEOUT_MS == 5000
    ddl = [s for s in db.statements if s.startswith(("create", "drop", "set"))]
    # starts clean: leftovers of a killed run are dropped first
    assert ddl[:3] == [timeout, *oracle._JOURNAL_UNINSTALL_SQL]
    assert ddl[3:6] == [timeout, *oracle._JOURNAL_DDL]
    assert ddl[6:] == [
        "create trigger _quotas_oracle_journal_trg after insert or update or delete"
        ' on "fabric_operations" for each row execute function'
        " _quotas_oracle_journal_fn('request_json', 'result_json')",
        "create trigger _quotas_oracle_journal_trg_truncate after truncate"
        ' on "fabric_operations" for each statement execute function'
        " _quotas_oracle_journal_fn()",
        "create trigger _quotas_oracle_journal_trg after insert or update or delete"
        ' on "people" for each row execute function _quotas_oracle_journal_fn()',
        "create trigger _quotas_oracle_journal_trg_truncate after truncate"
        ' on "people" for each statement execute function _quotas_oracle_journal_fn()',
        "create trigger _quotas_oracle_journal_trg after insert or update or delete"
        ' on "quotas" for each row execute function _quotas_oracle_journal_fn()',
        "create trigger _quotas_oracle_journal_trg_truncate after truncate"
        ' on "quotas" for each statement execute function _quotas_oracle_journal_fn()',
    ]
    assert db.commits == 2

    db = _FakeDb()
    oracle.uninstall_journal(db, _FakeApp(), lock_timeout_ms=250)
    assert db.statements == [
        "set local lock_timeout = '250ms'",
        *oracle._JOURNAL_UNINSTALL_SQL,
    ]
    assert db.commits == 1


@pytest.mark.parametrize("call", [oracle.install_journal, oracle.uninstall_journal])
def test_a_lock_the_journal_cannot_take_fails_fast_and_names_the_likely_cause(call):
    db = _FakeDb()
    db.fail_on = "drop function"
    with pytest.raises(RuntimeError) as failure:
        call(db, _FakeApp(), lock_timeout_ms=250)
    message = str(failure.value)
    assert "250 ms" in message and "idle in a transaction" in message
    assert "ACCESS EXCLUSIVE" in message and "lock timeout" in message
    assert db.commits == 0 and db.rollbacks == 1
    # any other failure is not dressed up as a lock problem
    db = _FakeDb()
    db.execute = lambda statement, params=None: (_ for _ in ()).throw(KeyError("boom"))
    with pytest.raises(KeyError):
        call(db, _FakeApp())


def test_duplicate_uuid_rows_are_keyed_apart_and_never_overwrite():
    rows = {}
    keys = []
    for _ in range(3):
        key = oracle.row_key(rows, TARGET)
        rows[key] = {}
        keys.append(key)
    assert keys == [TARGET, TARGET + "#2", TARGET + "#3"]


# --------------------------------------------------------------------------
# diff_state
# --------------------------------------------------------------------------


def test_unchanged_world_diffs_to_empty():
    stack = Stack(1)
    assert oracle.diff_state(stack.snapshot(), stack.snapshot()) == {}


def test_diff_names_added_removed_and_changed_rows_per_table():
    stack = Stack(1)
    before = stack.snapshot()
    stack.state["quotas"][TARGET]["quota_used"] = 7.5
    del stack.state["quotas"][BYSTANDER]
    stack.insert("fabric_operations", "op-a", stack.op_row())
    stack.insert("job_queue", "job-a", {c: None for c in oracle.COLUMNS["job_queue"]})
    diff = oracle.diff_state(before, stack.snapshot())
    assert set(diff) == set(oracle.TABLES)
    assert diff["quotas"]["changed"] == {TARGET: {"quota_used": (250.5, 7.5)}}
    assert set(diff["quotas"]["removed"]) == {BYSTANDER}
    assert set(diff["fabric_operations"]) == {"added"}
    assert set(diff["fabric_operations"]["added"]) == {"op-a"}
    assert set(diff["job_queue"]["added"]) == {"job-a"}


def test_diff_sees_an_integer_where_a_float_was_and_a_rewrite_with_equal_values():
    stack = Stack(1)
    stack.insert(
        "fabric_operations",
        "op-a",
        stack.op_row(request_json=_put_request_json(quota_used=7.0)),
    )
    before = stack.snapshot()
    # 7 == 7.0 in Python; on the worker one is applied and the other is not
    stack.state["fabric_operations"]["op-a"]["request_json"]["quota_used"] = 7
    stack.state["quotas"][TARGET][TXN] = "999"  # rewritten, values equal
    stack.state["quotas"][BYSTANDER][ID] = 77  # re-made under its uuid
    diff = oracle.diff_state(before, stack.snapshot())
    assert set(diff["fabric_operations"]["changed"]["op-a"]) == {"request_json"}
    assert diff["quotas"]["changed"] == {
        TARGET: {TXN: ("700", "999")},
        BYSTANDER: {ID: (2, 77)},
    }
    assert oracle.without_columns(diff) == {
        "fabric_operations": diff["fabric_operations"]
    }
    assert oracle.without_columns(diff, (TXN,))["quotas"] == {
        "changed": {BYSTANDER: {ID: (2, 77)}}
    }


def test_diff_tells_a_json_null_from_sql_null():
    stack = Stack(1)
    stack.insert("fabric_operations", "op-a", stack.op_row())
    before = stack.snapshot()
    stack.state["fabric_operations"]["op-a"]["error_json"] = oracle.JSON_NULL
    diff = oracle.diff_state(before, stack.snapshot())
    assert diff["fabric_operations"]["changed"]["op-a"] == {
        "error_json": (None, oracle.JSON_NULL)
    }
    obs = oracle.build_observation(before, stack.snapshot(), (200, b""))
    masked = oracle.mask_state_diff(obs.state_diff, obs.ledger)
    assert masked["fabric_operations"]["changed"]["op-a"]["error_json"] == (
        None,
        "null",
    )
    # and a JSON null is not the JSON string "null" either
    stack.state["fabric_operations"]["op-a"]["error_json"] = "null"
    obs = oracle.build_observation(before, stack.snapshot(), (200, b""))
    masked = oracle.mask_state_diff(obs.state_diff, obs.ledger)
    assert masked["fabric_operations"]["changed"]["op-a"]["error_json"][1] == '"null"'


def test_without_columns_keeps_added_and_removed_rows_whole():
    stack = Stack(1)
    before = stack.snapshot()
    stack.insert("quotas", "q-new", _quota())
    stack.state["quotas"][TARGET][TXN] = "999"
    diff = oracle.diff_state(before, stack.snapshot())
    kept = oracle.without_columns(diff)
    assert set(kept) == {"quotas"} and set(kept["quotas"]) == {"added"}
    assert set(kept["quotas"]["added"]["q-new"]) == set(oracle.COLUMNS["quotas"])


# --------------------------------------------------------------------------
# parity: two runs of one case
# --------------------------------------------------------------------------


def test_two_runs_of_a_case_are_parity_although_every_generated_value_differs():
    for case in ("sync_put", "sync_delete", "post"):
        legacy, port = getattr(Stack(1), case)(), getattr(Stack(2), case)()
        assert legacy.state_diff != port.state_diff
        assert legacy.journal != port.journal
        assert oracle.compare_observations(legacy, port) == [], case
    for left, right in zip(Stack(1).async_put(), Stack(2).async_put()):
        assert left.state_diff != right.state_diff
        assert oracle.compare_observations(left, right) == []
    # ... and a database clock skewed the other way changes nothing
    skewed = Stack(2, db_skew=timedelta(seconds=-40)).async_put()
    for left, right in zip(Stack(1).async_put(), skewed):
        assert oracle.compare_observations(left, right) == []


def test_masked_diff_drops_no_row_no_column_and_no_null():
    obs = Stack(1).async_put()[0]
    masked = oracle.mask_state_diff(obs.state_diff, obs.ledger)
    for table in ("fabric_operations", "job_queue"):
        ((_key, row),) = masked[table]["added"].items()
        assert set(row) == set(oracle.COLUMNS[table])
    op = masked["fabric_operations"]["added"][OP1]
    assert op["updated_at"] is None and op["lock_expires_at"] is None
    assert op["result_json"] is None and op["lock_owner"] is None


def test_sync_put_renders_as_the_live_module_measures_it():
    obs = Stack(1).sync_put()
    view = oracle.masked_view(obs)
    together = oracle.txn_token("quotas", TARGET)
    assert together == "<txn:quota/{0}>".format(TARGET)
    assert view["state_diff"]["quotas"] == {
        "changed": {
            TARGET: {
                "quota_used": (250.5, 7.5),
                "updated_at": (oracle.OLD_STAMP, Q_UPDATED),
                TXN: (oracle.OLD_TXN, together),
            }
        }
    }
    op = view["state_diff"]["fabric_operations"]["added"][OP1]
    assert op[TXN] == together
    assert op[ID] == "<id:<new-op-1>>"
    assert op["created_at"] == OP_CREATED
    # the second value updated_at held: the first was the lease's
    assert op["updated_at"] == OP_ENDED
    request_json = (
        '{"project_uuid": null, "quota_limit": null, "quota_used": 7.5,'
        ' "resource_type": null, "resource_unit": null}'
    )
    assert op["request_json"] == request_json
    assert _shape(obs) == SYNC_PUT_SHAPE
    admit, lease, terminal = view["journal"]
    # the admitted row, whole: every column the snapshot reads, and its id
    assert admit[0]["image"] == {
        "operation_type": "quotas_update",
        "resource_type": "quotas",
        "resource_uuid": TARGET,
        "requested_by_uuid": PERSON,
        "idempotency_key": None,
        "status": "pending",
        "current_step": None,
        "request_json": request_json,
        "result_json": None,
        "error_json": None,
        "lock_owner": None,
        "lock_expires_at": None,
        "created_at": OP_CREATED,
        "updated_at": None,
        ID: "<id:<new-op-1>>",
    }
    assert set(admit[0]["image"]) == set(oracle.IMAGE_COLUMNS["fabric_operations"])
    # the lease: what changed, old -> new, the expiry as an offset from the
    # line's own updated_at
    assert lease[0]["changed"] == {
        "status": ("pending", "running"),
        "lock_owner": (None, API),
        "lock_expires_at": (None, OP_STARTED[:-1] + "+300.0s>"),
        "updated_at": (None, OP_STARTED),
    }
    assert terminal[0] == {
        "table": "quotas",
        "op": "UPDATE",
        "row": TARGET,
        "changed": {
            "quota_used": (250.5, 7.5),
            "updated_at": (oracle.OLD_STAMP, Q_UPDATED),
        },
    }
    assert terminal[1]["changed"] == {
        "status": ("running", "succeeded"),
        "result_json": (None, '{"http_status": 200, "response_body": {"status": 200}}'),
        "lock_owner": (API, None),
        "lock_expires_at": (OP_STARTED[:-1] + "+300.0s>", None),
        "updated_at": (OP_STARTED, OP_ENDED),
    }
    assert view["gap"] == {"state_diff": {}, "journal": []}
    assert view["stamp_order"] == {
        "app": [OP_STARTED, Q_UPDATED, OP_ENDED],
        "db": [OP_CREATED],
    }
    assert view["metrics_lines"] == [
        "INFO Quotas operation opn:<new-op-1> quotas_update succeeded by usr:" + PERSON
    ]


# --------------------------------------------------------------------------
# the write journal
# --------------------------------------------------------------------------


def _journal_row(seq, txid, table, op, **extra):
    base = dict.fromkeys(oracle._JOURNAL_COLUMNS)
    base.update(seq=seq, txid=txid, table=table, op=op)
    base.update(extra)
    return base


def test_journal_groups_writes_by_transaction_in_first_write_order():
    quota = {"id": 5, "uuid": "q", "quota_limit": 1, "quota_used": 2}
    grouped = oracle.group_journal(
        [
            # transaction 90 wrote first although its id is the higher one
            _journal_row(1, 90, "quotas", "INSERT", new=quota),
            _journal_row(2, 51, "quotas", "DELETE", old=quota),
            # transaction 90 writes again after 51 began: still its group
            _journal_row(
                3, 90, "quotas", "UPDATE", new=dict(quota, quota_used=3), old=quota
            ),
            _journal_row(4, 52, "domain_events", "INSERT", new={"id": 1, "uuid": "e"}),
            _journal_row(5, 52, "quotas", "TRUNCATE"),
        ]
    )
    assert [[(w["table"], w["op"], w.get("row")) for w in txn] for txn in grouped] == [
        [("quotas", "INSERT", "q"), ("quotas", "UPDATE", "q")],
        [("quotas", "DELETE", "q")],
        # the tripwire: any other table is its name and the operation, no
        # more; and a TRUNCATE has no row
        [("domain_events", "INSERT", None), ("quotas", "TRUNCATE", None)],
    ]
    assert grouped[2] == [
        {"table": "domain_events", "op": "INSERT"},
        {"table": "quotas", "op": "TRUNCATE"},
    ]
    insert, update = grouped[0]
    assert insert["old"] is None and insert["new"]["quota_used"] == 2.0
    assert (update["old"]["quota_used"], update["new"]["quota_used"]) == (2.0, 3.0)
    assert oracle.changed_columns(update) == ["quota_used"]
    assert grouped[1][0]["new"] is None and grouped[1][0]["old"][ID] == 5
    assert oracle.group_journal([]) == []


def test_journal_lines_are_masked_like_the_state_diff():
    accepted, drained = Stack(1).async_put()
    assert _shape(accepted) == [
        [
            ("fabric_operations", "INSERT", OP1, "pending"),
            ("job_queue", "INSERT", JOB1, "queued"),
        ]
    ]
    job = oracle.masked_view(accepted)["journal"][0][1]["image"]
    assert job["resource_key"] == OP1
    assert job["payload_json"] == '{"operation_uuid": "<new-op-1>"}'
    assert job["enqueued_at"] == OP_CREATED and job[ID] == "<id:<new-job-1>>"
    assert set(job) == set(oracle.IMAGE_COLUMNS["job_queue"])

    assert _shape(drained) == [
        [("job_queue", "UPDATE", JOB1, "claimed")],
        [("fabric_operations", "UPDATE", OP1, "running")],
        [
            ("quotas", "UPDATE", TARGET, None),
            ("fabric_operations", "UPDATE", OP1, "succeeded"),
        ],
        [("job_queue", "UPDATE", JOB1, "succeeded")],
    ]
    claim, lease, _terminal, done = oracle.masked_view(drained)["journal"]
    assert claim[0]["changed"] == {
        "status": ("queued", "claimed"),
        "attempts": (0, 1),
        "locked_by": (None, WORKER),
        "locked_until": (None, "<step+300s>"),
    }
    assert lease[0]["changed"]["lock_owner"] == (None, WORKER)
    assert done[0]["changed"]["locked_until"] == ("<step+300s>", None)
    assert oracle.mask_journal(None, drained.ledger) is None


def test_m1_delete_commit_split_from_the_terminal_transition():
    """A deleted row has no xmin: at rest the split DELETE is identical.
    Only the journal has the transaction the row left in."""
    legacy, port = Stack(1).sync_delete(), Stack(2).sync_delete(split_commit=True)
    assert (
        oracle.masked_view(legacy)["state_diff"]
        == oracle.masked_view(port)["state_diff"]
    )
    assert _names(legacy, port) == ["journal"]
    assert _shape(legacy)[2] == [
        ("quotas", "DELETE", BYSTANDER, None),
        ("fabric_operations", "UPDATE", OP1, "succeeded"),
    ]
    assert _shape(port)[2:] == [
        [("quotas", "DELETE", BYSTANDER, None)],
        [("fabric_operations", "UPDATE", OP1, "succeeded")],
    ]
    # the row that left, whole
    gone = oracle.masked_view(legacy)["journal"][2][0]["image"]
    assert gone["quota_used"] == 8.0 and gone[ID] == oracle.OLD_ID
    assert set(gone) == set(oracle.IMAGE_COLUMNS["quotas"])


def test_s1_everything_in_one_transaction_and_the_lease_it_never_commits():
    legacy = Stack(1).sync_put()
    port = Stack(2).sync_put(one_transaction=True)
    assert (
        oracle.masked_view(legacy)["state_diff"]
        == oracle.masked_view(port)["state_diff"]
    )
    assert _names(legacy, port) == ["journal"]
    assert len(oracle.masked_view(port)["journal"]) == 1

    port = Stack(2).sync_put(lease=1)
    assert _names(legacy, port) == ["journal"]
    assert _paths(legacy, port, "journal") == {
        "[1][0].changed.lock_expires_at[1]",
        "[2][1].changed.lock_expires_at[0]",
    }
    for owner in ("bogus-owner", Stack(2).worker):  # no role, the wrong role
        port = Stack(2).sync_put(lease_owner=owner)
        assert _paths(legacy, port, "journal") == {
            "[1][0].changed.lock_owner[1]",
            "[2][1].changed.lock_owner[0]",
        }


@pytest.mark.parametrize("anchor", [timedelta(hours=-1), timedelta(days=365)], ids=str)
def test_review2_m1_a_lease_anchored_to_another_instant(anchor):
    """The lease is 300 s long either way; what is wrong is WHEN it starts:
    an hour ago (committed already expired) or next year. ``updated_at`` of
    the ``running`` row is not a stamp of the step, so neither it nor the
    expiry is masked."""
    legacy = Stack(1).sync_put()
    port = Stack(2).sync_put(lease_anchor=anchor)
    # at rest: only that the terminal stamp is now the FIRST stamp the
    # column held, the lease's not being one
    assert _paths(legacy, port) == {_OP + ".updated_at"}
    assert _names(legacy, port) == ["state_diff", "journal", "stamp_order"]
    assert _paths(legacy, port, "journal") == {
        "[1][0].changed.lock_expires_at[1]",
        "[1][0].changed.updated_at[1]",
        "[2][1].changed.lock_expires_at[0]",
        "[2][1].changed.updated_at[0]",
        # and with the lease's stamp gone, the terminal one is the first
        "[2][1].changed.updated_at[1]",
    }
    started = oracle.masked_view(port)["journal"][1][0]["changed"]["updated_at"][1]
    if anchor < timedelta(0):
        assert isinstance(started, datetime)  # raw
    else:
        assert started == "<step+31536000s>"  # not a stamp of the step either


def test_review2_m2_a_committed_row_with_wrong_content_the_terminal_update_repairs():
    legacy = Stack(1).sync_put()
    for wrong in (
        # (a) nothing to lock on, nothing to replay by, while it runs
        {"resource_uuid": None, "idempotency_key": "another"},
        # (b) another payload and no requester until the end
        {"request_json": {"quota_used": 999.0}, "requested_by_uuid": None},
    ):
        port = Stack(2).sync_put(wrong_until_terminal=wrong)
        assert (
            oracle.masked_view(legacy)["state_diff"]
            == oracle.masked_view(port)["state_diff"]
        )
        assert _names(legacy, port) == ["journal"]
        assert _paths(legacy, port, "journal") == {
            "[0][0].image." + column for column in wrong
        } | {"[2][1].changed." + column for column in wrong}


def test_review2_s2_a_token_stamp_five_hours_ahead_is_not_a_stamp_of_the_step():
    legacy = Stack(1).sync_put(token_stamped=True)
    line = oracle.masked_view(legacy)["journal"][0][0]
    assert line == {
        "table": "service_tokens",
        "op": "UPDATE",
        "row": TOKEN_ROW,
        "changed": {
            "last_used_at": (None, "<t:token/{0}/last_used_at>".format(TOKEN_ROW))
        },
    }
    assert (
        oracle.compare_observations(legacy, Stack(2).sync_put(token_stamped=True)) == []
    )
    port = Stack(2).sync_put(token_stamped=True, token_stamp_off=timedelta(hours=5))
    assert _names(legacy, port) == ["journal", "stamp_order"]
    assert _paths(legacy, port, "journal") == {"[0][0].changed.last_used_at[1]"}
    # never stamped at all: the line is not there
    assert "journal" in _names(legacy, Stack(2).sync_put())


def test_review2_job_claim_lease_of_another_length():
    legacy = Stack(1).async_put()
    port = Stack(2).async_put(claim_lease=1)
    assert oracle.compare_observations(legacy[0], port[0]) == []
    assert _names(legacy[1], port[1]) == ["journal"]
    assert _paths(legacy[1], port[1], "journal") == {
        "[0][0].changed.locked_until[1]",
        "[3][0].changed.locked_until[0]",
    }
    claimed = oracle.masked_view(port[1])["journal"][0][0]["changed"]
    assert claimed["locked_until"] == (None, "<step+1s>")


def test_s5_a_write_to_any_other_table_and_a_truncate_are_journal_lines():
    legacy = Stack(1).sync_put()
    for table in ("domain_events", "email_outbox", "people"):
        port = Stack(2).sync_put(other_tables=[table])
        assert _names(legacy, port) == ["journal"], table
        assert _paths(legacy, port, "journal") == {"[2][2]"}
        # its columns are never read: same-named ones cannot break a cast
        assert oracle.masked_view(port)["journal"][2][2] == {
            "table": table,
            "op": "INSERT",
        }
    port = Stack(2).sync_put(truncated=["email_outbox"])
    assert _names(legacy, port) == ["journal"]
    assert oracle.masked_view(port)["journal"][2][2] == {
        "table": "email_outbox",
        "op": "TRUNCATE",
    }
    port = Stack(2).sync_put(truncated=["quotas"])
    assert _names(legacy, port) == ["journal"]
    assert ("quotas", "TRUNCATE", None, None) in _shape(port)[2]  # no row, no image


def test_review2_s3_order_inside_a_transaction_is_free_across_rows_strict_on_one():
    """Legacy's order of the quota UPDATE and the operation UPDATE in the
    terminal transaction is the ORM's flush order. A port that writes them
    the other way round is parity; the order of the TRANSACTIONS, and of
    two writes to one row, is not free."""
    legacy = Stack(1).sync_put()
    port = Stack(2).sync_put(terminal_order_swapped=True)
    assert [w["table"] for w in port.journal[2]] == ["fabric_operations", "quotas"]
    assert [w["table"] for w in legacy.journal[2]] == ["quotas", "fabric_operations"]
    assert _names(legacy, port) == ["stamp_order"]  # only WHEN each was stamped
    assert oracle.masked_view(legacy)["journal"] == oracle.masked_view(port)["journal"]

    # two writes to the SAME row, swapped
    legacy = Stack(1).sync_put(one_transaction=True)
    port = Stack(2).sync_put(one_transaction=True)
    ops = [
        n for n, w in enumerate(port.journal[0]) if w["table"] == "fabric_operations"
    ]
    assert len(ops) == 3
    swapped = list(port.journal[0])
    swapped[ops[1]], swapped[ops[2]] = swapped[ops[2]], swapped[ops[1]]
    assert _names(legacy, port.with_facets(journal=[swapped])) == ["journal"]
    # two transactions, swapped
    legacy, port = Stack(1).sync_put(), Stack(2).sync_put()
    reordered = [port.journal[1], port.journal[0], port.journal[2]]
    assert _names(legacy, port.with_facets(journal=reordered)) == ["journal"]
    # the canonical order is by table, then by row key
    stack = Stack(2)
    stray = _quota(project_uuid=OTHER_PROJECT)
    port = stack.sync_put(
        strays=[("quotas", "00000000-0000-4000-8000-00000000beef", stray)]
    )
    assert [(w["table"], w["row"]) for w in oracle.masked_view(port)["journal"][2]] == [
        ("quotas", QUOTA1),
        ("quotas", TARGET),
        ("fabric_operations", OP1),
    ]


def test_an_observation_without_a_journal_is_not_parity_with_one_that_has_it():
    legacy, port = Stack(1).sync_put(), Stack(2).sync_put()
    blind = port.with_facets(journal=None)
    assert _names(legacy, blind) == ["journal"]
    assert _names(legacy.with_facets(journal=None), blind) == []
    # and no Ignore reaches it: the difference is the facet itself
    lease = Ignore("journal", "[1][0].changed.lock_owner", "why")
    with pytest.raises(ValueError, match="unused"):
        oracle.compare_observations(legacy, blind, ignore=[lease])


# --------------------------------------------------------------------------
# the gap between two steps of a case
# --------------------------------------------------------------------------


def test_review2_s1_a_write_between_two_steps_is_the_gap_of_the_second():
    def between(stack):
        stack.begin()
        stack.log("domain_events", "INSERT", new={"id": 9, "uuid": "e"})
        stack.update("quotas", BYSTANDER, quota_used=8.5)

    legacy = Stack(1).async_put()
    assert oracle.masked_view(legacy[1])["gap"] == {"state_diff": {}, "journal": []}
    port = Stack(2).async_put(between=between)
    assert oracle.compare_observations(legacy[0], port[0]) == []
    assert _names(legacy[1], port[1]) == ["gap"]
    gap = oracle.masked_view(port[1])["gap"]
    assert gap["state_diff"] == {
        "quotas": {
            "changed": {
                BYSTANDER: {
                    "quota_used": (8.0, 8.5),
                    # not the step's: a placeholder on both sides
                    TXN: (oracle.OLD_TXN, oracle.OLD_TXN),
                }
            }
        }
    }
    assert _shape(port[1], "gap") == [
        [("quotas", "UPDATE", BYSTANDER, None), ("domain_events", "INSERT", None, None)]
    ]
    # the step's own diff and journal do not hold it: it is attributable
    assert (
        oracle.masked_view(port[1])["journal"]
        == oracle.masked_view(legacy[1])["journal"]
    )
    assert BYSTANDER not in port[1].state_diff["quotas"]["changed"]
    # the same gap on both stacks is parity: a deliberate one is not an error
    assert (
        oracle.compare_observations(port[1], Stack(1).async_put(between=between)[1])
        == []
    )
    # a first step has no gap; without carry there is none to see
    assert legacy[0].gap == {"state_diff": {}, "journal": []}
    assert legacy[0].at_rest is not None


# --------------------------------------------------------------------------
# the nine defect classes: no mask hides them
# --------------------------------------------------------------------------


def test_1_quota_changed_without_an_operation_row():
    legacy, port = Stack(1).sync_put(), Stack(2).sync_put(no_op_row=True)
    # the audit line then names an operation that was never born
    assert _names(legacy, port) == [
        "state_diff",
        "journal",
        "stamp_order",
        "metrics_lines",
    ]
    assert _paths(legacy, port) == {"fabric_operations"}


def test_2_operation_succeeded_but_quota_row_unchanged():
    legacy, port = Stack(1).sync_put(), Stack(2).sync_put(quota_untouched=True)
    assert _names(legacy, port) == ["state_diff", "journal", "stamp_order"]
    # the operation row is still there, succeeded, on both
    assert "quotas" in _paths(legacy, port)
    masked = oracle.mask_state_diff(port.state_diff, port.ledger)
    assert masked["fabric_operations"]["added"][OP1]["status"] == "succeeded"


def test_3_failed_operation_row_present_on_one_side_only():
    failed = {
        "status": "failed",
        "result_json": None,
        "error_json": {"http_status": 400, "details": "bad"},
    }

    def refused(stack, **defects):
        return stack.sync_put(quota_untouched=True, op=failed, **defects).with_facets(
            status=400, metrics_lines=[]
        )

    legacy = refused(Stack(1))
    assert oracle.compare_observations(legacy, refused(Stack(2))) == []
    # a port that validates before admission leaves no row ...
    port = refused(Stack(2), no_op_row=True)
    assert _names(legacy, port) == ["state_diff", "journal", "stamp_order"]
    # ... and the converse: legacy leaves none, the port leaves one
    assert _names(port, legacy) == ["state_diff", "journal", "stamp_order"]
    assert _paths(legacy, port) == {"fabric_operations"}
    # failed where legacy says succeeded
    wrong = Stack(2).sync_put(op={"status": "failed"})
    assert _OP + ".status" in _paths(Stack(1).sync_put(), wrong)


def test_4_async_job_missing_while_the_operation_is_pending():
    legacy, port = Stack(1).async_put(), Stack(2).async_put(no_job=True)
    assert _names(legacy[0], port[0]) == ["state_diff", "journal", "stamp_order"]
    assert _paths(legacy[0], port[0]) == {"job_queue"}


def test_4_async_job_committed_apart_from_its_operation():
    legacy = Stack(1).async_put()
    port = Stack(2).async_put(job_committed_apart=True)
    assert _names(legacy[0], port[0]) == ["state_diff", "journal", "stamp_order"]
    # every value is the same; only the transaction and its now() differ
    assert _paths(legacy[0], port[0]) == {_JOB + "._txn", _JOB + ".enqueued_at"}
    job = oracle.mask_state_diff(legacy[0].state_diff, legacy[0].ledger)["job_queue"][
        "added"
    ][JOB1]
    assert job[TXN] == oracle.txn_token("fabric_operations", OP1)
    assert job["enqueued_at"] == OP_CREATED
    assert job["run_after"] == oracle.stamp_token("job_queue", JOB1, "run_after")
    assert len(oracle.masked_view(port[0])["journal"]) == 2


def test_4_sync_commit_split_from_the_terminal_transition():
    legacy, port = Stack(1).sync_put(), Stack(2).sync_put(split_commit=True)
    assert _names(legacy, port) == ["state_diff", "journal"]
    assert _paths(legacy, port) == {_OP + "._txn"}
    # a transaction token names the row it first wrote: two transactions
    # that wrote two rows are two tokens
    masked = oracle.mask_state_diff(port.state_diff, port.ledger)
    assert masked["quotas"]["changed"][TARGET][TXN][1] == "<txn:quota/{0}>".format(
        TARGET
    )
    assert masked["fabric_operations"]["added"][OP1][TXN] == "<txn:op/<new-op-1>>"
    legacy, port = Stack(1).post(), Stack(2).post(split_commit=True)
    assert _paths(legacy, port) == {_OP + "._txn"}


def test_4_terminal_state_mismatch_after_the_drain():
    legacy = Stack(1).async_put()
    for defects, path in (
        ({"drained_job_status": "claimed"}, "job_queue.changed.<new-job-1>.status[1]"),
        (
            {"drained_op_status": "failed"},
            "fabric_operations.changed.<new-op-1>.status[1]",
        ),
    ):
        port = Stack(2).async_put(**defects)
        assert oracle.compare_observations(legacy[0], port[0]) == []
        assert "state_diff" in _names(legacy[1], port[1])
        assert "journal" in _names(legacy[1], port[1])
        assert path in _paths(legacy[1], port[1])


def test_5_wrong_requester_on_the_operation_row():
    legacy = Stack(1).sync_put(op={"requested_by_uuid": None})
    for wrong in (PERSON, TOKEN_ROW):
        port = Stack(2).sync_put(op={"requested_by_uuid": wrong})
        assert _names(legacy, port) == ["state_diff", "journal"]
        assert _paths(legacy, port) == {_OP + ".requested_by_uuid"}


def test_6_same_value_put_that_does_not_bump_updated_at():
    legacy = Stack(1).sync_put(used=250.5)
    masked = oracle.mask_state_diff(legacy.state_diff, legacy.ledger)
    assert set(masked["quotas"]["changed"][TARGET]) == {"updated_at", TXN}
    port = Stack(2).sync_put(used=250.5, no_bump=True)
    assert _names(legacy, port) == ["state_diff", "journal", "stamp_order"]
    assert _paths(legacy, port) == {_T + ".updated_at"}


def test_7_audit_line_missing_extra_or_changed():
    legacy, port = Stack(1).sync_put(), Stack(2).sync_put()
    line = port.metrics_lines[0]
    for lines in (
        [],
        [line, line],
        [line.replace("usr:" + PERSON, "usr:token")],
        [line.replace("succeeded", "failed")],
        [line.replace("INFO ", "DEBUG ", 1)],  # the same message, another level
        ["INFO AUTHN managed-token accepted: class=services", line],
    ):
        assert _names(legacy, port.with_facets(metrics_lines=lines)) == [
            "metrics_lines"
        ], lines
    assert _names(legacy, port.with_facets(console_lines=["boom"])) == ["console_lines"]


@pytest.mark.parametrize("table", oracle.TABLES)
def test_8_stray_row_in_any_of_the_three_tables(table):
    stray = {
        "quotas": _quota(project_uuid=OTHER_PROJECT),
        "fabric_operations": Stack(9).op_row(resource_uuid=BYSTANDER),
        "job_queue": dict.fromkeys(oracle.COLUMNS["job_queue"]),
    }[table]
    legacy = Stack(1).sync_put()
    port = Stack(2).sync_put(
        strays=[(table, "ffffffff-0000-4000-8000-00000000beef", stray)]
    )
    assert _names(legacy, port) == ["state_diff", "journal"]
    (path,) = _paths(legacy, port)
    assert path.startswith(table), path


def test_8_bystander_row_changed_or_removed():
    legacy = Stack(1).sync_put()
    changed, removed = Stack(2), Stack(2)
    port = changed.step(lambda: changed.update("quotas", BYSTANDER, quota_used=8.5))
    assert "quotas" in _paths(legacy.with_facets(state_diff={}), port)
    port = removed.step(lambda: removed.delete("quotas", BYSTANDER))
    assert set(port.state_diff["quotas"]["removed"]) == {BYSTANDER}


def test_9_float_precision_in_the_row_and_in_the_stored_request():
    exact = 0.30000000000000004
    legacy = Stack(1).sync_put(used=exact)
    assert repr(legacy.state_diff["quotas"]["changed"][TARGET]["quota_used"][1]) == (
        "0.30000000000000004"
    )
    port = Stack(2).sync_put(used=exact, stored_used=0.3)
    assert _names(legacy, port) == ["state_diff", "journal"]
    assert _paths(legacy, port) == {_T + ".quota_used[1]"}
    assert _paths(legacy, port, "journal") == {"[2][0].changed.quota_used[1]"}

    port = Stack(2).sync_put(
        used=exact, op={"request_json": _put_request_json(quota_used=0.3)}
    )
    assert _paths(legacy, port) == {_OP + ".request_json"}
    # 7 where 7.0 was stored: equal in Python, a no-op on the worker
    legacy = Stack(1).sync_put(used=7.0)
    port = Stack(2).sync_put(
        used=7.0, op={"request_json": _put_request_json(quota_used=7)}
    )
    assert _paths(legacy, port) == {_OP + ".request_json"}
    # ... in the journal's images too: the UPDATE that put the 7 there
    assert _paths(legacy, port, "journal") == {"[2][1].changed.request_json"}


# --------------------------------------------------------------------------
# born uuids and row ids
# --------------------------------------------------------------------------


def test_born_rows_get_typed_ordinal_tokens_wherever_the_uuid_occurs():
    accepted, _drained = Stack(1).async_put()
    view = oracle.masked_view(accepted)
    assert set(view["state_diff"]["fabric_operations"]["added"]) == {OP1}
    job = view["state_diff"]["job_queue"]["added"][JOB1]
    assert job["resource_key"] == OP1
    assert job["payload_json"] == '{"operation_uuid": "<new-op-1>"}'
    assert view["headers"]["location"] == SERVER + "/admin/operations/<new-op-1>"
    assert b"/admin/operations/<new-op-1>" in view["body"]

    post = Stack(1).post()
    view = oracle.masked_view(post)
    assert set(view["state_diff"]["quotas"]["added"]) == {QUOTA1}
    assert json.loads(view["body"])["uuid"] == QUOTA1
    stored = json.loads(
        view["state_diff"]["fabric_operations"]["added"][OP1]["result_json"]
    )
    assert stored["response_body"]["uuid"] == QUOTA1
    assert _shape(post)[2][0] == ("quotas", "INSERT", QUOTA1, None)


def test_a_row_born_and_gone_within_one_step_is_still_a_born_row():
    stack = Stack(1)
    key = stack.uuid()

    def action():
        stack.begin()
        stack.insert("quotas", key, _quota(project_uuid=OTHER_PROJECT))
        stack.delete("quotas", key)

    obs = stack.step(action)
    assert obs.state_diff == {}
    assert obs.ledger.born["quotas"] == (key,)
    assert _shape(obs) == [
        [("quotas", "INSERT", QUOTA1, None), ("quotas", "DELETE", QUOTA1, None)]
    ]


def test_a_uuid_the_case_did_not_bear_is_never_masked():
    obs = Stack(1).sync_put()
    view = oracle.masked_view(obs)
    op = view["state_diff"]["fabric_operations"]["added"][OP1]
    assert op["resource_uuid"] == TARGET and op["requested_by_uuid"] == PERSON
    assert set(view["state_diff"]["quotas"]["changed"]) == {TARGET}
    assert oracle.mask_text("see " + ELSEWHERE, obs.ledger) == "see " + ELSEWHERE


def test_broken_references_stay_red_under_the_born_uuid_mask():
    legacy = Stack(1).async_put()[0]
    # the job points at something that is not its operation
    port = Stack(2).async_put(resource_key=ELSEWHERE)[0]
    assert _paths(legacy, port) == {_JOB + ".resource_key"}
    assert _paths(legacy, port, "journal") == {"[0][1].image.resource_key"}
    # the Location (and the body's poll link) names another operation
    port = Stack(2).async_put(location_uuid=ELSEWHERE)[0]
    assert _names(legacy, port) == ["body", "headers"]
    # the body names another quota than the one born
    legacy = Stack(1).post()
    port = Stack(2).post(body_uuid=ELSEWHERE)
    assert _names(legacy, port) == ["body", "state_diff", "journal"]
    assert _paths(legacy, port) == {_OP + ".result_json"}


def test_tokens_are_typed_so_one_tables_uuid_cannot_stand_in_for_anothers():
    legacy = Stack(1).post()
    # the operation records ITS OWN uuid where the created quota's belongs
    port = Stack(2).post(body_uuid=_op_uuid(2, 2))
    assert json.loads(oracle.masked_view(port)["body"])["uuid"] == OP1
    assert "body" in _names(legacy, port)
    # a create's resource_uuid is NULL on legacy; the born quota there is named
    port = Stack(2).post(op_resource_uuid=_op_uuid(2, 1))
    assert _paths(legacy, port) == {_OP + ".resource_uuid"}


def test_born_ordinals_follow_id_order_not_uuid_order():
    stack = Stack(1)
    before = stack.snapshot()
    stack.insert(
        "fabric_operations", "ffffffff-0000-4000-8000-000000000001", stack.op_row()
    )
    stack.insert(
        "fabric_operations", "00000000-0000-4000-8000-000000000002", stack.op_row()
    )
    obs = oracle.build_observation(before, stack.snapshot(0), (200, b""))
    assert obs.ledger.uuid_tokens() == {
        "ffffffff-0000-4000-8000-000000000001": "<new-op-1>",
        "00000000-0000-4000-8000-000000000002": "<new-op-2>",
    }


def test_a_born_key_that_is_not_a_uuid4_is_not_masked():
    """A port that mints uuid1s, bare hex or uppercase must not be hidden by
    the mask that forgives a fresh uuid4."""
    legacy = Stack(1).sync_put()
    for odd in (
        "0f3f5b1e7c2a4d9b8e4f1a2b3c4d5e6f",
        "0f3f5b1e-7c2a-1d9b-8e4f-1a2b3c4d5e6f",
        "0F3F5B1E-7C2A-4D9B-8E4F-1A2B3C4D5E6F",
    ):
        stack = Stack(2)
        real = stack.uuid

        def minted(real=real, odd=odd):
            real()
            return odd

        stack.uuid = minted
        port = stack.sync_put()
        assert (
            odd
            in oracle.mask_state_diff(port.state_diff, port.ledger)[
                "fabric_operations"
            ]["added"]
        )
        assert "state_diff" in _names(legacy, port)


def test_s4_row_identity_a_surviving_rows_id_is_compared_a_born_rows_is_a_token():
    legacy = Stack(1).sync_put()
    # the PUT done as insert-copy + delete-old: same uuid, same values
    port = Stack(2).sync_put(remade=True)
    assert "state_diff" in _names(legacy, port)
    assert _T + "._id" in _paths(legacy, port)
    moved = oracle.mask_state_diff(port.state_diff, port.ledger)["quotas"]["changed"][
        TARGET
    ][ID]
    assert moved[0] == oracle.OLD_ID and isinstance(moved[1], int)  # raw: not born

    # a born row's id off the sequence is a token naming the row ...
    legacy = Stack(1).post()
    row = oracle.masked_view(legacy)["state_diff"]["quotas"]["added"][QUOTA1]
    assert row[ID] == "<id:<new-quota-1>>"
    assert oracle.compare_observations(legacy, Stack(2).post()) == []
    # ... and one that is NOT above every id the table held stays raw: a
    # port that places a new row among the old ones changes list order
    port = Stack(2).post(quota_id=0)
    assert _paths(legacy, port) == {"quotas.added.<new-quota-1>._id"}
    assert _paths(legacy, port, "journal") == {"[2][0].image._id"}


def test_carry_keeps_one_token_per_generated_value_across_the_steps_of_a_case():
    accepted, drained = Stack(1).async_put()
    assert drained.ledger.born == accepted.ledger.born
    assert drained.ledger.ids == accepted.ledger.ids
    assert (
        drained.ledger.stamps[: len(accepted.ledger.stamps)] == accepted.ledger.stamps
    )
    assert drained.ledger.txns[: len(accepted.ledger.txns)] == accepted.ledger.txns
    view = oracle.masked_view(drained)
    op = view["state_diff"]["fabric_operations"]["changed"][OP1]
    admitted = oracle.txn_token("fabric_operations", OP1)
    applied = oracle.txn_token("quotas", TARGET)
    assert op[TXN] == (admitted, applied)
    assert view["state_diff"]["quotas"]["changed"][TARGET][TXN] == (
        oracle.OLD_TXN,
        applied,
    )
    job = view["state_diff"]["job_queue"]["changed"][JOB1]
    assert job[TXN] == (admitted, oracle.txn_token("job_queue", JOB1))
    assert view["metrics_lines"] == [
        "INFO Quotas operation opn:<new-op-1> quotas_update succeeded"
    ]
    # the stamps of THIS step only, in time order
    assert view["stamp_order"] == {
        "app": [OP_STARTED, Q_UPDATED, OP_ENDED, "<t:job/<new-job-1>/finished_at>"],
        "db": [],
    }


def test_without_carry_a_later_step_does_not_know_the_earlier_rows():
    stack = Stack(1)
    accepted, drained = stack.async_put()
    alone = drained.with_facets(ledger=oracle.Ledger(window=drained.ledger.window))
    view = oracle.masked_view(alone)
    assert OP1 not in view["state_diff"]["fabric_operations"]["changed"]
    assert "<new-op-1>" not in view["metrics_lines"][0]


# --------------------------------------------------------------------------
# stamps
# --------------------------------------------------------------------------


def test_equal_stamps_share_a_token_and_unequal_ones_do_not():
    legacy = Stack(1).post()
    row = oracle.mask_state_diff(legacy.state_diff, legacy.ledger)["quotas"]["added"][
        QUOTA1
    ]
    assert (
        row["created_at"] == row["updated_at"] == "<t:quota/<new-quota-1>/created_at>"
    )
    port = Stack(2).post(two_nows=True)
    assert _names(legacy, port) == ["state_diff", "journal", "stamp_order"]
    assert _paths(legacy, port) == {"quotas.added.<new-quota-1>.updated_at"}


def test_a_column_that_held_two_stamps_has_two_tokens():
    assert oracle.stamp_token("quotas", "k", "c") == "<t:quota/k/c>"
    assert oracle.stamp_token("quotas", "k", "c", n=2) == "<t:quota/k/c#2>"
    assert oracle.stamp_token("quotas", "k", "c", "db", 3) == "<t.db:quota/k/c#3>"
    obs = Stack(1).sync_put()
    origins = [(origin, n) for _v, origin, _clock, n in obs.ledger.stamps]
    key = obs.ledger.born["fabric_operations"][0]
    assert (("fabric_operations", key, "updated_at"), 1) in origins
    assert (("fabric_operations", key, "updated_at"), 2) in origins
    assert len({value for value, _o, _c, _n in obs.ledger.stamps}) == len(origins)
    # ... and a stamp only the journal ever held is a stamp of the case
    lease = [
        value
        for value, origin, _clock, n in obs.ledger.stamps
        if origin[2] == "updated_at" and origin[0] == "fabric_operations" and n == 1
    ]
    at_rest = obs.state_diff["fabric_operations"]["added"][key]["updated_at"]
    assert lease and lease[0] != at_rest


def test_without_a_journal_the_rows_at_rest_still_name_their_stamps():
    """``journal=False``: no journal line registers a stamp, so the rows at
    rest must -- a born row's and a changed row's alike."""

    def blind(stack):
        before = stack.snapshot()
        stack.sync_put()
        return oracle.build_observation(before, stack.snapshot(), (200, b""))

    legacy, port = blind(Stack(1)), blind(Stack(2))
    assert legacy.journal is None
    assert legacy.state_diff != port.state_diff
    assert oracle.compare_observations(legacy, port) == []
    masked = oracle.mask_state_diff(legacy.state_diff, legacy.ledger)
    assert masked["quotas"]["changed"][TARGET]["updated_at"] == (
        oracle.OLD_STAMP,
        Q_UPDATED,
    )
    # the lease's stamp was never seen: the terminal one is the first
    assert masked["fabric_operations"]["added"][OP1]["updated_at"] == OP_STARTED
    # and every stamp reads as the app clock's: there is no transaction's
    # now() to compare with
    assert masked["fabric_operations"]["added"][OP1]["created_at"] == (
        "<t:op/<new-op-1>/created_at>"
    )


def test_null_stamp_and_set_stamp_are_told_apart():
    legacy = Stack(1).sync_put()
    port = Stack(2).sync_put(op={"updated_at": None})
    assert _paths(legacy, port) == {_OP + ".updated_at"}


@pytest.mark.parametrize(
    "stamp",
    [
        datetime(2026, 6, 1, tzinfo=UTC),  # an import-time constant
        "five_hours_behind",
        "a_minute_and_a_half_ahead",
    ],
    ids=str,
)
def test_a_stamp_outside_the_clock_window_is_not_a_stamp_of_the_step(stamp):
    legacy, stack = Stack(1).sync_put(), Stack(2)
    if stamp == "five_hours_behind":
        stamp = stack.now - timedelta(hours=5)
    elif stamp == "a_minute_and_a_half_ahead":
        stamp = stack.now + timedelta(seconds=90, milliseconds=500)
    port = stack.sync_put(quota_stamp=lambda _now: stamp)
    masked = oracle.mask_state_diff(port.state_diff, port.ledger)
    assert masked["quotas"]["changed"][TARGET]["updated_at"][1] == stamp  # raw
    assert "state_diff" in _names(legacy, port)
    assert _paths(legacy, port) == {_T + ".updated_at[1]"}


def test_whole_seconds_after_the_step_is_one_length_or_none():
    start = datetime(2026, 11, 19, 12, 0, 0, tzinfo=UTC)
    end = start + timedelta(milliseconds=40)
    window = (start, start + timedelta(hours=3), end, end + timedelta(hours=3))
    inside = start + timedelta(milliseconds=10)
    assert oracle.whole_seconds_after(inside + timedelta(seconds=300), window) == 300
    assert oracle.whole_seconds_after(inside + timedelta(seconds=1), window) == 1
    assert oracle.whole_seconds_after(start + timedelta(seconds=30), window) == 30
    assert oracle.whole_seconds_after(end + timedelta(seconds=30), window) == 30
    # not a whole number of seconds after any instant of the step
    assert oracle.whole_seconds_after(inside + timedelta(seconds=90.5), window) is None
    assert oracle.whole_seconds_after(end + timedelta(milliseconds=1), window) is None
    # inside or before the window: not this rule's
    assert oracle.whole_seconds_after(inside, window) is None
    assert oracle.whole_seconds_after(end, window) is None
    assert oracle.whole_seconds_after(start - timedelta(hours=1), window) is None
    # a step of a second or more: two lengths fit, so none is claimed
    slow = (start, None, start + timedelta(seconds=1, milliseconds=1), None)
    assert oracle.whole_seconds_after(start + timedelta(seconds=301), slow) is None
    assert oracle.whole_seconds_after(inside, (None, None, None, None)) is None


def test_the_window_is_read_on_both_clocks():
    """``created_at`` is the DATABASE's now(); with the two clocks 40 s
    apart it lies outside the app-clock window and is still a generated
    stamp. A stamp between the two windows is in neither."""
    stack = Stack(1, db_skew=timedelta(seconds=40))
    obs = stack.sync_put()
    py_start, db_start, py_end, db_end = obs.ledger.window
    created = obs.state_diff["fabric_operations"]["added"][
        obs.ledger.born["fabric_operations"][0]
    ]["created_at"]
    assert not py_start <= created <= py_end
    assert db_start <= created <= db_end
    assert oracle.in_window(created, obs.ledger.window)
    assert not oracle.in_window(py_end + timedelta(seconds=20), obs.ledger.window)
    assert not oracle.in_window(py_start - timedelta(microseconds=1), obs.ledger.window)
    assert oracle.in_window(py_start, obs.ledger.window)
    assert oracle.in_window(db_end, obs.ledger.window)
    assert not oracle.in_window(db_end + timedelta(microseconds=1), obs.ledger.window)


def test_n1_a_stamp_that_is_a_transactions_now_is_the_database_clocks():
    """A4(e): the quota stamps are Python ``now()``. A port that stamps
    ``updated_at`` with the database's ``now()`` writes the terminal
    transaction's timestamp, and the token says which clock it was."""
    legacy = Stack(1).sync_put()
    port = Stack(2).sync_put(db_clock=True)
    assert _names(legacy, port) == ["state_diff", "journal", "stamp_order"]
    assert _paths(legacy, port) == {_T + ".updated_at[1]"}
    masked = oracle.mask_state_diff(port.state_diff, port.ledger)
    assert masked["quotas"]["changed"][TARGET]["updated_at"][1] == (
        "<t.db:quota/{0}/updated_at>".format(TARGET)
    )
    assert oracle.stamp_token("quotas", "k", "c", "db") != oracle.stamp_token(
        "quotas", "k", "c"
    )
    assert {clock for _v, _o, clock, _n in legacy.ledger.stamps} == {"app", "db"}


def test_review2_stamp_order_names_a_stamp_taken_out_of_turn():
    """Tokens say which stamps are equal, not which came first: a created
    quota whose ``created_at`` was read BEFORE the operation took its lease
    is the same tokens in the same places. ``stamp_order`` is the facet
    that tells."""
    legacy = Stack(1).post()
    port = Stack(2).post(created_before_admission=True)
    assert oracle.masked_view(legacy)["journal"] == oracle.masked_view(port)["journal"]
    assert _names(legacy, port) == ["stamp_order"]
    created = "<t:quota/<new-quota-1>/created_at>"
    assert oracle.masked_view(legacy)["stamp_order"]["app"] == [
        OP_STARTED,
        created,
        OP_ENDED,
    ]
    assert oracle.masked_view(port)["stamp_order"]["app"] == [
        created,
        OP_STARTED,
        OP_ENDED,
    ]
    # per clock: a database clock running behind the app's changes nothing
    skewed = Stack(2, db_skew=timedelta(seconds=-40)).post()
    assert oracle.compare_observations(legacy, skewed) == []


def test_cannot_see_a_stamp_truncated_to_milliseconds():
    """The documented blind spot, pinned so it is not mistaken for
    coverage: a truncated stamp is a stamp inside the window like any
    other (and one real stamp in a thousand ends ``000``)."""

    def truncated(stamp):
        return stamp.replace(microsecond=stamp.microsecond // 1000 * 1000)

    legacy = Stack(1).sync_put()
    port = Stack(2).sync_put(quota_stamp=truncated)
    assert (
        port.state_diff["quotas"]["changed"][TARGET]["updated_at"][1].microsecond % 1000
        == 0
    )
    assert oracle.compare_observations(legacy, port) == []


def test_s2_a_lease_at_rest_is_its_updated_at_plus_the_lease_length():
    """``lock_expires_at`` lies five minutes outside the window; it is
    masked as an offset from the row's own ``updated_at``, so two runs are
    parity and another lease length is not -- to the fraction."""
    legacy = Stack(1).sync_put(stop_after_lease=True)
    op = oracle.masked_view(legacy)["state_diff"]["fabric_operations"]["added"][OP1]
    assert op["status"] == "running" and op["lock_owner"] == API
    assert op["updated_at"] == OP_STARTED
    assert op["lock_expires_at"] == "<t:op/<new-op-1>/updated_at+300.0s>"
    assert (
        oracle.compare_observations(legacy, Stack(2).sync_put(stop_after_lease=True))
        == []
    )
    for lease, token in ((1, "+1.0s>"), (300.4, "+300.4s>"), (299.6, "+299.6s>")):
        port = Stack(2).sync_put(stop_after_lease=True, lease=lease)
        assert _paths(legacy, port) == {_OP + ".lock_expires_at"}
        masked = oracle.masked_view(port)["state_diff"]["fabric_operations"]["added"]
        assert masked[OP1]["lock_expires_at"] == OP_STARTED[:-1] + token
    # only the declared base, and only a base that is itself a stamp of the
    # step: a lease hung on an old updated_at is not an offset from anything
    assert oracle.OFFSET_BASES == {
        "fabric_operations": {"lock_expires_at": "updated_at"}
    }
    stale = Stack(2)
    port = stale.step(
        lambda: (
            stale.begin(),
            stale.insert(
                "fabric_operations",
                stale.uuid(),
                stale.op_row(
                    status="running",
                    updated_at=FIXED,
                    lock_expires_at=FIXED + timedelta(seconds=300),
                ),
            ),
        )
    )
    op = oracle.masked_view(port)["state_diff"]["fabric_operations"]["added"][OP1]
    assert op["lock_expires_at"] == FIXED + timedelta(seconds=300)  # raw
    assert port.ledger.offsets == ()


def test_a_stamp_the_step_did_not_write_is_not_generated_even_inside_the_window():
    """Only the stamp columns a step CHANGED are its stamps. With the two
    clocks apart, an older app-clock stamp can lie inside the database-clock
    window; the row's untouched ``created_at`` must stay what it is."""
    stack = Stack(1, db_skew=timedelta(seconds=-40))
    older = stack.now + timedelta(seconds=-40, milliseconds=6)
    stack.state["quotas"][TARGET]["created_at"] = older
    obs = stack.sync_put()
    assert oracle.in_window(older, obs.ledger.window)
    assert older not in [entry[0] for entry in obs.ledger.stamps]
    text = '"created_at": "{0}"'.format(older.isoformat())
    assert oracle.mask_text(text, obs.ledger) == text


def test_before_side_stamps_ids_and_transactions_are_placeholders_not_values():
    """What a step FOUND is the world's, not the step's: its value is
    masked whole, so a restore that leaves another stamp, id or xmin is not
    a difference -- while NULL before is still NULL."""
    legacy, stack = Stack(1).sync_put(), Stack(2)
    stack.state["quotas"][TARGET].update(
        updated_at=datetime(2026, 3, 3, tzinfo=UTC), **{TXN: "31337", ID: 4242}
    )
    port = stack.sync_put()
    assert oracle.compare_observations(legacy, port) == []
    drained = Stack(1).async_put()[1]
    op = oracle.masked_view(drained)["state_diff"]["fabric_operations"]["changed"][OP1]
    assert op["updated_at"][0] is None


def test_removed_rows_keep_their_values_and_placeholder_stamps():
    stack = Stack(1)
    obs = stack.step(lambda: stack.delete("quotas", BYSTANDER))
    removed = oracle.masked_view(obs)["state_diff"]["quotas"]["removed"][BYSTANDER]
    assert removed == _quota(
        resource_type="gpu_a30",
        quota_limit=64.0,
        quota_used=8.0,
        created_at=oracle.OLD_STAMP,
        updated_at=oracle.OLD_STAMP,
        **{ID: oracle.OLD_ID, TXN: oracle.OLD_TXN},
    )


def test_body_stamp_is_pinned_to_the_row_stamp_and_to_its_rendering():
    legacy = Stack(1).post()
    body = json.loads(oracle.masked_view(legacy)["body"])
    shaped = "<t:quota/<new-quota-1>/created_at|NNNN-NN-NNTNN:NN:NN.NNNNNN+NN:NN>"
    assert body["created_at"] == body["updated_at"] == shaped
    stored = json.loads(
        oracle.masked_view(legacy)["state_diff"]["fabric_operations"]["added"][OP1][
            "result_json"
        ]
    )
    assert stored["response_body"]["created_at"] == shaped

    # one microsecond off the row: not the row's stamp, so not masked
    port = Stack(2).post(body_stamp_off=timedelta(microseconds=1))
    assert _names(legacy, port) == ["body", "state_diff", "journal"]
    # the same instant rendered another way: masked, and the rendering named
    for render, shape in (
        (
            lambda s: s.isoformat().replace("+00:00", "Z"),
            "NNNN-NN-NNTNN:NN:NN.NNNNNNZ",
        ),
        (lambda s: s.isoformat(sep=" "), "NNNN-NN-NN NN:NN:NN.NNNNNN+NN:NN"),
        (
            lambda s: s.isoformat(timespec="milliseconds"),
            None,  # truncated: another instant, so raw
        ),
    ):
        port = Stack(2).post(render=render)
        assert _names(legacy, port) == ["body", "state_diff", "journal"]
        rendered = json.loads(oracle.masked_view(port)["body"])["created_at"]
        if shape is None:
            assert not rendered.startswith("<t:")
        else:
            assert rendered == "<t:quota/<new-quota-1>/created_at|{0}>".format(shape)
    # a naive rendering is never masked
    port = Stack(2).post(render=lambda s: s.replace(tzinfo=None).isoformat())
    assert not json.loads(oracle.masked_view(port)["body"])["created_at"].startswith(
        "<"
    )


def test_a_fixture_stamp_in_text_is_left_exactly_as_rendered():
    obs = Stack(1).sync_put()
    text = '{"created_at": "2026-01-01T00:00:00+00:00"}'
    assert oracle.mask_text(text, obs.ledger) == text


def test_n5_a_non_ascii_body_is_compared_character_for_character():
    legacy = Stack(1).post()
    assert "café".encode("utf-8") in oracle.masked_view(legacy)["body"]
    assert oracle.compare_observations(legacy, Stack(2).post()) == []
    port = Stack(2).post(note="cafè")  # another accent, the same length
    assert _names(legacy, port) == ["body", "state_diff", "journal"]
    # undecodable bytes are not dropped either
    bad = legacy.with_facets(body_bytes=legacy.body_bytes + b"\xff")
    assert _names(legacy, bad) == ["body"]


# --------------------------------------------------------------------------
# owners, job ids
# --------------------------------------------------------------------------


def test_lease_owner_keeps_its_role_and_loses_host_and_pid():
    obs = Stack(1).sync_put()
    assert (
        oracle.mask_text("held by api:core-api-7f9:4242 until", obs.ledger)
        == "held by api:<host>:<pid> until"
    )
    assert oracle.mask_text("worker:w-1.example:17", obs.ledger) == WORKER
    one, two = Stack(1), Stack(2)
    assert one.owner != two.owner
    legacy = one.sync_put(stop_after_lease=True)
    port = two.sync_put(stop_after_lease=True)
    assert oracle.compare_observations(legacy, port) == []
    port = Stack(2).sync_put(stop_after_lease=True, lease_owner=two.worker)
    assert _OP + ".lock_owner" in _paths(legacy, port)


def test_s2_a_born_jobs_id_is_its_token_in_every_text_and_no_other_id_is_touched():
    legacy, port = Stack(1).async_put()[1], Stack(2).async_put()[1]
    assert legacy.console_lines != port.console_lines
    assert oracle.masked_view(legacy)["console_lines"] == [
        "INFO Core API job_queue: job id=<id:<new-job-1>> type=quotas_operation succeeded"
    ]
    assert oracle.compare_observations(legacy, port) == []
    stranger = port.with_facets(
        console_lines=[
            "INFO Core API job_queue: job id=987654 type=quotas_operation succeeded"
        ]
    )
    assert _names(legacy, stranger) == ["console_lines"]

    # last_error_json embeds the id: the same mask reaches the JSON columns
    def failed(stack):
        steps = stack.async_put(
            drained_job={
                "last_error_json": {
                    "error": "ValueError('quotas_operation job id=%d has no operation_uuid')"
                    % (stack.next_id["job_queue"] + 1)
                }
            }
        )
        return steps[1]

    legacy, port = failed(Stack(1)), failed(Stack(2))
    assert legacy.state_diff != port.state_diff
    error = oracle.masked_view(legacy)["state_diff"]["job_queue"]["changed"][JOB1][
        "last_error_json"
    ][1]
    assert "job id=<id:<new-job-1>> has no operation_uuid" in error
    assert oracle.compare_observations(legacy, port) == []


# --------------------------------------------------------------------------
# compare_observations
# --------------------------------------------------------------------------


def test_each_facet_is_named_alone_and_in_the_declared_order():
    legacy, port = Stack(1).async_put()[0], Stack(2).async_put()[0]
    changes = {
        "status": dict(status=200),
        "body": dict(body_bytes=b"{}"),
        "headers": dict(headers={"content-type": "text/html"}),
        "state_diff": dict(state_diff={}),
        "journal": dict(journal=[]),
        "gap": dict(
            gap={"state_diff": {}, "journal": [[{"table": "x", "op": "INSERT"}]]}
        ),
        "stamp_order": dict(stamp_order={"app": [], "db": []}),
        "metrics_lines": dict(metrics_lines=["x"]),
        "console_lines": dict(console_lines=["x"]),
    }
    assert tuple(changes) == oracle.FACETS
    assert oracle.FACETS == (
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
    for facet, change in changes.items():
        assert _names(legacy, port.with_facets(**change)) == [facet]
    everything = {k: v for change in changes.values() for k, v in change.items()}
    assert _names(legacy, port.with_facets(**everything)) == list(oracle.FACETS)


@pytest.mark.parametrize(
    "bad",
    [
        "state_diff",  # a bare facet name
        ("state_diff", "quotas.changed.x.quota_used", "why"),  # not an Ignore
        Ignore("state", _T + ".quota_used", "unknown facet"),
        Ignore("status", "x", "the status is never ignored"),
        Ignore("body", "x", "the body is never ignored"),
        Ignore("stamp_order", "app", "the stamp order is never ignored"),
        Ignore("state_diff", _T + ".quota_used", ""),
        Ignore("state_diff", _T + ".quota_used", None),
        Ignore("headers", "location", "   "),
        # a whole facet, said outright ...
        Ignore("state_diff", "", "r"),
        Ignore("state_diff", None, "r"),
        Ignore("console_lines", "", "r"),
        Ignore("journal", "  ", "r"),
        Ignore("headers", "", "r"),
        Ignore("gap", "", "r"),
        # ... or in disguise (review 2, S4): a table, a row, a transaction, a
        # journal line, a pattern every line matches
        Ignore("state_diff", "quotas", "r"),
        Ignore("state_diff", "quotas.changed", "r"),
        Ignore("state_diff", _T, "r"),
        Ignore("state_diff", "people.changed.x.name", "r"),
        Ignore("state_diff", "quotas.touched.x.quota_used", "r"),
        Ignore("journal", "[0]", "r"),
        Ignore("journal", "[0][1]", "r"),
        Ignore("journal", "[0][1].image", "r"),
        Ignore("journal", "[0][1].op", "r"),
        Ignore("gap", "state_diff", "r"),
        Ignore("gap", "journal", "r"),
        Ignore("gap", "journal[0]", "r"),
        Ignore("gap", "state_diff.quotas.changed." + TARGET, "r"),
        Ignore("metrics_lines", "^", "r"),
        Ignore("console_lines", "(?s).*", "r"),
        Ignore("console_lines", "x*", "r"),
        Ignore("metrics_lines", "$", "r"),
        Ignore("metrics_lines", "(?:)", "r"),
    ],
    ids=repr,
)
def test_ignore_needs_one_value_and_a_reason_and_never_takes_a_whole_facet(bad):
    legacy, port = Stack(1).sync_put(), Stack(2).sync_put()
    with pytest.raises(ValueError) as refused:
        oracle.compare_observations(legacy, port, ignore=[bad])
    # refused for what it IS, before anything is compared -- not merely
    # found unused afterwards
    assert "unused" not in str(refused.value)


def test_ignore_is_path_scoped_counted_and_an_unused_one_is_an_error():
    legacy = Stack(1).sync_put()
    port = Stack(2).sync_put(stored_used=9.0, op={"requested_by_uuid": None})
    used = Ignore("state_diff", _T + ".quota_used", "named deviation D-x")
    journal_used = Ignore("journal", "[2][0].changed.quota_used", "named deviation D-x")
    assert _paths(legacy, port) == {_T + ".quota_used[1]", _OP + ".requested_by_uuid"}
    result = oracle.compare_observations(legacy, port, ignore=[used, journal_used])
    assert isinstance(result, list) and oracle.facet_names(result) == [
        "state_diff",
        "journal",
    ]
    assert result[0].startswith("state_diff: " + _OP + ".requested_by_uuid")
    assert "quota_used" not in result[0] and "quota_used" not in result[1]
    # what each one swallowed
    assert result.ignored == {used: 1, journal_used: 1}
    # a path is a path, not a prefix of a name
    near = Ignore("state_diff", _T + ".quota", "not the column")
    with pytest.raises(ValueError, match="unused Ignore"):
        oracle.compare_observations(legacy, port, ignore=[near])
    # the same path on another facet ignores nothing there
    with pytest.raises(ValueError, match="unused Ignore"):
        oracle.compare_observations(
            legacy,
            port,
            ignore=[Ignore("gap", "state_diff." + _T + ".quota_used", "r")],
        )
    # one side of a (before, after) pair is a path too
    after = Ignore("state_diff", _T + ".quota_used[1]", "named deviation D-x")
    assert (
        oracle.compare_observations(legacy, port, ignore=[after, journal_used]).ignored[
            after
        ]
        == 1
    )
    # with nothing ignored, nothing is counted, and parity is the empty list
    plain = oracle.compare_observations(legacy, Stack(2).sync_put())
    assert plain == [] and plain.ignored == {}
    # an Ignore on a pair that is parity anyway is unused: an error
    with pytest.raises(ValueError, match="unused Ignore"):
        oracle.compare_observations(legacy, Stack(2).sync_put(), ignore=[used])

    # headers: the header's name
    port = Stack(2).sync_put().with_facets(headers={"content-type": "a", "vary": "b"})
    vary = Ignore("headers", "vary", "why")
    assert _names(legacy, port, ignore=[vary]) == ["headers"]
    content = Ignore("headers", "content-type", "why")
    assert _names(legacy, port, ignore=[vary, content]) == []


def test_ignore_on_a_line_facet_drops_only_the_lines_its_pattern_matches():
    """The answer for lines that follow process state, not the request (the
    PSK/TRL cache-age lines of ``auth_cache_utils``): a pattern, a reason."""
    legacy, port = Stack(1).sync_put(), Stack(2).sync_put()
    refresh = "INFO Core API auth cache: PSK fallback refresh (cache age 301s)"
    noisy = port.with_facets(console_lines=[refresh, "ERROR something else"])
    cache = Ignore("console_lines", r"auth cache: .* fallback refresh", "cache age")
    assert _names(legacy, noisy) == ["console_lines"]
    assert _names(legacy, noisy, ignore=[cache]) == ["console_lines"]  # the other line
    result = oracle.compare_observations(
        legacy, port.with_facets(console_lines=[refresh]), ignore=[cache]
    )
    assert result == [] and result.ignored == {cache: 1}
    # on both sides, and counted on both
    result = oracle.compare_observations(
        legacy.with_facets(console_lines=[refresh, refresh]),
        port.with_facets(console_lines=[refresh]),
        ignore=[cache],
    )
    assert result == [] and result.ignored == {cache: 3}
    # only on its own facet: the same line in the other log is not its line
    with pytest.raises(ValueError, match="unused Ignore"):
        oracle.compare_observations(
            legacy, port.with_facets(metrics_lines=[refresh]), ignore=[cache]
        )


def test_a_step_that_is_not_a_request_has_status_none_and_its_repr_as_body():
    legacy = Stack(1).async_put()[1]
    assert legacy.status is None and legacy.body_bytes == b"True"
    port = Stack(2).async_put()[1]
    assert _names(legacy, port.with_facets(body_bytes=b"False")) == ["body"]
    assert _names(legacy, port.with_facets(status=200)) == ["status"]


def test_difference_details_name_the_path_and_both_values():
    legacy = Stack(1).sync_put(op={"requested_by_uuid": None})
    port = Stack(2).sync_put()
    detail = oracle.compare_observations(legacy, port)[0]
    assert detail == (
        "state_diff: fabric_operations.added.<new-op-1>.requested_by_uuid:"
        " legacy None port '{0}'".format(PERSON)
    )
    assert oracle.differing_paths({"a": 1}, {}) == [("a", 1, oracle.ABSENT)]
    assert oracle.differing_paths({"a": 7}, {"a": 7.0}) == [("a", 7, 7.0)]
    assert oracle.differing_paths({"a": (1, 7.0)}, {"a": (1, 7)}) == [("a[1]", 7.0, 7)]
    # a longer list is named by the positions the other lacks
    assert oracle.differing_paths([1, 2], [1]) == [("[1]", 2, oracle.ABSENT)]
    assert oracle.differing_paths([[1]], [[1], [2, 3]]) == [
        ("[1]", oracle.ABSENT, [2, 3])
    ]
    # a list against something that is not one is the facet itself
    assert oracle.differing_paths(None, [[1]]) == [("", None, [[1]])]


def test_md5_is_of_the_raw_body_and_masked_md5_of_the_masked_one():
    legacy, port = Stack(1).post(), Stack(2).post()
    assert legacy.md5 == hashlib.md5(legacy.body_bytes).hexdigest()
    assert legacy.md5 != port.md5
    assert oracle.masked_md5(legacy) == oracle.masked_md5(port)


# --------------------------------------------------------------------------
# responses and log capture
# --------------------------------------------------------------------------


def test_n3_observed_headers_are_the_golden_contract_plus_location():
    from swagger_server.test.test_golden_responses import HEADER_CONTRACT

    sent = {name: "v-" + name for name in HEADER_CONTRACT}
    sent.update({"LOCATION": "L", "Set-Cookie": "s", "X-Other": "o"})
    picked = {name.lower(): "v-" + name for name in HEADER_CONTRACT}
    picked["location"] = "L"
    assert "Access-Control-Expose-Headers" in HEADER_CONTRACT
    assert "Vary" in HEADER_CONTRACT and "X-Error" in HEADER_CONTRACT
    flask_like = SimpleNamespace(status_code=202, get_data=lambda: b"f", headers=sent)
    httpx_like = SimpleNamespace(status_code=423, content=b"h", headers=sent)
    assert oracle._response_parts(flask_like) == (202, b"f", picked)
    assert oracle._response_parts(httpx_like) == (423, b"h", picked)
    assert oracle._response_parts((400, b"t")) == (400, b"t", {})
    assert oracle._response_parts((400, b"t", sent)) == (400, b"t", picked)
    assert oracle._response_parts(None) == (None, b"None", {})
    assert oracle._response_parts(False) == (None, b"False", {})

    legacy = Stack(1).async_put()[0]
    full = legacy.with_facets(
        headers=dict(legacy.headers, **{"access-control-expose-headers": "Location"})
    )
    assert _names(full, legacy) == ["headers"]  # the 202 that lost it


def test_n2_capture_takes_every_line_of_both_loggers_with_its_level():
    metrics_logger = logging.getLogger(oracle.METRICS_LOGGER_NAME)
    console_logger = logging.getLogger(oracle.CONSOLE_LOGGER_NAME)
    saved = [
        (lg, lg.level, lg.propagate, list(lg.handlers))
        for lg in (metrics_logger, console_logger)
    ]
    for logger in (metrics_logger, console_logger):
        logger.setLevel(logging.DEBUG)
        logger.propagate = False
        logger.handlers = []
    try:
        with oracle.capture_log_lines() as (metrics, console):
            metrics_logger.info("AUTHN managed-token accepted: class=%s", "services")
            metrics_logger.info("Quotas operation opn:x quotas_update succeeded")
            console_logger.error("Quotas operation opn:x quotas_update failed (400)")
            console_logger.debug("Quotas operation opn:x quotas_update failed (400)")
            console_logger.warning("careful")
        metrics_logger.info("after the block")
        assert metrics == [
            "INFO AUTHN managed-token accepted: class=services",
            "INFO Quotas operation opn:x quotas_update succeeded",
        ]
        assert console == [
            "ERROR Quotas operation opn:x quotas_update failed (400)",
            "DEBUG Quotas operation opn:x quotas_update failed (400)",
            "WARNING careful",
        ]
        assert metrics_logger.handlers == [] and console_logger.handlers == []

        with oracle.capture_log_lines(("Quotas operation",)) as (metrics, console):
            metrics_logger.info("AUTHN static-token accepted: class=services")
            metrics_logger.info("Quotas operation opn:y")
            console_logger.info("AUTHN is not filtered here")
        assert metrics == ["INFO Quotas operation opn:y"]
        assert console == ["INFO AUTHN is not filtered here"]
    finally:
        for logger, level, propagate, handlers in saved:
            logger.setLevel(level)
            logger.propagate = propagate
            logger.handlers = handlers
