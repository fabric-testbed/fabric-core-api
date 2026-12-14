"""DB-free tests for #328: a person_refresh that fails because COmanage could
not be reached is deferred, not dead-lettered.

The incident was 2026-10-21: a registry cert mismatch lasted four hours, the
attempt budget lasts about fifteen minutes, and 31 uis jobs dead-lettered. The
failure these guard against in the other direction is just as real: an outage
must not hide a per-person defect, so one data failure keeps the normal budget.
"""

import http.server
import ssl
import threading
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
import requests
from comanage_api import ComanageApi
from requests.exceptions import ConnectionError as RequestsConnectionError
from requests.exceptions import (
    ChunkedEncodingError,
    HTTPError,
    JSONDecodeError,
    RetryError,
    SSLError,
    Timeout,
    TooManyRedirects,
)

from swagger_server import worker
from swagger_server.database import job_queue_ops
from swagger_server.database.job_queue_ops import TransientJobError, defer_job
from swagger_server.database.models.job_queue import EnumJobStatus
from swagger_server.response_code import comanage_utils, person_refresh
from swagger_server.response_code import people_utils

_UTC = timezone.utc
_NOW = datetime(2026, 10, 21, 15, 0, tzinfo=_UTC)


def _http_error(status):
    response = requests.Response()
    response.status_code = status
    return HTTPError(response=response)


@pytest.mark.parametrize(
    "exc",
    [
        RequestsConnectionError("refused"),
        SSLError("CERTIFICATE_VERIFY_FAILED: Hostname mismatch"),
        Timeout("read timed out"),
        RetryError("too many 503 error responses"),
        ChunkedEncodingError("connection broken mid-body"),
        JSONDecodeError("Expecting value", "<html>", 0),
        _http_error(500),
        _http_error(503),
        _http_error(429),
        # 2026-10-29: the CA bundle became unreadable under the worker
        OSError("Could not find a suitable TLS CA certificate bundle"),
    ],
)
def test_transport_failures(exc):
    assert comanage_utils.is_transport_failure(exc)


@pytest.mark.parametrize(
    "exc",
    [
        _http_error(400),
        _http_error(404),
        HTTPError("no response attached"),
        TooManyRedirects("registry misconfigured"),
        ValueError("bad payload"),
        KeyError("Id"),
    ],
)
def test_data_failures(exc):
    assert not comanage_utils.is_transport_failure(exc)


def test_nothing_is_recorded_outside_a_recording_block():
    comanage_utils._note_transport_failure("step", OSError("x"))
    with comanage_utils.recording_transport_failures() as noted:
        assert noted == {}


def test_recording_only_keeps_transport_failures():
    with comanage_utils.recording_transport_failures() as noted:
        comanage_utils._note_transport_failure("a", Timeout("slow"))
        comanage_utils._note_transport_failure("b", ValueError("data"))
    assert set(noted) == {"a"}


class _Stub(http.server.BaseHTTPRequestHandler):
    posts = []

    def do_GET(self):
        status, body = int(self.path.split("/")[1]), b"<html>maintenance</html>"
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length", 0)))
        _Stub.posts.append(self.path)
        self.do_GET()

    def log_message(self, *args):
        pass


@pytest.fixture(scope="module")
def registry():
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Stub)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield "http://127.0.0.1:{0}".format(server.server_address[1])
    server.shutdown()


def _real_client_error(url):
    """What the real client raises: the hand-built errors above cannot show this.

    It retries 429 and most 5xx itself, and turns them into RetryError rather
    than HTTPError. A classifier written against HTTPError alone passed every
    test here and would still have dead-lettered a 503 outage.
    """
    client = ComanageApi(url, "user", "pass", 1, "org")
    with pytest.raises(Exception) as caught:
        client.email_addresses_view_per_person("copersonid", 4242)
    return caught.value


@pytest.fixture
def no_retry_sleep(monkeypatch):
    monkeypatch.setattr("urllib3.util.retry.time.sleep", lambda seconds: None)


@pytest.mark.parametrize("status", [429, 500, 501, 502, 503, 504, 200])
def test_real_client_outage_shapes_are_transport(registry, no_retry_sleep, status):
    # 200 is the maintenance page: HTML where the client wants JSON
    exc = _real_client_error("{0}/{1}".format(registry, status))
    assert comanage_utils.is_transport_failure(exc)


@pytest.mark.parametrize("status", [429, 500, 503])
def test_real_client_post_outage_is_sent_once_and_still_transport(
    registry, no_retry_sleep, status
):
    # fabric-comanage-api >= 0.3.0 stops retrying POST: a create that landed
    # server-side but answered 5xx must not be replayed into a duplicate COU or
    # role. So a POST outage arrives as HTTPError after ONE request, not as
    # RetryError after four -- and the classifier must still call it transport.
    _Stub.posts.clear()
    client = ComanageApi("{0}/{1}".format(registry, status), "user", "pass", 1, "org")
    with pytest.raises(requests.exceptions.HTTPError) as caught:
        client.cous_add(name="probe", description="probe")
    assert len(_Stub.posts) == 1
    assert caught.value.response.status_code == status
    assert comanage_utils.is_transport_failure(caught.value)


def test_real_client_refused_connection_is_transport(no_retry_sleep):
    assert comanage_utils.is_transport_failure(_real_client_error("http://127.0.0.1:1"))


def test_real_client_404_is_a_data_failure(registry, no_retry_sleep):
    exc = _real_client_error("{0}/404".format(registry))
    assert not comanage_utils.is_transport_failure(exc)


def test_cause_names_the_reason_and_is_the_same_for_every_person(
    registry, no_retry_sleep
):
    # dead letters group on the error string: a person id in it means one
    # FINDING per person, which is the burst #329 collapsed
    client = ComanageApi("{0}/503".format(registry), "user", "pass", 1, "org")
    causes = set()
    for person_id in (4242, 7777):
        with pytest.raises(RetryError) as caught:
            client.email_addresses_view_per_person("copersonid", person_id)
        causes.add(comanage_utils._transport_cause(caught.value))

    [cause] = causes
    assert cause.startswith("RetryError:") and "503" in cause
    assert "4242" not in cause


def test_cause_drops_query_strings_and_object_addresses():
    cause = comanage_utils._transport_cause(
        Timeout("<conn object at 0x7f6b106a4ea0>: /x.json?copersonid=4242 timed out")
    )
    assert "0x7f" not in cause and "4242" not in cause
    assert "timed out" in cause


def test_incomplete_refresh_keeps_the_legacy_message():
    exc = comanage_utils.IncompleteRefresh(["a", "b"])
    assert isinstance(exc, RuntimeError)
    assert str(exc) == "update_fabric_person() incomplete refresh steps: a, b"
    assert exc.failed_steps == ["a", "b"]


class _Api:
    """The four COmanage reads a refresh makes, each failing as configured."""

    def __init__(self, **raises):
        self._raises = raises
        self.calls = []

    def _call(self, name):
        self.calls.append(name)
        if name in self._raises:
            raise self._raises[name]
        return {}

    def email_addresses_view_per_person(self, **kwargs):
        return self._call("emails")

    def coperson_roles_view_per_coperson(self, **kwargs):
        return self._call("roles")

    def identifiers_view_per_entity(self, **kwargs):
        return self._call("subs")

    def coorg_identity_links_view_by_identity(self, **kwargs):
        return self._call("orgs")


def _refresh_world(monkeypatch, api):
    """A person whose refresh reaches the real strict path and real substeps."""
    person = SimpleNamespace(
        id=1,
        uuid="p1",
        co_person_id=9,
        updated=_NOW,
        org_affiliation=True,
        roles=[],
        email_addresses=[],
        user_sub_identities=[],
        user_org_affiliations=[],
    )
    session = SimpleNamespace(rollback=lambda: None, commit=lambda: None)
    monkeypatch.setattr(comanage_utils, "api", api)
    monkeypatch.setattr(comanage_utils, "db", SimpleNamespace(session=session))
    monkeypatch.setattr(people_utils, "db", SimpleNamespace(session=session))
    monkeypatch.setattr(
        comanage_utils,
        "FabricPeople",
        SimpleNamespace(
            query=SimpleNamespace(
                filter_by=lambda **k: SimpleNamespace(one_or_none=lambda: person)
            )
        ),
    )
    monkeypatch.setattr(
        person_refresh,
        "FabricPeople",
        SimpleNamespace(
            query=SimpleNamespace(
                filter_by=lambda **k: SimpleNamespace(one_or_none=lambda: person)
            )
        ),
    )
    return person


def _job():
    return SimpleNamespace(
        uuid="j1", payload_json={"person_uuid": "p1"}, attempts=1, max_attempts=5
    )


def test_registry_down_is_transient_and_says_why_first(monkeypatch):
    down = SSLError("CERTIFICATE_VERIFY_FAILED")
    _refresh_world(monkeypatch, _Api(emails=down, roles=down, subs=down, orgs=down))

    with pytest.raises(TransientJobError) as caught:
        person_refresh.person_refresh_job_handler(None, _job())

    # sweeps truncate at 200 characters, so the cause has to come first
    assert str(caught.value).startswith("SSLError: CERTIFICATE_VERIFY_FAILED; ")
    assert "incomplete refresh steps: update_email_addresses" in str(caught.value)


@pytest.mark.parametrize("step", ["emails", "roles", "subs", "orgs"])
def test_a_transport_failure_at_any_step_is_transient(monkeypatch, step):
    _refresh_world(monkeypatch, _Api(**{step: Timeout("read timed out")}))

    with pytest.raises(TransientJobError):
        person_refresh.person_refresh_job_handler(None, _job())


def test_refresh_stops_at_the_first_transport_failure(monkeypatch):
    # A hung registry costs about two minutes per step: four outlast the lease.
    down = Timeout("read timed out")
    api = _Api(emails=down, roles=down, subs=down, orgs=down)
    _refresh_world(monkeypatch, api)

    with pytest.raises(TransientJobError):
        person_refresh.person_refresh_job_handler(None, _job())

    assert api.calls == ["emails"]


def test_a_data_failure_ahead_of_the_outage_keeps_the_attempt_budget(monkeypatch):
    # An outage must not launder a real per-person defect into a deferral.
    down = SSLError("CERTIFICATE_VERIFY_FAILED")
    _refresh_world(
        monkeypatch, _Api(emails=_http_error(404), roles=down, subs=down, orgs=down)
    )

    with pytest.raises(comanage_utils.IncompleteRefresh) as caught:
        person_refresh.person_refresh_job_handler(None, _job())

    assert not isinstance(caught.value, TransientJobError)


def test_request_path_refresh_runs_every_step(monkeypatch):
    # Only strict mode stops early; request paths keep the legacy best effort.
    down = Timeout("read timed out")
    api = _Api(emails=down, roles=down, subs=down, orgs=down)
    person = _refresh_world(monkeypatch, api)
    monkeypatch.setattr(people_utils, "verify_token_holder_membership", lambda **k: True)
    monkeypatch.setattr(people_utils, "set_jupyterhub_role", lambda **k: True)

    assert people_utils.update_fabric_person(fab_person=person) is False

    assert api.calls == ["emails", "roles", "subs", "orgs"]


def test_a_data_only_failure_keeps_the_attempt_budget(monkeypatch):
    _refresh_world(monkeypatch, _Api(roles=_http_error(404)))

    with pytest.raises(comanage_utils.IncompleteRefresh):
        person_refresh.person_refresh_job_handler(None, _job())


class _App:
    def app_context(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _consumer(monkeypatch, handler):
    calls = {"rolled": 0, "deferred": [], "failed": [], "succeeded": []}
    job = SimpleNamespace(id=8, job_type="refresh")
    monkeypatch.setattr(worker, "claim_job", lambda worker_id: job)
    monkeypatch.setattr(worker, "JOB_HANDLERS", {"refresh": handler})

    def _rollback():
        calls["rolled"] += 1

    monkeypatch.setattr(
        worker, "db", SimpleNamespace(session=SimpleNamespace(rollback=_rollback))
    )
    monkeypatch.setattr(
        worker,
        "defer_job",
        lambda job_id, error_json=None, worker_id=None: calls["deferred"].append(
            (job_id, error_json, worker_id)
        ),
    )
    monkeypatch.setattr(
        worker,
        "fail_job",
        lambda job_id, error_json=None, worker_id=None: calls["failed"].append(job_id),
    )
    monkeypatch.setattr(
        worker, "succeed_job", lambda *a, **k: calls["succeeded"].append(a)
    )
    return calls


def test_consumer_defers_a_transient_failure(monkeypatch):
    def _handler(application, job):
        raise TransientJobError("registry down")

    calls = _consumer(monkeypatch, _handler)

    assert worker.process_one_job(_App(), "host:1") is True

    assert calls["rolled"] == 1
    assert calls["failed"] == [] and calls["succeeded"] == []
    [(job_id, error_json, worker_id)] = calls["deferred"]
    assert job_id == 8 and worker_id == "host:1"
    assert "registry down" in error_json["error"]


def test_consumer_says_so_when_the_lease_was_lost(monkeypatch):
    def _handler(application, job):
        raise TransientJobError("registry down")

    calls = _consumer(monkeypatch, _handler)
    logged = []
    monkeypatch.setattr(
        worker.consoleLogger, "warning", lambda *args: logged.append(args)
    )

    worker.process_one_job(_App(), "host:1")

    assert logged[0][3] == "lost its lease"
    assert calls["deferred"]


def test_consumer_still_fails_any_other_exception(monkeypatch):
    def _handler(application, job):
        raise RuntimeError("data defect")

    calls = _consumer(monkeypatch, _handler)

    worker.process_one_job(_App(), "host:1")

    assert calls["failed"] == [8] and calls["deferred"] == []


class _Rows:
    def __init__(self, rows):
        self._rows = rows

    def scalars(self):
        return self

    def first(self):
        return self._rows[0] if self._rows else None


class _Session:
    def __init__(self, job, age):
        self._job = job
        self._age = age
        self.commits = 0

    def execute(self, stmt):
        return _Rows([self._job] if self._job else [])

    def scalar(self, stmt):
        return self._age

    def commit(self):
        self.commits += 1


def _claimed(attempts=2):
    return SimpleNamespace(
        id=1,
        status=EnumJobStatus.claimed,
        attempts=attempts,
        max_attempts=5,
        locked_by="w",
        locked_until=_NOW,
        run_after=_NOW,
        last_error_json=None,
        finished_at=None,
        payload_json={},
    )


def test_defer_refunds_the_attempt_and_requeues():
    job = _claimed(attempts=2)
    session = _Session(job, timedelta(seconds=600))

    assert defer_job(1, {"error": "e"}, "w", now=_NOW, session=session) is job

    assert job.status is EnumJobStatus.queued
    assert job.attempts == 1
    assert job.locked_by is None and job.locked_until is None
    assert job.last_error_json == {"error": "e"}
    assert job.finished_at is None
    assert job.run_after == _NOW + timedelta(seconds=600)
    assert session.commits == 1


def test_defer_cannot_take_attempts_below_zero():
    job = _claimed(attempts=0)
    defer_job(1, now=_NOW, session=_Session(job, timedelta(seconds=90)))
    assert job.attempts == 0


@pytest.mark.parametrize(
    "age, wait",
    [
        (5, job_queue_ops.DEFAULT_BACKOFF_SECONDS),
        (600, 600),
        (7200, job_queue_ops.DEFAULT_MAX_BACKOFF_SECONDS),
    ],
)
def test_defer_wait_follows_age_inside_the_backoff_bounds(age, wait):
    job = _claimed()
    defer_job(1, now=_NOW, session=_Session(job, timedelta(seconds=age)))
    assert job.run_after == _NOW + timedelta(seconds=wait)


def test_defer_past_the_age_limit_spends_the_budget():
    # Bounded, so a failure that only looks transient still dead-letters.
    job = _claimed(attempts=5)
    defer_job(1, {"error": "e"}, now=_NOW, session=_Session(job, timedelta(days=2)))
    assert job.status is EnumJobStatus.dead_letter
    assert job.attempts == 5


def test_defer_of_a_job_no_longer_claimed_is_a_noop():
    session = _Session(None, None)
    assert defer_job(1, now=_NOW, session=session) is None
    assert session.commits == 1


def test_a_raw_ssl_error_is_transport():
    assert comanage_utils.is_transport_failure(ssl.SSLError("handshake failed"))
