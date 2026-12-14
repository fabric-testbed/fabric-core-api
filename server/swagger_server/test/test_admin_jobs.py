"""DB-free tests for W2: the /admin/jobs transition vocabulary and the
governance wiring around it.

The DB-touching CAS behaviour is proved in test_admin_jobs_live.py. Pinned here
are the contracts a reader would otherwise have to infer:

  * which statuses each transition accepts, and — the load-bearing one — that
    ``claimed`` is cancellable by NOBODY, because the lease is the mutex;
  * ``lease_is_live`` treats a missing/naive ``locked_until`` correctly, since
    the whole 423 guard hangs off it;
  * every handler performs its authz check IN BODY (the drift harness scans
    per operation, so a shared helper would hide the signal).
"""

import ast
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

from swagger_server.database.job_queue_ops import (
    ADMIN_CANCELLABLE_STATUSES,
    ADMIN_RETRYABLE_STATUSES,
    lease_is_live,
)
from swagger_server.database.models.job_queue import EnumJobStatus

_REPO_ROOT = Path(__file__).resolve().parents[3]
_HANDLER = (
    _REPO_ROOT
    / "server"
    / "swagger_server"
    / "response_code"
    / "admin_jobs_controller.py"
)
_UTC = timezone.utc


def _job(status, locked_until=None):
    return SimpleNamespace(status=status, locked_until=locked_until, locked_by="w:1")


# ---------------------------------------------------------------------------
# Transition vocabulary
# ---------------------------------------------------------------------------


def test_retry_accepts_only_unfinished_failure_states():
    assert ADMIN_RETRYABLE_STATUSES == (
        EnumJobStatus.dead_letter,
        EnumJobStatus.failed,
    )


def test_retry_does_not_accept_a_succeeded_job():
    # Requeueing success would re-run work that already happened -- for a
    # COmanage saga job that is a duplicate external mutation.
    assert EnumJobStatus.succeeded not in ADMIN_RETRYABLE_STATUSES


def test_cancel_accepts_only_queued():
    assert ADMIN_CANCELLABLE_STATUSES == (EnumJobStatus.queued,)


def test_claimed_is_neither_retryable_nor_cancellable():
    # The lease is the mutex. A claimed job belongs to the worker running it,
    # and no admin verb may take it away -- that is what the 423 guard exists
    # to say.
    assert EnumJobStatus.claimed not in ADMIN_RETRYABLE_STATUSES
    assert EnumJobStatus.claimed not in ADMIN_CANCELLABLE_STATUSES


# ---------------------------------------------------------------------------
# lease_is_live — the 423 guard hangs off this
# ---------------------------------------------------------------------------


def test_live_lease_on_a_claimed_job():
    future = datetime.now(_UTC) + timedelta(minutes=5)
    assert lease_is_live(_job(EnumJobStatus.claimed, future)) is True


def test_expired_lease_is_not_live():
    # Its holder is presumed dead and the stale-lease sweep would recover it
    # anyway, so an admin may act.
    past = datetime.now(_UTC) - timedelta(minutes=5)
    assert lease_is_live(_job(EnumJobStatus.claimed, past)) is False


def test_claimed_with_no_lease_expiry_is_treated_as_live():
    # Unknown expiry must fail CLOSED: assuming a missing lease has expired
    # would hand an admin a job a worker may still be running.
    assert lease_is_live(_job(EnumJobStatus.claimed, None)) is True


def test_naive_lease_timestamp_is_read_as_utc():
    # A naive datetime compared against an aware now() raises TypeError, which
    # would surface as a 500 on the guard itself.
    future = (datetime.now(_UTC) + timedelta(minutes=5)).replace(tzinfo=None)
    assert lease_is_live(_job(EnumJobStatus.claimed, future)) is True


def test_unclaimed_statuses_never_hold_a_lease():
    for status in (
        EnumJobStatus.queued,
        EnumJobStatus.succeeded,
        EnumJobStatus.failed,
        EnumJobStatus.dead_letter,
    ):
        assert lease_is_live(_job(status, None)) is False, status


# ---------------------------------------------------------------------------
# Handler wiring (structural)
# ---------------------------------------------------------------------------


def _handlers():
    tree = ast.parse(_HANDLER.read_text())
    return {
        node.name: node
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name.startswith("admin_jobs")
    }


def test_all_four_operations_are_implemented():
    assert set(_handlers()) == {
        "admin_jobs_get",
        "admin_jobs_uuid_get",
        "admin_jobs_uuid_retry_post",
        "admin_jobs_uuid_cancel_post",
    }


def test_every_handler_is_gated():
    source = _HANDLER.read_text()
    for name, node in _handlers().items():
        decorators = {
            getattr(d, "id", getattr(d, "attr", None)) for d in node.decorator_list
        }
        assert "login_or_token_required" in decorators, name


def test_every_handler_checks_authz_in_body():
    # The drift harness scans each handler for these signals; factoring the
    # check into a shared helper hides them and silently drops the pin.
    source = _HANDLER.read_text()
    for name, node in _handlers().items():
        body = ast.get_source_segment(source, node)
        assert "IdSourceEnum.SERVICES" in body, name
        assert "is_facility_operator" in body, name


def test_both_transitions_guard_on_the_lease():
    source = _HANDLER.read_text()
    for name in ("admin_jobs_uuid_retry_post", "admin_jobs_uuid_cancel_post"):
        body = ast.get_source_segment(source, _handlers()[name])
        # One check protects the initial row; the second protects the CAS-miss
        # re-read when a worker claimed it during the request.
        assert body.count("lease_is_live") >= 2, name
        assert "cors_423" in body, name


def test_retry_handles_the_singleton_collision_as_a_conflict():
    # uq_job_queue_singleton rejects requeueing when a newer active job owns
    # the same (job_type, resource_key). That is a 409, not a 500 from a
    # constraint violation.
    body = ast.get_source_segment(
        _HANDLER.read_text(), _handlers()["admin_jobs_uuid_retry_post"]
    )
    assert "IntegrityError" in body
    assert "cors_409" in body
    assert "rollback" in body


def test_read_handlers_do_not_write():
    source = _HANDLER.read_text()
    for name in ("admin_jobs_get", "admin_jobs_uuid_get"):
        body = ast.get_source_segment(source, _handlers()[name])
        for token in ("admin_retry_job", "admin_cancel_job", "commit("):
            assert token not in body, (name, token)


def test_filtered_pagination_links_keep_both_filters():
    body = ast.get_source_segment(_HANDLER.read_text(), _handlers()["admin_jobs_get"])
    assert "_page_base" in body
    assert '"status": status' in body
    assert '"job_type": job_type' in body


def test_successful_transitions_emit_an_actor_audit_log():
    source = _HANDLER.read_text()
    for name in ("admin_jobs_uuid_retry_post", "admin_jobs_uuid_cancel_post"):
        body = ast.get_source_segment(source, _handlers()[name])
        assert "metricsLogger.info" in body, name
        assert "_actor(api_user, id_source)" in body, name
