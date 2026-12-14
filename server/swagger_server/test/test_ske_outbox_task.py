"""DB-free tests for step 10b: SSH-key-expiry warnings emit dedupe-keyed
domain events (instead of direct SMTP sends), which makes SKE idempotent and
retires the tracker-anchored scheduling special case in worker.py.

The end-to-end event -> outbox -> byte-identical mail path is proven against
real Postgres by test_ske_outbox_live.py.
"""

from datetime import datetime, timezone
from types import SimpleNamespace

from sqlalchemy.dialects import postgresql

from swagger_server import worker
from swagger_server.response_code import events_utils, sshkeys_utils, task_monitor

_UTC = timezone.utc


# ---------------------------------------------------------------------------
# emit_domain_event_idempotent: ON CONFLICT DO NOTHING, caller still commits
# ---------------------------------------------------------------------------


def test_idempotent_emit_issues_on_conflict_insert_without_commit(monkeypatch):
    executed = []

    class _Session:  # no commit attribute AT ALL -- the emit must not commit
        def execute(self, stmt):
            executed.append(stmt)
            return SimpleNamespace(rowcount=1)

    inserted = events_utils.emit_domain_event_idempotent(
        event_type="people_sshkey_expiry_30_day",
        subject_type="sshkeys",
        idempotency_key="k-1",
        subject_uuid="key-uuid",
        actor_uuid="svc-uuid",
        payload={"email": {"template_key": "people_sshkey_expiry_30_day"}},
        session=_Session(),
    )

    assert inserted is True
    (stmt,) = executed
    sql = str(stmt.compile(dialect=postgresql.dialect()))
    assert "INSERT INTO domain_events" in sql
    assert "ON CONFLICT (idempotency_key)" in sql
    assert "DO NOTHING" in sql


def test_idempotent_emit_reports_replay_as_not_inserted():
    session = SimpleNamespace(execute=lambda stmt: SimpleNamespace(rowcount=0))
    inserted = events_utils.emit_domain_event_idempotent(
        event_type="people_sshkey_expiry_30_day",
        subject_type="sshkeys",
        idempotency_key="k-1",
        session=session,
    )
    assert inserted is False


# ---------------------------------------------------------------------------
# ssh_key_expiry_check: emits per-window events with the dedupe contract
# ---------------------------------------------------------------------------


def _key(uuid, expires_on, people_id=1, comment="my key"):
    return SimpleNamespace(
        uuid=uuid,
        expires_on=expires_on,
        people_id=people_id,
        comment=comment,
        fabric_key_type=SimpleNamespace(name="sliver"),
    )


class _ComparableColumn:
    """Stands in for a model column in `column > value` filter expressions."""

    def __gt__(self, _other):
        return True

    def __lt__(self, _other):
        return True

    def __eq__(self, _other):
        return True

    def __hash__(self):
        return 0


def _wire_expiry_check(monkeypatch, keys_by_window, person):
    """Fake the two model queries + the emitter + the session commit."""
    calls = {"windows": [], "emits": [], "commits": 0}

    class _KeyQuery:
        def filter(self, lower, upper):
            calls["windows"].append(True)
            return self

        def order_by(self, _field):
            return self

        def all(self):
            return keys_by_window.pop(0)

    class _PeopleQuery:
        def filter(self, _clause):
            return self

        def one_or_none(self):
            return person

    monkeypatch.setattr(
        sshkeys_utils,
        "FabricSshKeys",
        SimpleNamespace(query=_KeyQuery(), expires_on=_ComparableColumn()),
    )
    monkeypatch.setattr(
        sshkeys_utils,
        "FabricPeople",
        SimpleNamespace(query=_PeopleQuery(), id=_ComparableColumn()),
    )
    monkeypatch.setattr(
        sshkeys_utils,
        "emit_domain_event_idempotent",
        lambda **kwargs: calls["emits"].append(kwargs) or True,
    )

    def _commit():
        calls["commits"] += 1

    monkeypatch.setattr(
        sshkeys_utils, "db", SimpleNamespace(session=SimpleNamespace(commit=_commit))
    )
    return calls


def test_expiry_check_emits_dedupe_keyed_events(monkeypatch):
    monkeypatch.setenv("SERVICE_ACCOUNT_UUID", "svc-uuid")
    expires = datetime(2026, 8, 9, 12, 0, 0, tzinfo=_UTC)
    key = _key("key-uuid", expires)
    person = SimpleNamespace(uuid="owner-uuid", preferred_email="owner@test")
    # one key in the 30-day window; the 7- and 1-day windows are empty
    calls = _wire_expiry_check(monkeypatch, [[key], [], []], person)

    sshkeys_utils.ssh_key_expiry_check()

    (emit,) = calls["emits"]
    assert emit["event_type"] == "people_sshkey_expiry_30_day"
    assert emit["subject_type"] == "sshkeys"
    assert emit["subject_uuid"] == "key-uuid"
    assert emit["actor_uuid"] == "svc-uuid"
    expected_dedupe = "people_sshkey_expiry_30_day:key-uuid:{0}".format(
        expires.isoformat()
    )
    assert emit["idempotency_key"] == expected_dedupe

    email = emit["payload"]["email"]
    assert email["template_key"] == "people_sshkey_expiry_30_day"
    assert email["recipients"] == [{"email": "owner@test", "people_uuid": "owner-uuid"}]
    assert email["dedupe_key"] == expected_dedupe
    # expiry warnings are operational: they always send (confirmed decision)
    assert email["promotional"] is False
    # context strings byte-match the legacy send_fabric_email lookups
    assert email["context"]["people_info"] == "FABRIC Service Account (svc-uuid)"
    assert email["context"]["sshkey_info"] == "sliver key - my key (key-uuid)"

    assert calls["commits"] == 1  # one commit for the whole batch
    assert len(calls["windows"]) == 3  # 30/7/1-day windows all scanned


def test_expiry_check_skips_ownerless_keys(monkeypatch):
    monkeypatch.setenv("SERVICE_ACCOUNT_UUID", "svc-uuid")
    key = _key("key-uuid", datetime(2026, 8, 9, tzinfo=_UTC))
    calls = _wire_expiry_check(monkeypatch, [[key], [], []], person=None)

    sshkeys_utils.ssh_key_expiry_check()

    assert calls["emits"] == []
    assert calls["commits"] == 1


# ---------------------------------------------------------------------------
# Retirement pins: the anchored SKE machinery must not come back
# ---------------------------------------------------------------------------


def test_worker_anchored_ske_machinery_is_retired():
    for retired in (
        "SKE_JOB_ID",
        "get_ske_tracker",
        "ske_interval_seconds",
        "compute_ske_schedule",
        "build_scheduler",
        "ske_task_enabled",
        "WorkerConfigurationError",
    ):
        assert not hasattr(worker, retired), (
            "retired step-7/8a SKE machinery reappeared: worker.{0}".format(retired)
        )


def test_expiry_check_no_longer_sends_or_touches_tracker():
    # the direct SMTP path and the tracker anchoring write must stay gone
    assert not hasattr(sshkeys_utils, "send_fabric_email")
    assert not hasattr(sshkeys_utils, "TaskTimeoutTracker")


def test_run_ske_task_dispatches_full_recording(monkeypatch):
    calls = []
    monkeypatch.setattr(
        task_monitor,
        "_run_recorded_task",
        lambda app, singleton_key, task_fn, task_label: calls.append(
            (app, singleton_key, task_fn, task_label)
        ),
    )
    sentinel_app = object()
    task_monitor.run_ske_task(sentinel_app)
    assert calls == [
        (
            sentinel_app,
            task_monitor.SKE_SINGLETON_KEY,
            task_monitor.ssh_key_expiry_check,
            "SKE",
        )
    ]
