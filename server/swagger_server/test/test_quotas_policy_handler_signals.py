"""Quotas policy <-> handler signal pins (step 17f-0).

17f-0 scopes the five quotas operations (domain 5) for the FastAPI port: two
reads (``quotas_get``, ``quotas_uuid_get``) and three writes (``quotas_post``,
``quotas_uuid_put``, ``quotas_uuid_delete``). The quotas writes run through
the step-11c operations control plane, so the walked closure spans four
modules:

    quotas_controller -> quotas_operations -> quotas_core
                                           -> operations_utils

HOW A CALL IS RESOLVED. Every import statement in a module (module level AND
inside functions) goes into that module's import map: ``local name ->
origin``, the origin being the imported ``module.name`` with the leading
``swagger_server.`` dropped (``import a.b`` binds ``a``; ``import a.b as c``
binds ``c -> a.b``). A Name inside a function resolves, in order, to: a pure
local alias (``x = <name or attribute chain>``, followed); a function-local
binding (parameter, assignment/loop/with/except/comprehension target) ->
``local``; a module-level function, class or assignment ->
``<module>.<name>``; a module-level pure alias (followed); an import -> its
origin; a builtin -> ``builtins.<name>``; anything else ->
``unresolved.<name>``. A call target is rendered from that root, with
``.attr`` appended, ``()`` for a call result and ``[]`` for a subscript, so
``FabricQuotas.query.filter_by(...).one_or_none()`` renders as
``database.models.quotas.FabricQuotas.query.filter_by().one_or_none`` and
``session.commit()`` on a parameter as ``local.commit``. A rendered target
that names a function of one of the four modules (by bare name, by import
alias, or as an attribute of the imported module) is an INTERNAL edge and is
walked, for every reference, called or not, and through module-level tables
a function reads (``quotas_operations._EXECUTORS``'s lambdas). Every other
call target is an EXTERNAL callee: recorded, not walked. A handler's
decorators are recorded as ``@<origin>``.

WHAT IT PINS, per op unless noted:

  * the internal CLOSURE, as a snapshot;
  * the EXTERNAL CALLEES, as an EXACT allowlist written below and reviewed by
    hand at 17f-0. Anything new (a COmanage call, an event emit, an HTTP
    client, an unresolved name) is red and named, whatever it is called. This
    is the primary remote-I/O guard; it does not depend on knowing the name
    of a remote call. Of the allowlisted callees exactly one is remote-I/O
    class: ``database.job_queue_ops.enqueue_job`` on the writes. The rest are
    the ORM session/query, codegen models, ``cors_response`` helpers,
    loggers, flask ``request.headers``, stdlib and builtins, plus two that
    are external and NOT walked here: ``people_utils.get_person_by_login_claims``
    (local DB + vouch claims since step 13c; the COmanage bootstrap is
    ``bootstrap_person_from_login_claims``, which is not allowlisted) and the
    ``@login_or_token_required`` decorator, whose Credential Manager refresh
    (``auth_cache_utils``) is shared with every cookie-or-bearer op;
  * every module's IMPORTS against an exact allowlist (statement-level: a new
    module, a new name or a new alias of an allowlisted name is red), plus a
    guard that the three lean modules' allowlists never admit
    ``people_utils``/``decorators``/``vouch_utils`` (worker.py imports
    ``quotas_operations`` to register the job handler);
  * the import-time (module-level) calls of each module, exactly; and that
    the classes in the four modules call nothing but ``super().__init__``;
  * ``enqueue_job``: every reference to ``database.job_queue_ops.enqueue_job``
    in the four modules, however aliased, is counted. There is exactly one,
    and it is the callee of a call inside the top-level ``if respond_async:``
    of ``run_quota_operation`` (the ``Prefer: respond-async`` branch). It is
    A3(a)'s only forbidden element in this domain; amendment A4 (signed 2026-11-19,
    ``docs/step15-gate-decision.md`` section A4) is the ruling that admits it.
    A labelled remote-I/O site list (a denylist of names/prefixes) is kept
    for readable messages only; the allowlists above are what close the hole;
  * the COMMIT sites (calls whose resolved target ends in ``.commit``) per
    function, plus the ``commit=`` wiring that lands the async branch's
    operation row and its job in ONE commit, and the sync terminal transition
    riding the mutation's commit;
  * the ADVISORY-LOCK sites: ``pg_advisory_xact_lock`` (blocking,
    transaction-scoped, never a try-lock) in ``begin_operation`` behind
    ``if resource_uuid is not None:`` and in ``enqueue_job``'s singleton
    path, and nowhere else. That lock serialises ADMISSION only, for the
    resource-keyed ops (PUT and DELETE; POST passes ``resource_uuid=None``).
    Sync execution is covered by the operation LEASE (``start_operation``
    with ``DEFAULT_OPERATION_LEASE_SECONDS``), not by a lock;
  * the policy: ``calls_comanage: false`` and ``sends_email: false`` on all
    five, ``writes_database`` true on exactly the three writes, and the same
    in the generated ``x-fabric-authz.sideEffects`` of swagger.yaml;
  * the one authz shape (``id_source is IdSourceEnum.SERVICES.value or
    api_user.is_facility_operator()``) and its 401-vs-403 deny split.

The worker half (``quotas_job_handler``) is NOT in any handler closure. It is
registered by ``worker.py`` and stays legacy under A4(c).

LIMITS. A local bound from a call result (``fab_quota = ...one_or_none()``)
is ``local``, so a method on it is recorded by attribute chain only
(``local.created_at.isoformat``): still an exact-set member, so a new one is
red, but its origin is not named. Dynamic dispatch (``getattr``,
``importlib``) is visible only through the builtin or import it needs, both
exactly allowlisted. External callees are not walked, so what
``get_person_by_login_claims`` does is pinned by its own tests, not here.

Like the other governance pins this needs no database and boots no Flask
app. It parses ``auth_policy.yaml``, ``swagger.yaml`` and six source files.
The source reader is module-level (``_read_source``), and the self-checks at
the bottom feed modified source through the same model, one realistic
regression per fixture, each asserted red.

Run:
    uv run pytest -q server/swagger_server/test/test_quotas_policy_handler_signals.py
"""

from __future__ import absolute_import

import ast
import builtins
import functools
import os

import pytest


def _load_harness():
    """Import _harness_util resiliently (same fallback as the drift suite)."""
    try:
        from swagger_server.test import _harness_util as h  # noqa: WPS433

        return h
    except Exception:  # pragma: no cover - env-dependent fallback
        import importlib.util

        path = os.path.join(
            os.path.dirname(os.path.abspath(__file__)), "_harness_util.py"
        )
        spec = importlib.util.spec_from_file_location("_17f_harness_util", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module


_h = _load_harness()

# .../server/swagger_server/test -> .../server/swagger_server
_SWAGGER_SERVER_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_RESPONSE_CODE_DIR = os.path.join(_SWAGGER_SERVER_DIR, "response_code")
_DATABASE_DIR = os.path.join(_SWAGGER_SERVER_DIR, "database")

# The walked modules: key -> (dotted name, file). job_queue_ops is parsed for
# enqueue_job's own lock and commit facts but is NOT walked: enqueue_job is the
# closure's one remote-I/O-class leaf, recorded where it is called.
MODULES = {
    "controller": (
        "swagger_server.response_code.quotas_controller",
        os.path.join(_RESPONSE_CODE_DIR, "quotas_controller.py"),
    ),
    "operations": (
        "swagger_server.response_code.quotas_operations",
        os.path.join(_RESPONSE_CODE_DIR, "quotas_operations.py"),
    ),
    "core": (
        "swagger_server.response_code.quotas_core",
        os.path.join(_RESPONSE_CODE_DIR, "quotas_core.py"),
    ),
    "ops_utils": (
        "swagger_server.response_code.operations_utils",
        os.path.join(_RESPONSE_CODE_DIR, "operations_utils.py"),
    ),
}
WALKED = ("controller", "operations", "core", "ops_utils")
LEAN = ("operations", "core", "ops_utils")
_JOB_QUEUE_OPS = os.path.join(_DATABASE_DIR, "job_queue_ops.py")
_WORKER = os.path.join(_SWAGGER_SERVER_DIR, "worker.py")
_PKG = "swagger_server."
_BUILTINS = frozenset(dir(builtins))


def _short(dotted):
    return dotted[len(_PKG) :] if dotted.startswith(_PKG) else dotted


# ---------------------------------------------------------------------------
# Vocabulary
# ---------------------------------------------------------------------------

ENQUEUE_ORIGIN = "database.job_queue_ops.enqueue_job"
# A4(f)'s single async-branch site: (module, function, the Name the
# top-level `if` tests). _enqueue_violations reads it, and
# test_fastapi_pilot grants the ported enqueue ops their `enqueue_job`
# exemption only while enqueue_site_problems() below is empty for it.
ENQUEUE_SITE = ("response_code.quotas_operations", "run_quota_operation", "respond_async")
CORS = "response_code.cors_response."

# Labelling only (readable messages). Completeness comes from the exact
# allowlists below, not from this list.
REMOTE_IO_PREFIXES = (
    "database.job_queue_ops.",
    "response_code.events_utils.",
    "response_code.email_outbox_utils.",
    "response_code.comanage_utils.",
    "response_code.job_queue_utils.",
    "response_code.registry_client.",
    "response_code.person_refresh.",
    "response_code.project_mutations.",
    "response_code.sshkeys_utils.",
    "response_code.people_utils.api",
    "response_code.people_utils.bootstrap_person_from_login_claims",
    "comanage_api",
    "smtplib",
    "requests",
    "httpx",
    "urllib",
    "aiohttp",
    "socket.create_connection",
)
REMOTE_IO_NAMES = {
    "enqueue_job",
    "enqueue_person_refresh",
    "emit_domain_event",
    "emit_domain_event_idempotent",
    "emit_project_email_event",
    "core_api_send_email",
    "send_message",
    "sendmail",
    "send_email",
    "create_comanage_role",
    "delete_comanage_role",
    "update_comanage_role",
    "run_comanage_saga",
    "urlopen",
}

LEAN_FORBIDDEN_IMPORT_MODULES = (
    "swagger_server.response_code.people_utils",
    "swagger_server.response_code.decorators",
    "swagger_server.response_code.vouch_utils",
)

# ---------------------------------------------------------------------------
# The 17f-0 reading of the code. A code edit that disagrees with these tables
# fails a pin. Line numbers are at 17f-0.
# ---------------------------------------------------------------------------

_WRITE_CORE = [
    # quotas_operations
    "_accepted_response",
    "_api_lock_owner",
    "_error_response",
    "_json_response",
    "_replay_response",
    "_terminal_transition_lost_details",
    "execute_quota_operation",
    "operation_location",
    "read_operation_headers",
    "run_quota_operation",
    # quotas_core: all three executors, through the _EXECUTORS table
    "_conflict_details",
    "_require_project",
    "_validate_resource_type",
    "_validate_resource_unit",
    "execute_quota_create",
    "execute_quota_delete",
    "execute_quota_update",
    "no_content_dict",
    "quota_details_dict",
    "validate_quota_create",
    # operations_utils
    "_active_operation_select",
    "_finish",
    "_find_replay",
    "_first_scalar",
    "_guarded_select",
    "_redact",
    "_replay_select",
    "_session_or_default",
    "_utcnow",
    "active_operation_advisory_key",
    "begin_operation",
    "complete_operation",
    "fail_operation",
    "operations_json_max_bytes",
    "sanitize_json",
    "start_operation",
]

# commit sites (calls resolving to `<...>.commit`) per function, for every
# function in a write closure that has any. operations_utils' `if commit:
# session.commit()` early returns count: each is a commit the caller can reach.
_WRITE_COMMITS = {
    "execute_quota_operation": 3,  # quotas_operations :211 :230 :246
    "_finish": 1,  # operations_utils :100
    "begin_operation": 5,  # :251 :264 :271 :295 :303 (and _finish at :286)
    "start_operation": 1,  # :329 (the not-pending early return)
    "complete_operation": 1,  # :395 (the guard-failed early return; success goes via _finish)
    "fail_operation": 1,  # :425 (same shape)
}

# --- external callees (hand-reviewed at 17f-0) ------------------------------
# Every entry is local computation, the ORM, a codegen model, a cors_* helper,
# a logger, flask's request object, stdlib or a builtin, EXCEPT
# database.job_queue_ops.enqueue_job (the async branch; DB write, A3(a)).
# people_utils.get_person_by_login_claims and @login_or_token_required are
# external and not walked (see the module docstring).

# every handler: identity + authz + the cors_500 catch-all
_HANDLER_COMMON = {
    "@response_code.decorators.login_or_token_required",
    "response_code.people_utils.get_person_by_login_claims",
    "local.is_facility_operator",  # api_user.is_facility_operator()
    "api_logger.consoleLogger.error",
    "literal.str.format",
    CORS + "cors_500",
}

_READ_LIST_EXTERNALS = _HANDLER_COMMON | {
    "builtins.print",  # quotas_get :50 print(id_source) -- stdout, not remote
    "builtins.int",
    "builtins.len",
    "database.models.projects.FabricProjects.query.filter_by",
    "database.models.projects.FabricProjects.query.filter_by().one_or_none",
    "database.models.quotas.FabricQuotas.query.filter",
    "database.models.quotas.FabricQuotas.query.filter().order_by",
    "database.models.quotas.FabricQuotas.query.filter().order_by().paginate",
    "models.quotas.Quotas",
    "models.quotas_one.QuotasOne",
    "models.quotas_one.QuotasOneResourceType",
    "models.status200_ok_paginated.Status200OkPaginatedLinks",
    "local.created_at.isoformat",
    "local.updated_at.isoformat",
    "local.results.append",
    "local.format",  # _URL_OFFSET_LIMIT.format / base.format
    CORS + "cors_200",
    CORS + "cors_401",
    CORS + "cors_404",
}

_READ_ONE_EXTERNALS = _HANDLER_COMMON | {
    "builtins.len",
    "database.models.quotas.FabricQuotas.query.filter_by",
    "database.models.quotas.FabricQuotas.query.filter_by().one_or_none",
    "models.quotas_details.QuotasDetails",
    "models.quotas_one.QuotasOne",
    "models.quotas_one.QuotasOneResourceType",
    "local.created_at.isoformat",
    "local.updated_at.isoformat",
    CORS + "cors_200",
    CORS + "cors_403",
    CORS + "cors_404",
}

# the shared write path: run_quota_operation and everything under it
_WRITE_PATH_EXTERNALS = {
    # quotas_operations
    ENQUEUE_ORIGIN,  # run_quota_operation, `if respond_async:` only
    "flask.request.headers.get",
    "local.strip",
    "local.strip().casefold",
    "local.split",
    "os.getpid",
    "socket.gethostname",
    "copy.deepcopy",
    "json.dumps",
    "response_code.cors_response.cors_response",
    "response_code.cors_response.delete_none",
    CORS + "cors_202",
    CORS + "cors_400",
    CORS + "cors_404",
    CORS + "cors_409",
    CORS + "cors_423",
    CORS + "cors_500",
    "models.status200_ok_no_content.Status200OkNoContent",
    "models.status200_ok_no_content.Status200OkNoContentResults",
    "database.models.operations.FabricOperation",
    "database.models.operations.FabricOperation.query.filter_by",
    "database.models.operations.FabricOperation.query.filter_by().one_or_none",
    "database.db.db.session.commit",
    "database.db.db.session.rollback",
    "database.db.db.session.expire_all",
    "api_logger.consoleLogger.error",
    "api_logger.metricsLogger.info",
    "local",  # executor(...): a bare call of a local, the _EXECUTORS lambda (walked as a table)
    "local.get",
    "builtins.isinstance",
    "builtins.str",
    "builtins.len",
    "literal.str.format",
    "response_code.quotas_operations.QuotaOperationTerminalTransitionError",
    # quotas_core
    "datetime.datetime.now",
    "uuid.uuid4",
    "builtins.str().casefold",
    "database.db.db.session.add",
    "database.db.db.session.delete",
    "database.db.db.session.flush",
    "database.models.projects.FabricProjects.query.filter_by",
    "database.models.projects.FabricProjects.query.filter_by().one_or_none",
    "database.models.quotas.FabricQuotas",
    "database.models.quotas.FabricQuotas.query.filter_by",
    "database.models.quotas.FabricQuotas.query.filter_by().one_or_none",
    "local.created_at.isoformat",  # quota_details_dict
    "local.updated_at.isoformat",
    "response_code.quotas_core.QuotaConflictError",
    "response_code.quotas_core.QuotaNotFoundError",
    "response_code.quotas_core.QuotaValidationError",
    # operations_utils
    "local.commit",  # session.commit() on the caller's session
    "local.flush",
    "local.rollback",
    "local.add",
    "local.execute",
    "local.execute().scalars",
    "local.execute().scalars().first",
    "local.where",
    "local.limit",
    "local.limit().with_for_update",
    "local.items",
    "builtins.any",
    "builtins.int",
    "datetime.timedelta",
    "os.getenv",  # operations_json_max_bytes: FABRIC_OPERATIONS_JSON_MAX_BYTES
    "json.dumps().encode",
    "sqlalchemy.select",
    "sqlalchemy.select().where",
    "sqlalchemy.select().where().limit",
    "sqlalchemy.text",
    "database.advisory_lock.advisory_key",
    "database.models.operations.FabricOperation.status.in_",
    "database.models.operations.FabricOperation.resource_uuid.is_",
}

_WRITE_HANDLER_COMMON = _HANDLER_COMMON | {
    "database.models.quotas.FabricQuotas.query.filter_by",
    "database.models.quotas.FabricQuotas.query.filter_by().one_or_none",
    "builtins.str",
    CORS + "cors_403",
}

EXTERNALS = {
    "quotas_get": _READ_LIST_EXTERNALS,
    "quotas_uuid_get": _READ_ONE_EXTERNALS,
    "quotas_post": _WRITE_PATH_EXTERNALS
    | _WRITE_HANDLER_COMMON
    | {
        "math.isclose",
        "builtins.float",
        "builtins.len",
        "local.to_dict",  # body.to_dict()
        "database.models.projects.FabricProjects.query.filter_by",
        "database.models.projects.FabricProjects.query.filter_by().one_or_none",
        CORS + "cors_400",
        CORS + "cors_404",
    },
    "quotas_uuid_delete": _WRITE_PATH_EXTERNALS
    | _WRITE_HANDLER_COMMON
    | {
        CORS + "cors_404",
    },
    "quotas_uuid_put": _WRITE_PATH_EXTERNALS
    | _WRITE_HANDLER_COMMON
    | {
        "local.to_dict",
        CORS + "cors_404",
    },
}

# --- imports (statement-level, every import anywhere in the module) ---------
IMPORTS = {
    "controller": [
        "from swagger_server.api_logger import consoleLogger",
        "from swagger_server.database.models.projects import FabricProjects",
        "from swagger_server.database.models.quotas import EnumResourceTypes",
        "from swagger_server.database.models.quotas import EnumResourceUnits",
        "from swagger_server.database.models.quotas import FabricQuotas",
        "from swagger_server.models.quotas import Quotas",
        "from swagger_server.models.quotas_details import QuotasDetails",
        "from swagger_server.models.quotas_one import QuotasOne",
        "from swagger_server.models.quotas_one import QuotasOneResourceType",
        "from swagger_server.models.quotas_post import QuotasPost",
        "from swagger_server.models.status200_ok_paginated import Status200OkPaginatedLinks",
        "from swagger_server.response_code.cors_response import cors_200",
        "from swagger_server.response_code.cors_response import cors_400",
        "from swagger_server.response_code.cors_response import cors_401",
        "from swagger_server.response_code.cors_response import cors_403",
        "from swagger_server.response_code.cors_response import cors_404",
        "from swagger_server.response_code.cors_response import cors_500",
        "from swagger_server.response_code.decorators import login_or_token_required",
        "from swagger_server.response_code.people_utils import get_person_by_login_claims",
        "from swagger_server.response_code.quotas_operations import OPERATION_TYPE_CREATE",
        "from swagger_server.response_code.quotas_operations import OPERATION_TYPE_DELETE",
        "from swagger_server.response_code.quotas_operations import OPERATION_TYPE_UPDATE",
        "from swagger_server.response_code.quotas_operations import replay_quota_operation_if_present",
        "from swagger_server.response_code.quotas_operations import run_quota_operation",
        "from swagger_server.response_code.vouch_utils import IdSourceEnum",
        "import math",
        "import os",
    ],
    "operations": [
        "from copy import deepcopy",
        "from flask import request",
        "from swagger_server.api_logger import consoleLogger",
        "from swagger_server.api_logger import metricsLogger",
        "from swagger_server.database.db import db",
        "from swagger_server.database.job_queue_ops import enqueue_job",
        "from swagger_server.database.models.operations import EnumOperationStatus",
        "from swagger_server.database.models.operations import FabricOperation",
        "from swagger_server.models.status200_ok_no_content import Status200OkNoContent",
        "from swagger_server.models.status200_ok_no_content import Status200OkNoContentResults",
        "from swagger_server.response_code.cors_response import _INDENT",
        "from swagger_server.response_code.cors_response import cors_202",
        "from swagger_server.response_code.cors_response import cors_400",
        "from swagger_server.response_code.cors_response import cors_404",
        "from swagger_server.response_code.cors_response import cors_409",
        "from swagger_server.response_code.cors_response import cors_423",
        "from swagger_server.response_code.cors_response import cors_500",
        "from swagger_server.response_code.cors_response import cors_response",
        "from swagger_server.response_code.cors_response import delete_none",
        "from swagger_server.response_code.operations_utils import DEFAULT_OPERATION_LEASE_SECONDS",
        "from swagger_server.response_code.operations_utils import begin_operation",
        "from swagger_server.response_code.operations_utils import complete_operation",
        "from swagger_server.response_code.operations_utils import fail_operation",
        "from swagger_server.response_code.operations_utils import start_operation",
        "from swagger_server.response_code.quotas_core import QuotaOperationError",
        "from swagger_server.response_code.quotas_core import execute_quota_create",
        "from swagger_server.response_code.quotas_core import execute_quota_delete",
        "from swagger_server.response_code.quotas_core import execute_quota_update",
        "import json",
        "import os",
        "import socket",
    ],
    "core": [
        "from datetime import datetime",
        "from datetime import timezone",
        "from sqlalchemy.exc import IntegrityError",
        "from swagger_server.database.db import db",
        "from swagger_server.database.models.projects import FabricProjects",
        "from swagger_server.database.models.quotas import EnumResourceTypes",
        "from swagger_server.database.models.quotas import EnumResourceUnits",
        "from swagger_server.database.models.quotas import FabricQuotas",
        "from uuid import uuid4",
    ],
    "ops_utils": [
        "from datetime import datetime",
        "from datetime import timedelta",
        "from datetime import timezone",
        "from sqlalchemy import select",
        "from sqlalchemy import text",
        "from sqlalchemy.exc import IntegrityError",
        "from swagger_server.database.advisory_lock import advisory_key",
        "from swagger_server.database.db import db",
        "from swagger_server.database.models.operations import EnumOperationStatus",
        "from swagger_server.database.models.operations import FabricOperation",
        "from typing import Any",
        "from uuid import uuid4",
        "import json",
        "import os",
    ],
}

# import-time calls (module level, outside functions, classes and lambdas)
MODULE_LEVEL_CALLS = {
    "controller": ["os.getenv"],
    "operations": ["os.getenv"],
    "core": [],
    "ops_utils": [],
}
CLASS_BODY_CALLS = {"builtins.super", "builtins.super().__init__"}

QUOTAS_SNAPSHOT = {
    "quotas_get": {
        "write": False,
        "deny_status": 401,  # :112 -- the reads disagree: GET list 401s, the rest 403
        "closure": ["quotas_get"],
        "commits": {},
        "remote_io": [],
    },
    "quotas_uuid_get": {
        "write": False,
        "deny_status": 403,  # :277
        "closure": ["quotas_uuid_get"],
        "commits": {},
        "remote_io": [],
    },
    "quotas_post": {
        "write": True,
        "deny_status": 403,  # :176
        "resource_uuid_arg": "None",  # :167 -- a create takes NO admission lock
        "operation_type": "OPERATION_TYPE_CREATE",
        "closure": sorted(["quotas_post"] + _WRITE_CORE),
        "commits": _WRITE_COMMITS,
        "remote_io": ["run_quota_operation:" + ENQUEUE_ORIGIN],
    },
    "quotas_uuid_delete": {
        "write": True,
        "deny_status": 403,  # :218
        "resource_uuid_arg": "str(fab_quota.uuid)",  # :209
        "operation_type": "OPERATION_TYPE_DELETE",
        # :199 the Idempotency-Key replay BEFORE the 404 pre-check
        "closure": sorted(
            ["quotas_uuid_delete", "replay_quota_operation_if_present"] + _WRITE_CORE
        ),
        "commits": _WRITE_COMMITS,
        "remote_io": ["run_quota_operation:" + ENQUEUE_ORIGIN],
    },
    "quotas_uuid_put": {
        "write": True,
        "deny_status": 403,  # :322
        "resource_uuid_arg": "str(fab_quota.uuid)",  # :313
        "operation_type": "OPERATION_TYPE_UPDATE",
        "closure": sorted(["quotas_uuid_put"] + _WRITE_CORE),
        "commits": _WRITE_COMMITS,
        "remote_io": ["run_quota_operation:" + ENQUEUE_ORIGIN],
    },
}

QUOTAS_OPS = sorted(QUOTAS_SNAPSHOT)
QUOTAS_READ_OPS = [op for op in QUOTAS_OPS if not QUOTAS_SNAPSHOT[op]["write"]]
QUOTAS_WRITE_OPS = [op for op in QUOTAS_OPS if QUOTAS_SNAPSHOT[op]["write"]]

# (module, function) -> number of pg_advisory_xact_lock statements. Anywhere
# else in the walked modules, or a try-lock anywhere, fails.
ADVISORY_LOCK_SITES = {
    ("ops_utils", "begin_operation"): 1,  # operations_utils :255
}
ENQUEUE_LOCK_SITES = {"enqueue_job": 1}  # job_queue_ops :225


# ---------------------------------------------------------------------------
# Readers (module-level so a mutation check can feed modified source)
# ---------------------------------------------------------------------------


@functools.lru_cache(maxsize=None)
def _policy_ops():
    return _h.policy_operations(_h.load_policy())


@functools.lru_cache(maxsize=None)
def _spec_ops():
    return _h.swagger_operation_map(_h.load_swagger())


def _read_source(path):
    """Source text of one file. The mutation hook: patch this."""
    with open(path, "r") as fh:
        return fh.read()


def _trees():
    return {key: ast.parse(_read_source(path)) for key, (_d, path) in MODULES.items()}


def _module_functions(tree):
    return {
        node.name: node
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }


def _is_chain(expr):
    """A pure name/attribute chain (``a``, ``a.b.c``): no call, no subscript."""
    while isinstance(expr, ast.Attribute):
        expr = expr.value
    return isinstance(expr, ast.Name)


def _outer_lambdas(expr):
    """The lambdas in ``expr`` that are not nested inside another lambda."""
    if isinstance(expr, ast.Lambda):
        return [expr]
    out = []
    for child in ast.iter_child_nodes(expr):
        out.extend(_outer_lambdas(child))
    return out


def _abs_module(dotted_self, node):
    """Absolute module of an ImportFrom (relative imports resolved)."""
    if not node.level:
        return node.module or ""
    base = dotted_self.split(".")[: -node.level]
    return ".".join(base + ([node.module] if node.module else []))


def _import_bindings(dotted_self, tree):
    """(``{local name: origin}``, sorted statement strings, conflicts).

    Every import anywhere in the module (function-level ones included)."""
    bindings = {}
    statements = []
    conflicts = []

    def bind(local, origin):
        if local in bindings and bindings[local] != origin:
            conflicts.append((local, bindings[local], origin))
        bindings[local] = origin

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                if a.asname:
                    statements.append("import %s as %s" % (a.name, a.asname))
                    bind(a.asname, _short(a.name))
                else:
                    statements.append("import %s" % a.name)
                    first = a.name.split(".")[0]
                    bind(first, _short(first))
        elif isinstance(node, ast.ImportFrom):
            module = _abs_module(dotted_self, node)
            for a in node.names:
                text = "from %s import %s" % (module, a.name)
                if a.asname:
                    text += " as %s" % a.asname
                statements.append(text)
                if a.name != "*":
                    bind(a.asname or a.name, _short(module + "." + a.name))
    return bindings, sorted(statements), conflicts


class _Scope:
    """Function-local bindings and pure aliases of one function/table."""

    def __init__(self, node):
        self.locals = set()
        self.aliases = {}
        for n in ast.walk(node):
            if isinstance(n, ast.arg):
                self.locals.add(n.arg)
            elif isinstance(n, ast.Name) and isinstance(n.ctx, (ast.Store, ast.Del)):
                self.locals.add(n.id)
            elif isinstance(n, ast.ExceptHandler) and n.name:
                self.locals.add(n.name)
            elif (
                isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
                and n is not node
            ):
                self.locals.add(n.name)
            if isinstance(n, (ast.Assign, ast.NamedExpr)) and _is_chain(n.value):
                targets = n.targets if isinstance(n, ast.Assign) else [n.target]
                for t in targets:
                    if isinstance(t, ast.Name):
                        self.aliases[t.id] = n.value


class _Model:
    """The parsed module set: definitions, imports and call resolution."""

    def __init__(self, trees):
        self.trees = trees
        self.functions = {}
        self.classes = {}
        self.tables = {}  # module-level non-alias assignments
        self.module_aliases = {}  # module-level pure aliases
        self.imports = {}
        self.import_statements = {}
        self.import_conflicts = {}
        self.internal = {}  # "<short module>.<fn>" -> (key, fn)
        self._scopes = {}
        for key, tree in trees.items():
            dotted = MODULES[key][0]
            self.functions[key] = _module_functions(tree)
            self.classes[key] = {
                n.name: n for n in tree.body if isinstance(n, ast.ClassDef)
            }
            tables, aliases = {}, {}
            for node in tree.body:
                targets, value = [], None
                if isinstance(node, ast.Assign):
                    targets, value = node.targets, node.value
                elif isinstance(node, ast.AnnAssign) and node.value is not None:
                    targets, value = [node.target], node.value
                for t in targets:
                    if isinstance(t, ast.Name):
                        (aliases if _is_chain(value) else tables)[t.id] = value
            self.tables[key], self.module_aliases[key] = tables, aliases
            (
                self.imports[key],
                self.import_statements[key],
                self.import_conflicts[key],
            ) = _import_bindings(dotted, tree)
            for fn in self.functions[key]:
                self.internal["%s.%s" % (_short(dotted), fn)] = (key, fn)

    def scope(self, node):
        if id(node) not in self._scopes:
            self._scopes[id(node)] = _Scope(node)
        return self._scopes[id(node)]

    # --- rendering ---------------------------------------------------------

    def _name(self, module, scope, name, seen):
        if scope is not None:
            if name in scope.aliases and name not in seen:
                return self.render(module, scope, scope.aliases[name], seen | {name})
            if name in scope.locals:
                return "local"
        if (
            name in self.functions[module]
            or name in self.classes[module]
            or name in self.tables[module]
        ):
            return "%s.%s" % (_short(MODULES[module][0]), name)
        if name in self.module_aliases[module] and ("<m>" + name) not in seen:
            return self.render(
                module, None, self.module_aliases[module][name], seen | {"<m>" + name}
            )
        if name in self.imports[module]:
            return self.imports[module][name]
        if name in _BUILTINS:
            return "builtins." + name
        return "unresolved." + name

    def render(self, module, scope, expr, seen=frozenset()):
        if isinstance(expr, ast.Name):
            return self._name(module, scope, expr.id, seen)
        if isinstance(expr, ast.Attribute):
            return self.render(module, scope, expr.value, seen) + "." + expr.attr
        if isinstance(expr, ast.Call):
            return self.render(module, scope, expr.func, seen) + "()"
        if isinstance(expr, ast.Subscript):
            return self.render(module, scope, expr.value, seen) + "[]"
        if isinstance(expr, ast.Constant):
            return "literal." + type(expr.value).__name__
        if isinstance(expr, ast.JoinedStr):
            return "literal.str"
        return "expr." + type(expr).__name__

    def resolve_internal(self, rendered):
        return self.internal.get(rendered)

    # --- per-function views -------------------------------------------------

    def bodies(self, module, node, run_time_only=False):
        """[(body, scope)]: the function, plus module tables it reads.

        With ``run_time_only`` a table contributes only its outermost
        lambdas (what runs when the table is dispatched); its other calls
        run at import and are pinned by the module-level-calls test."""
        scope = self.scope(node)
        out = [(node, scope)]
        names = {
            n.id
            for n in ast.walk(node)
            if isinstance(n, ast.Name)
            and isinstance(n.ctx, ast.Load)
            and n.id not in scope.locals
        }
        for name in sorted(names & set(self.tables[module])):
            table = self.tables[module][name]
            parts = _outer_lambdas(table) if run_time_only else [table]
            out.extend((part, self.scope(part)) for part in parts)
        return out

    def calls(self, module, node):
        """[(rendered target, call node)] for every call in the function
        (and the tables it reads), plus ``@decorator`` pseudo-entries."""
        out = []
        for body, scope in self.bodies(module, node, run_time_only=True):
            for call in ast.walk(body):
                if isinstance(call, ast.Call):
                    out.append((self.render(module, scope, call.func), call))
        for dec in getattr(node, "decorator_list", []):
            out.append(("@" + self.render(module, None, dec), None))
        return out

    def references(self, module, node):
        """Rendered Name/Attribute loads (called or not), for edge-following."""
        out = []
        for body, scope in self.bodies(module, node):
            for n in ast.walk(body):
                if isinstance(n, (ast.Name, ast.Attribute)) and isinstance(
                    n.ctx, ast.Load
                ):
                    out.append((self.render(module, scope, n), n))
        return out


def _closure(model, handler):
    """Every (module, function) reachable from controller.<handler> through a
    reference that resolves to a function of the four walked modules
    (directly, through an import alias, through a module attribute, or
    through a module-level table the function reads).

    Returns ``{function name: (module key, node)}``. Function names are
    unique across the four modules today, and that is asserted, so a later
    same-name helper cannot hide behind another.
    """
    assert handler in model.functions["controller"], (
        "handler %r not in quotas_controller" % handler
    )
    seen = {}
    stack = [("controller", handler)]
    while stack:
        module, name = stack.pop()
        if name in seen:
            assert seen[name][0] == module, (
                "two closure functions named %r (%s and %s): the snapshot keys by name"
                % (name, seen[name][0], module)
            )
            continue
        node = model.functions[module][name]
        seen[name] = (module, node)
        for rendered, _n in model.references(module, node):
            hit = model.resolve_internal(rendered)
            if hit is not None and hit[1] not in seen:
                stack.append(hit)
    return seen


def _externals(model, closure):
    """The set of external callees over a closure."""
    out = set()
    for _name, (module, node) in closure.items():
        for rendered, _c in model.calls(module, node):
            if model.resolve_internal(rendered) is None:
                out.add(rendered)
    return out


def _is_remote_io(rendered):
    target = rendered.lstrip("@")
    last = target.replace("()", "").replace("[]", "").rsplit(".", 1)[-1]
    return target.startswith(REMOTE_IO_PREFIXES) or last in REMOTE_IO_NAMES


def _remote_io_sites(model, closure):
    """Sorted ``"<function>:<target>"`` for every remote-I/O-labelled call
    in the closure (duplicates kept: two enqueues show twice)."""
    hits = []
    for name, (module, node) in closure.items():
        for rendered, _c in model.calls(module, node):
            if _is_remote_io(rendered):
                hits.append("%s:%s" % (name, rendered))
    return sorted(hits)


def _commit_sites(model, closure):
    """``{function: count of calls resolving to <...>.commit}``."""
    out = {}
    for name, (module, node) in closure.items():
        n = sum(1 for r, _c in model.calls(module, node) if r.endswith(".commit"))
        if n:
            out[name] = n
    return out


def _advisory_lock_calls(node):
    """The ``text("... pg_*advisory* ...")`` string constants inside ``node``."""
    found = []
    for n in ast.walk(node):
        if isinstance(n, ast.Constant) and isinstance(n.value, str):
            if "advisory" in n.value and "pg_" in n.value:
                found.append(n.value)
    return found


def _signals(handler, model=None):
    model = model or _Model(_trees())
    closure = _closure(model, handler)
    return {
        "closure": sorted(closure),
        "externals": _externals(model, closure),
        "commits": _commit_sites(model, closure),
        "remote_io": _remote_io_sites(model, closure),
        "_closure": closure,
        "_model": model,
    }


@functools.lru_cache(maxsize=None)
def _cached_signals(handler):
    return _signals(handler)


def _fn(model, module, name):
    return model.functions[module][name]


def _calls_to(model, module, node, target):
    """Call nodes in ``node`` whose resolved target is ``target`` (an origin
    string, or a ``(module key, function)`` internal pair)."""
    out = []
    for rendered, call in model.calls(module, node):
        if call is None:
            continue
        if isinstance(target, tuple):
            if model.resolve_internal(rendered) == target:
                out.append(call)
        elif rendered == target:
            out.append(call)
    return out


def _calls_in(node):
    return [n for n in ast.walk(node) if isinstance(n, ast.Call)]


def _external_diff(model, op_id):
    found = _signals(op_id, model)["externals"]
    want = EXTERNALS[op_id]
    return sorted(found - want), sorted(want - found)


def _enqueue_violations(model):
    """Every reference to enqueue_job in the four modules, however aliased:
    exactly one, the callee of a call in run_quota_operation's top-level
    ``if respond_async:``. Returns a list of problems (empty = pinned)."""
    site_module = {_short(d): k for k, (d, _p) in MODULES.items()}[ENQUEUE_SITE[0]]
    site_fn, site_branch = ENQUEUE_SITE[1], ENQUEUE_SITE[2]
    problems = []
    refs = []
    for module in WALKED:
        for name, node in model.functions[module].items():
            for rendered, n in model.references(module, node):
                if rendered == ENQUEUE_ORIGIN:
                    refs.append((module, name, n))
        for cname, cnode in model.classes[module].items():
            for n in ast.walk(cnode):
                if isinstance(n, (ast.Name, ast.Attribute)) and isinstance(
                    n.ctx, ast.Load
                ):
                    if model.render(module, model.scope(cnode), n) == ENQUEUE_ORIGIN:
                        refs.append((module, cname, n))
    if len(refs) != 1:
        problems.append(
            "%d references to %s: %r"
            % (len(refs), ENQUEUE_ORIGIN, [(m, f) for m, f, _n in refs])
        )
    run = _fn(model, site_module, site_fn)
    async_ifs = [
        n
        for n in run.body
        if isinstance(n, ast.If)
        and isinstance(n.test, ast.Name)
        and n.test.id == site_branch
    ]
    if len(async_ifs) != 1:
        problems.append("one top-level `if %s:` expected" % site_branch)
        return problems
    inside = {id(c.func) for s in async_ifs[0].body for c in _calls_in(s)}
    for module, name, n in refs:
        if (module, name) != (site_module, site_fn) or id(
            n
        ) not in inside:
            problems.append(
                "enqueue_job referenced outside `if respond_async:` of "
                "run_quota_operation: %s.%s line %s"
                % (module, name, getattr(n, "lineno", "?"))
            )
    return problems


# ---------------------------------------------------------------------------
# Pins: the op set and the policy
# ---------------------------------------------------------------------------


def test_the_five_quotas_ops_are_the_policy_quotas_ops():
    """Every policy op routed to quotas_controller is in the snapshot, and
    nothing else: a sixth quotas op would otherwise be unpinned."""
    routed = sorted(
        op_id
        for op_id, pol in _policy_ops().items()
        if (pol.get("handler") or "").startswith("response_code.quotas_controller.")
    )
    assert routed == QUOTAS_OPS, (
        "policy routes %r to quotas_controller; the 17f-0 snapshot pins %r"
        % (routed, QUOTAS_OPS)
    )
    for op_id in QUOTAS_OPS:
        assert _policy_ops()[op_id]["handler"] == (
            "response_code.quotas_controller." + op_id
        )


@pytest.mark.parametrize("op_id", QUOTAS_OPS)
def test_policy_declares_no_comanage_no_email_and_writes_exactly_the_writes(op_id):
    """A3(c) as far as the policy goes: calls_comanage and sends_email are
    false on all five. writes_database is true on exactly the three writes.
    The generated x-fabric-authz block in swagger.yaml says the same."""
    side = _policy_ops()[op_id].get("side_effects") or {}
    want_write = QUOTAS_SNAPSHOT[op_id]["write"]
    assert side == {
        "calls_comanage": False,
        "writes_database": want_write,
        "sends_email": False,
    }, "%s: auth_policy.yaml side_effects %r" % (op_id, side)
    spec_side = (_spec_ops()[op_id].get("x-fabric-authz") or {}).get("sideEffects")
    assert spec_side == {
        "callsComanage": False,
        "writesDatabase": want_write,
        "sendsEmail": False,
    }, "%s: swagger.yaml x-fabric-authz.sideEffects %r" % (op_id, spec_side)


def test_the_write_methods_include_put():
    """Domain 5 is the first PUT-carrying domain: the step-17 tooling's
    GET/POST/PATCH/DELETE grammar does not admit quotas_uuid_put as it stands
    (17f-0 inventory). Pinned here so the method is never in doubt."""
    methods = {op: _policy_ops()[op]["method"] for op in QUOTAS_OPS}
    assert methods == {
        "quotas_get": "get",
        "quotas_post": "post",
        "quotas_uuid_delete": "delete",
        "quotas_uuid_get": "get",
        "quotas_uuid_put": "put",
    }


# ---------------------------------------------------------------------------
# Pins: closure, external callees, imports, remote I/O, commits
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("op_id", QUOTAS_OPS)
def test_closure_matches_snapshot(op_id):
    found = _cached_signals(op_id)["closure"]
    assert found == QUOTAS_SNAPSHOT[op_id]["closure"], (
        "%s: module-local closure changed: added %s, dropped %s"
        % (
            op_id,
            sorted(set(found) - set(QUOTAS_SNAPSHOT[op_id]["closure"])),
            sorted(set(QUOTAS_SNAPSHOT[op_id]["closure"]) - set(found)),
        )
    )


@pytest.mark.parametrize("op_id", QUOTAS_OPS)
def test_external_callees_are_exactly_the_allowlist(op_id):
    """The primary remote-I/O guard: the set of origin-qualified external
    callees over the closure equals the hand-reviewed allowlist. A new one is
    red by name, whether or not anything knows it to be remote."""
    added, dropped = _external_diff(_cached_signals(op_id)["_model"], op_id)
    assert not added and not dropped, (
        "%s: external callees changed.\n  NEW (review each for remote I/O "
        "before allowlisting; a domain event, COmanage call, SMTP send or HTTP "
        "client here takes quotas outside A3 AND A4): %s\n"
        "  GONE: %s" % (op_id, added, dropped)
    )


def test_no_call_target_is_unresolved():
    """Every call in the four modules resolves to a local, a definition, an
    import or a builtin. An ``unresolved.*`` target means the resolver missed
    a binding, which would make the allowlists vacuous for that call."""
    model = _Model(_trees())
    bad = []
    for module in WALKED:
        for name, node in model.functions[module].items():
            for rendered, _c in model.calls(module, node):
                if "unresolved." in rendered:
                    bad.append((module, name, rendered))
    assert not bad, bad


@pytest.mark.parametrize("module", WALKED)
def test_imports_are_exactly_the_allowlist(module):
    """Every import statement anywhere in the module (function-level ones
    included), one entry per imported name. A new module, a new name or a
    new alias of an already-imported name is red."""
    model = _Model(_trees())
    found = model.import_statements[module]
    want = sorted(IMPORTS[module])
    assert found == want, "%s imports changed: added %s, dropped %s" % (
        MODULES[module][0],
        sorted(set(found) - set(want)) or [s for s in found if found.count(s) > 1],
        sorted(set(want) - set(found)),
    )
    assert not model.import_conflicts[module], model.import_conflicts[module]


def test_the_allowlists_themselves_admit_no_remote_io():
    """Guards against rubber-stamping: the import allowlists of the lean
    modules never admit people_utils/decorators/vouch_utils, no import
    allowlist admits a remote-I/O module, and the only remote-I/O-labelled
    external allowlisted anywhere is enqueue_job, on the writes."""
    for module in LEAN:
        bad = [
            s
            for s in IMPORTS[module]
            if any(s.startswith("from %s " % m) for m in LEAN_FORBIDDEN_IMPORT_MODULES)
        ]
        assert not bad, (module, bad)
    for module in WALKED:
        for s in IMPORTS[module]:
            origin = _short(s.split()[1])
            assert not origin.startswith(REMOTE_IO_PREFIXES) or s == (
                "from swagger_server.database.job_queue_ops import enqueue_job"
            ), (module, s)
    for op_id, allowed in EXTERNALS.items():
        remote = sorted(e for e in allowed if _is_remote_io(e))
        want = [ENQUEUE_ORIGIN] if QUOTAS_SNAPSHOT[op_id]["write"] else []
        assert remote == want, (op_id, remote)


def test_module_level_calls_are_exactly_the_allowlist():
    """Import-time calls (outside functions, classes and lambdas): worker.py
    imports quotas_operations, so nothing remote may run at import."""
    model = _Model(_trees())
    for module in WALKED:
        found = []

        def visit(n, module=module, found=found):
            if isinstance(
                n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)
            ):
                return
            if isinstance(n, ast.Call):
                found.append(model.render(module, None, n.func))
            for child in ast.iter_child_nodes(n):
                visit(child)

        for stmt in model.trees[module].body:
            visit(stmt)
        assert sorted(found) == sorted(MODULE_LEVEL_CALLS[module]), (module, found)


def test_classes_call_only_super_init():
    """Class bodies are not in any closure, so they may not hide calls: the
    exception classes in the four modules call nothing but super().__init__."""
    model = _Model(_trees())
    for module in WALKED:
        for cname, cnode in model.classes[module].items():
            scope = model.scope(cnode)
            found = {model.render(module, scope, c.func) for c in _calls_in(cnode)}
            assert found <= CLASS_BODY_CALLS, (module, cname, found)


@pytest.mark.parametrize("op_id", QUOTAS_OPS)
def test_remote_io_reachable_is_only_the_async_enqueue(op_id):
    """The labelled remote-I/O sites (readable companion to the allowlist).
    The reads reach none; the writes exactly one enqueue_job call, in
    run_quota_operation."""
    found = _cached_signals(op_id)["remote_io"]
    assert found == QUOTAS_SNAPSHOT[op_id]["remote_io"], (
        "%s: remote-I/O-class calls in the closure are %r; 17f-0 pins %r. "
        "A domain event, COmanage call or SMTP send here takes quotas outside "
        "A3 AND A4 (docs/step15-gate-decision.md)"
        % (op_id, found, QUOTAS_SNAPSHOT[op_id]["remote_io"])
    )


def test_enqueue_is_only_on_the_async_branch():
    """Every reference to enqueue_job, however aliased, in the four modules:
    exactly one, inside run_quota_operation's ``if respond_async:``.
    ``respond_async`` is bound only from ``read_operation_headers()`` (the
    ``Prefer: respond-async`` token) and the branch returns
    ``_accepted_response`` (the 202)."""
    model = _Model(_trees())
    problems = _enqueue_violations(model)
    assert not problems, problems
    fn = _fn(model, "operations", "run_quota_operation")
    branch = [
        n
        for n in fn.body
        if isinstance(n, ast.If)
        and isinstance(n.test, ast.Name)
        and n.test.id == "respond_async"
    ][0]
    assert not branch.orelse, "the async branch has no else"
    last = branch.body[-1]
    assert (
        isinstance(last, ast.Return)
        and isinstance(last.value, ast.Call)
        and model.resolve_internal(
            model.render("operations", model.scope(fn), last.value.func)
        )
        == ("operations", "_accepted_response")
    ), "the async branch must end in `return _accepted_response(operation)`"
    # respond_async comes from the Prefer header and from nowhere else
    binds = [
        n
        for n in ast.walk(fn)
        if isinstance(n, ast.Assign)
        and any(
            isinstance(t, ast.Tuple)
            and any(isinstance(e, ast.Name) and e.id == "respond_async" for e in t.elts)
            or (isinstance(t, ast.Name) and t.id == "respond_async")
            for t in n.targets
        )
    ]
    assert len(binds) == 1 and isinstance(binds[0].value, ast.Call)
    assert model.resolve_internal(
        model.render("operations", model.scope(fn), binds[0].value.func)
    ) == ("operations", "read_operation_headers")
    headers = _fn(model, "operations", "read_operation_headers")
    assert "'respond-async'" in ast.unparse(headers)


def test_async_operation_row_and_job_share_one_commit():
    """Async admits with ``commit=not respond_async``: the operation row is
    flushed, not committed, and ``enqueue_job`` (default ``commit=True``)
    commits it together with the job. Sync admits with commit=True and so
    releases the admission lock before execution starts. The job's singleton
    key is the operation uuid, and its payload is that uuid alone."""
    model = _Model(_trees())
    fn = _fn(model, "operations", "run_quota_operation")
    begins = _calls_to(model, "operations", fn, ("ops_utils", "begin_operation"))
    assert len(begins) == 1
    kw = {k.arg: ast.unparse(k.value) for k in begins[0].keywords}
    assert kw.get("commit") == "not respond_async", kw
    enqueues = _calls_to(model, "operations", fn, ENQUEUE_ORIGIN)
    assert len(enqueues) == 1
    ekw = {k.arg: ast.unparse(k.value) for k in enqueues[0].keywords}
    assert "commit" not in ekw and "session" not in ekw, (
        "enqueue_job must keep its default commit=True on the request session: %r" % ekw
    )
    assert [ast.unparse(a) for a in enqueues[0].args] == ["QUOTAS_JOB_TYPE"]
    assert ekw == {
        "payload_json": "{'operation_uuid': operation.uuid}",
        "resource_key": "operation.uuid",
    }, ekw
    # enqueue_job's default really is commit=True
    jq = ast.parse(_read_source(_JOB_QUEUE_OPS))
    enq = _module_functions(jq)["enqueue_job"]
    defaults = dict(
        zip(
            [a.arg for a in enq.args.args][-len(enq.args.defaults) :],
            [ast.unparse(d) for d in enq.args.defaults],
        )
    )
    assert defaults.get("commit") == "True" and defaults.get("session") == "None"


@pytest.mark.parametrize("op_id", QUOTAS_OPS)
def test_commit_sites_match_snapshot(op_id):
    """Every call resolving to ``<...>.commit`` reachable from the handler,
    by function (an alias such as ``c = db.session.commit; c()`` counts). A
    read has none. A write has the same set, because all three share
    run_quota_operation, and the enqueue's commit is enqueue_job's own (pinned
    above). quotas_core commits nowhere: it stages and flushes only."""
    found = _cached_signals(op_id)["commits"]
    assert found == QUOTAS_SNAPSHOT[op_id]["commits"], (
        "%s: commit sites %r, 17f-0 pins %r"
        % (op_id, found, QUOTAS_SNAPSHOT[op_id]["commits"])
    )


def test_quotas_core_never_commits():
    """The executors stage and flush. The producer commits the mutation with
    the operation's terminal transition (the step-10c rule). A commit added
    to quotas_core would land the mutation before its outcome is recorded."""
    model = _Model(_trees())
    commits = [
        (name, rendered)
        for name, node in model.functions["core"].items()
        for rendered, _c in model.calls("core", node)
        if rendered.endswith(".commit")
    ]
    assert not commits, commits


def test_sync_terminal_transition_rides_the_mutation_commit():
    """On the sync path complete_operation/fail_operation are called with
    commit=False and execute_quota_operation commits once after each, so the
    staged quota row and the outcome land together."""
    model = _Model(_trees())
    fn = _fn(model, "operations", "execute_quota_operation")
    for target in ("complete_operation", "fail_operation"):
        calls = _calls_to(model, "operations", fn, ("ops_utils", target))
        assert calls, target
        for c in calls:
            kw = {k.arg: ast.unparse(k.value) for k in c.keywords}
            assert kw.get("commit") == "False", (target, kw)


# ---------------------------------------------------------------------------
# Pins: advisory locks and the lease
# ---------------------------------------------------------------------------


def test_advisory_lock_sites():
    """The walked modules take exactly one advisory lock: begin_operation's
    blocking, transaction-scoped admission lock. enqueue_job takes its own
    singleton lock. Neither is a try-lock and neither is session-scoped."""
    model = _Model(_trees())
    sites = {}
    statements = []
    for module in WALKED:
        for name, node in model.functions[module].items():
            found = _advisory_lock_calls(node)
            if found:
                sites[(module, name)] = len(found)
                statements.extend(found)
    assert sites == ADVISORY_LOCK_SITES, sites
    jq = ast.parse(_read_source(_JOB_QUEUE_OPS))
    jq_sites = {
        name: len(_advisory_lock_calls(node))
        for name, node in _module_functions(jq).items()
        if _advisory_lock_calls(node)
    }
    assert jq_sites == ENQUEUE_LOCK_SITES, jq_sites
    statements.extend(_advisory_lock_calls(_module_functions(jq)["enqueue_job"]))
    for stmt in statements:
        assert stmt == "SELECT pg_advisory_xact_lock(:key)", (
            "advisory lock %r: both stacks must take the same blocking xact lock" % stmt
        )


def test_admission_lock_is_resource_keyed_only():
    """begin_operation locks only under ``if resource_uuid is not None:``,
    keyed by active_operation_advisory_key(resource_type, resource_uuid).
    quotas_post passes resource_uuid=None (no admission lock: the unique
    constraint arbitrates concurrent creates), PUT and DELETE pass the quota
    uuid. All three pass resource_type OPERATIONS_RESOURCE_TYPE ('quotas')."""
    model = _Model(_trees())
    begin = _fn(model, "ops_utils", "begin_operation")
    scope = model.scope(begin)
    guarded = [
        n
        for n in begin.body
        if isinstance(n, ast.If)
        and ast.unparse(n.test) == "resource_uuid is not None"
        and any(_advisory_lock_calls(s) for s in n.body)
    ]
    assert len(guarded) == 1, "the admission lock left its resource_uuid guard"
    key_calls = [
        c
        for s in guarded[0].body
        for c in _calls_in(s)
        if model.resolve_internal(model.render("ops_utils", scope, c.func))
        == ("ops_utils", "active_operation_advisory_key")
    ]
    assert len(key_calls) == 1
    lock_execs = [
        c
        for s in guarded[0].body
        for c in _calls_in(s)
        if model.render("ops_utils", scope, c.func) == "sqlalchemy.text"
        and _advisory_lock_calls(c)
    ]
    assert len(lock_execs) == 1, "the lock statement must go through sqlalchemy.text"
    run = _fn(model, "operations", "run_quota_operation")
    begin_call = _calls_to(model, "operations", run, ("ops_utils", "begin_operation"))[
        0
    ]
    kw = {k.arg: ast.unparse(k.value) for k in begin_call.keywords}
    assert kw["resource_type"] == "OPERATIONS_RESOURCE_TYPE"
    assert kw["resource_uuid"] == "resource_uuid"
    for op_id in QUOTAS_WRITE_OPS:
        handler = _fn(model, "controller", op_id)
        calls = _calls_to(
            model, "controller", handler, ("operations", "run_quota_operation")
        )
        assert len(calls) == 1, op_id
        hkw = {k.arg: ast.unparse(k.value) for k in calls[0].keywords}
        assert hkw["resource_uuid"] == QUOTAS_SNAPSHOT[op_id]["resource_uuid_arg"], (
            op_id,
            hkw,
        )
        assert hkw["operation_type"] == QUOTAS_SNAPSHOT[op_id]["operation_type"], (
            op_id,
            hkw,
        )


def test_sync_execution_is_covered_by_the_lease_not_a_lock():
    """Sync: start_operation(..., lease_seconds=DEFAULT_OPERATION_LEASE_SECONDS)
    takes the lease after the admission commit. No lock spans the mutation.
    The worker handler takes the same lease, so both executors are equal."""
    model = _Model(_trees())
    for fn_name in ("run_quota_operation", "quotas_job_handler"):
        fn = _fn(model, "operations", fn_name)
        starts = _calls_to(model, "operations", fn, ("ops_utils", "start_operation"))
        assert len(starts) == 1, fn_name
        kw = {k.arg: ast.unparse(k.value) for k in starts[0].keywords}
        assert kw == {"lease_seconds": "DEFAULT_OPERATION_LEASE_SECONDS"}, (fn_name, kw)
    # the lease constant comes from operations_utils, not a local copy
    assert model.imports["operations"].get("DEFAULT_OPERATION_LEASE_SECONDS") == (
        "response_code.operations_utils.DEFAULT_OPERATION_LEASE_SECONDS"
    )
    assert "DEFAULT_OPERATION_LEASE_SECONDS" not in model.tables["operations"]


# ---------------------------------------------------------------------------
# Pins: the worker half, the authz shape
# ---------------------------------------------------------------------------


def test_only_quotas_operations_imports_from_the_job_queue():
    """enqueue_job comes from the DB layer, unaliased, into quotas_operations
    only. (Also implied by the import allowlist; kept for the message.)"""
    model = _Model(_trees())
    for module in WALKED:
        jq = [
            s
            for s in model.import_statements[module]
            if "job_queue" in s or s.endswith(" enqueue_job")
        ]
        want = (
            ["from swagger_server.database.job_queue_ops import enqueue_job"]
            if module == "operations"
            else []
        )
        assert jq == want, (module, jq)


def test_worker_job_handler_is_outside_every_handler_closure():
    """quotas_job_handler is the worker half of the async branch. It is in no
    request closure, and worker.py registers it under QUOTAS_JOB_TYPE. A4(c)
    keeps it on legacy code."""
    for op_id in QUOTAS_OPS:
        assert "quotas_job_handler" not in _cached_signals(op_id)["closure"], op_id
    worker = _read_source(_WORKER)
    assert "register_job_handler(QUOTAS_JOB_TYPE, quotas_job_handler)" in worker


@pytest.mark.parametrize("op_id", QUOTAS_OPS)
def test_authz_shape_and_deny_status(op_id):
    """One authz shape: ``id_source is IdSourceEnum.SERVICES.value or
    api_user.is_facility_operator()`` (an identity test on a str, which a
    port must reproduce as equality on the same token class). The deny is
    401 on quotas_get and 403 on the other four, resolved to the
    cors_response helpers."""
    model = _Model(_trees())
    fn = _fn(model, "controller", op_id)
    scope = model.scope(fn)
    tests = [
        ast.unparse(n.test)
        for n in ast.walk(fn)
        if isinstance(n, ast.If) and "is_facility_operator" in ast.unparse(n.test)
    ]
    assert tests == [
        "id_source is IdSourceEnum.SERVICES.value or api_user.is_facility_operator()"
    ], (op_id, tests)
    deny_calls = [
        model.render("controller", scope, c.func)
        for n in ast.walk(fn)
        if isinstance(n, ast.If) and n.orelse
        for s in n.orelse
        for c in _calls_in(s)
        if model.render("controller", scope, c.func)
        in (CORS + "cors_401", CORS + "cors_403")
    ]
    assert deny_calls[-1:] == [
        CORS + "cors_%d" % QUOTAS_SNAPSHOT[op_id]["deny_status"]
    ], (op_id, deny_calls)


# ---------------------------------------------------------------------------
# Self-checks: the detector goes red on the regressions it exists for. These
# feed a MODIFIED source string through the same model the pins use. Each
# fixture is a list of (anchor, injected) edits: `injected` is inserted right
# after the first occurrence of `anchor`.
# ---------------------------------------------------------------------------


def _mutated_model(module, edits):
    trees = {}
    for key, (_d, path) in MODULES.items():
        src = _read_source(path)
        if key == module:
            for anchor, injected in edits:
                assert anchor in src, "mutation anchor %r missing from %s" % (
                    anchor,
                    path,
                )
                src = src.replace(anchor, anchor + injected, 1)
        trees[key] = ast.parse(src)
    return _Model(trees)


_OPS_IMPORT_ANCHOR = (
    "from swagger_server.response_code.quotas_core import QuotaOperationError, "
    "execute_quota_create, \\\n    execute_quota_delete, execute_quota_update\n"
)
_SYNC_SUCCESS_ANCHOR = (
    "        db.session.commit()\n        # metrics log - Quotas operation succeeded:\n"
)
_CTRL_PEOPLE_IMPORT = (
    "from swagger_server.response_code.people_utils import get_person_by_login_claims"
)
_PUT_ANCHOR = "            # get Announcement by uuid\n"

# (id, module, edits, ops expected red, external that must be named or None,
#  import change expected, enqueue violation expected)
_MUTATIONS = [
    # --- the three original fixtures (no import: an unresolved name) -------
    (
        "core-event-unimported",
        "core",
        [
            (
                "    if fab_quota_modified:\n",
                "        emit_domain_event('quota.updated', {})\n",
            )
        ],
        QUOTAS_WRITE_OPS,
        "unresolved.emit_domain_event",
        False,
        False,
    ),
    (
        "ops-event-attr-unimported",
        "operations",
        [
            (
                _SYNC_SUCCESS_ANCHOR,
                "        events_utils.emit_domain_event('quota.op', {})\n",
            )
        ],
        QUOTAS_WRITE_OPS,
        "unresolved.events_utils.emit_domain_event",
        False,
        False,
    ),
    (
        "ops-utils-smtp-unimported",
        "ops_utils",
        [
            (
                "    operation.status = EnumOperationStatus.succeeded\n",
                "    core_api_send_email(to='x', subject='y', body='z')\n",
            )
        ],
        QUOTAS_WRITE_OPS,
        "unresolved.core_api_send_email",
        False,
        False,
    ),
    # --- review mutation 1: an imported email event on the sync success path
    (
        "m1-emit-project-email-event",
        "operations",
        [
            (
                _OPS_IMPORT_ANCHOR,
                "from swagger_server.response_code.events_utils import "
                "emit_project_email_event\n",
            ),
            (
                _SYNC_SUCCESS_ANCHOR,
                "        emit_project_email_event(operation.uuid)\n",
            ),
        ],
        QUOTAS_WRITE_OPS,
        "response_code.events_utils.emit_project_email_event",
        True,
        False,
    ),
    (
        "m1b-emit-via-project-mutations",
        "operations",
        [
            (
                _OPS_IMPORT_ANCHOR,
                "from swagger_server.response_code.project_mutations import "
                "emit_project_email_event\n",
            ),
            (
                _SYNC_SUCCESS_ANCHOR,
                "        emit_project_email_event(operation.uuid)\n",
            ),
        ],
        QUOTAS_WRITE_OPS,
        "response_code.project_mutations.emit_project_email_event",
        True,
        False,
    ),
    # --- review mutation 2: COmanage bootstrap from the already-imported module
    (
        "m2-bootstrap-person",
        "controller",
        [
            (_CTRL_PEOPLE_IMPORT, ", bootstrap_person_from_login_claims"),
            (_PUT_ANCHOR, "            bootstrap_person_from_login_claims()\n"),
        ],
        ["quotas_uuid_put"],
        "response_code.people_utils.bootstrap_person_from_login_claims",
        True,
        False,
    ),
    # --- review mutation 3: the COmanage client object itself
    (
        "m3-comanage-api-object",
        "controller",
        [
            (_CTRL_PEOPLE_IMPORT, ", api"),
            (
                _PUT_ANCHOR,
                "            api.copeople_view_per_identifier(identifier=uuid)\n",
            ),
        ],
        ["quotas_uuid_put"],
        "response_code.people_utils.api.copeople_view_per_identifier",
        True,
        False,
    ),
    # --- review mutation 4: a function-level aliased import of an emitter
    (
        "m4-aliased-inline-import",
        "operations",
        [
            (
                _SYNC_SUCCESS_ANCHOR,
                "        from swagger_server.response_code.sshkeys_utils import "
                "emit_domain_event_idempotent as _note; _note('quota.op', {})\n",
            )
        ],
        QUOTAS_WRITE_OPS,
        "response_code.sshkeys_utils.emit_domain_event_idempotent",
        True,
        False,
    ),
    # --- review mutation 5: a second, aliased enqueue on the sync path. The
    # external SET is unchanged (same origin); imports and placement go red.
    (
        "m5-aliased-second-enqueue",
        "operations",
        [
            (
                "from swagger_server.database.job_queue_ops import enqueue_job",
                ", enqueue_job as _q",
            ),
            (
                "    lock_owner = _api_lock_owner()\n",
                "    _q(QUOTAS_JOB_TYPE, payload_json={}, resource_key=None)\n",
            ),
        ],
        [],
        None,
        True,
        True,
    ),
    # --- review mutation 6: a raw HTTP client in the core
    (
        "m6-urllib3-in-core",
        "core",
        [
            ("from uuid import uuid4\n", "import urllib3\n"),
            (
                "    db.session.delete(fab_quota)\n",
                "    urllib3.request('GET', 'http://x')\n",
            ),
        ],
        QUOTAS_WRITE_OPS,
        "urllib3.request",
        True,
        False,
    ),
    # --- the original second-enqueue fixture (unaliased)
    (
        "second-enqueue-sync-path",
        "operations",
        [
            (
                "    lock_owner = _api_lock_owner()\n",
                "    enqueue_job(QUOTAS_JOB_TYPE, payload_json={}, resource_key=None)\n",
            )
        ],
        [],
        None,
        False,
        True,
    ),
]


@pytest.mark.parametrize(
    "mid,module,edits,red_ops,named,import_change,enqueue_bad",
    _MUTATIONS,
    ids=[m[0] for m in _MUTATIONS],
)
def test_self_check_mutation_is_detected(
    mid, module, edits, red_ops, named, import_change, enqueue_bad
):
    model = _mutated_model(module, edits)
    # externals: red on the expected ops, naming the new callee
    for op_id in QUOTAS_OPS:
        added, dropped = _external_diff(model, op_id)
        if op_id in red_ops:
            assert named in added, (mid, op_id, added, dropped)
        else:
            assert not added, (mid, op_id, added)
    # imports
    changed = model.import_statements[module] != sorted(IMPORTS[module])
    assert changed is import_change, (mid, model.import_statements[module])
    # enqueue placement
    problems = _enqueue_violations(model)
    assert bool(problems) is enqueue_bad, (mid, problems)
    # at least one pin is red for every fixture
    assert red_ops or import_change or enqueue_bad, mid


def test_self_check_second_enqueue_shows_twice_in_remote_io():
    model = _mutated_model(
        "operations",
        [
            (
                "    lock_owner = _api_lock_owner()\n",
                "    enqueue_job(QUOTAS_JOB_TYPE, payload_json={}, resource_key=None)\n",
            )
        ],
    )
    sites = _signals("quotas_uuid_put", model)["remote_io"]
    assert sites.count("run_quota_operation:" + ENQUEUE_ORIGIN) == 2, sites


def test_self_check_aliased_commit_is_counted():
    """``c = db.session.commit; c()`` in quotas_core resolves to a commit."""
    model = _mutated_model(
        "core",
        [
            (
                "    db.session.delete(fab_quota)\n",
                "    c = db.session.commit\n    c()\n",
            )
        ],
    )
    commits = [
        r
        for r, _c in model.calls(
            "core", model.functions["core"]["execute_quota_delete"]
        )
        if r.endswith(".commit")
    ]
    assert commits == ["database.db.db.session.commit"], commits


def test_self_check_the_unmodified_model_is_clean():
    """The same checks on unmodified source: nothing red (the fixtures above
    are red because of their edit, not because the checks always fire)."""
    model = _Model(_trees())
    for op_id in QUOTAS_OPS:
        assert _external_diff(model, op_id) == ([], []), op_id
    assert not _enqueue_violations(model)


# ---------------------------------------------------------------------------
# A4(f) (17f-3): the site the pilot's exemption depends on, and the port
# ---------------------------------------------------------------------------


def enqueue_site_problems():
    """Public for test_fastapi_pilot: the single-site check on today's
    legacy source. Empty = ENQUEUE_SITE is the one enqueue_job reference."""
    return _enqueue_violations(_Model(_trees()))


def test_enqueue_site_names_a_walked_function_and_is_clean():
    """ENQUEUE_SITE names a walked module's function that really has the
    branch, and the checker is clean on it -- so the pilot's A4(f)
    condition reads a live pin, not a stale tuple."""
    keys = {_short(d): k for k, (d, _p) in MODULES.items()}
    assert ENQUEUE_SITE[0] in keys, ENQUEUE_SITE
    model = _Model(_trees())
    assert ENQUEUE_SITE[1] in model.functions[keys[ENQUEUE_SITE[0]]]
    assert enqueue_site_problems() == []


_FABRIC_API_DIR = os.path.join(os.path.dirname(_SWAGGER_SERVER_DIR), "fabric_api")
# remote-I/O client modules a fabric_api file may import, by file: the CM
# key/TRL fetch every cookie-or-bearer op shares (16a); nothing quotas-side
_PORT_REMOTE_IMPORT_ALLOW = {os.path.join("security", "auth_cache.py"): {"requests"}}
_PORT_REMOTE_MODULES = ("requests", "httpx", "aiohttp", "urllib", "smtplib", "comanage_api")


def _fabric_api_sources():
    out = {}
    for dirpath, _dirs, files in os.walk(_FABRIC_API_DIR):
        for name in files:
            if name.endswith(".py"):
                path = os.path.join(dirpath, name)
                out[os.path.relpath(path, _FABRIC_API_DIR)] = _read_source(path)
    return out


def _port_remote_io(sources):
    """(problems, enqueue refs) over the FastAPI side. A cheap name-level
    companion to the legacy closure walk above, not a closure walk: every
    Name/Attribute load or import alias in ``REMOTE_IO_NAMES``, and every
    import of a remote-I/O client module outside its allowlisted file."""
    problems, enqueue_refs = [], []
    for rel, src in sorted(sources.items()):
        tree = ast.parse(src)
        parents = {}
        for node in ast.walk(tree):
            for child in ast.iter_child_nodes(node):
                parents[child] = node
        for node in ast.walk(tree):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                mods = [a.name for a in node.names] if isinstance(node, ast.Import) else [node.module or ""]
                for mod in mods:
                    root = mod.split(".")[0]
                    if root in _PORT_REMOTE_IMPORT_ALLOW.get(rel, set()):
                        continue
                    if root in _PORT_REMOTE_MODULES:
                        problems.append("%s imports %s" % (rel, mod))
                        continue
                    for prefix in REMOTE_IO_PREFIXES:
                        dotted = _short(mod) + "."
                        if dotted.startswith(prefix) and prefix != "database.job_queue_ops.":
                            problems.append("%s imports %s" % (rel, mod))
                if isinstance(node, ast.ImportFrom):
                    for a in node.names:
                        if a.name in REMOTE_IO_NAMES and a.name != "enqueue_job":
                            problems.append("%s imports %s" % (rel, a.name))
                continue
            name = None
            if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
                name = node.id
            elif isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Load):
                name = node.attr
            if name is None or name not in REMOTE_IO_NAMES:
                continue
            if name != "enqueue_job":
                problems.append("%s:%s names %s" % (rel, node.lineno, name))
                continue
            # the enclosing top-level statement of the enclosing function
            chain, cur = [], node
            while cur in parents:
                cur = parents[cur]
                chain.append(cur)
            fn = next((c for c in chain if isinstance(c, (ast.FunctionDef, ast.AsyncFunctionDef))), None)
            enqueue_refs.append((rel, node.lineno, fn, chain))
    return problems, enqueue_refs


def _ported_enqueue_set():
    tree = ast.parse(_read_source(os.path.join(_FABRIC_API_DIR, "main.py")))
    for node in tree.body:
        if (
            isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
            and node.targets[0].id == "PORTED_ENQUEUE_OPERATION_IDS"
        ):
            return set(ast.literal_eval(node.value))
    return set()


def test_the_port_names_no_remote_io_but_one_async_enqueue():
    """17f-3: the FastAPI side carries no remote-I/O name (an event emit, a
    mail send, a COmanage call, an HTTP client outside the shared CM fetch)
    and, once PORTED_ENQUEUE_OPERATION_IDS is non-empty, exactly ONE
    ``enqueue_job`` reference: inside a top-level ``if respond_async:`` of a
    function named like the legacy site (A4(f)); zero while the set is
    empty. Name-level, so weaker than the legacy closure walk: an aliased
    remote callee escapes it, which the import half narrows."""
    problems, refs = _port_remote_io(_fabric_api_sources())
    assert not problems, problems
    if not _ported_enqueue_set():
        assert refs == [], [(r, ln) for r, ln, _f, _c in refs]
        return
    assert len(refs) == 1, [(r, ln) for r, ln, _f, _c in refs]
    rel, lineno, fn, chain = refs[0]
    assert fn is not None and fn.name == ENQUEUE_SITE[1], (rel, lineno, fn and fn.name)
    top = [
        n for n in fn.body
        if isinstance(n, ast.If) and isinstance(n.test, ast.Name) and n.test.id == ENQUEUE_SITE[2]
    ]
    assert len(top) == 1 and top[0] in chain, (
        "%s:%s enqueue_job is not inside the top-level `if %s:` of %s"
        % (rel, lineno, ENQUEUE_SITE[2], fn.name)
    )


def test_self_check_the_port_scan_reds_on_a_second_remote_name():
    """The scan is not vacuous: an injected emit, a second enqueue outside
    the branch and an httpx import are each named."""
    base = {
        "services/q.py": (
            "from swagger_server.database.job_queue_ops import enqueue_job\n"
            "def run_quota_operation(respond_async):\n"
            "    if respond_async:\n"
            "        enqueue_job(1)\n"
            "        return 202\n"
            "    return 200\n"
        )
    }
    problems, refs = _port_remote_io(base)
    assert problems == [] and len(refs) == 1
    bad = dict(base)
    bad["services/q.py"] += "def other():\n    emit_domain_event(1)\n    enqueue_job(2)\n"
    bad["routers/x.py"] = "import httpx\n"
    problems, refs = _port_remote_io(bad)
    assert any("emit_domain_event" in p for p in problems), problems
    assert any("httpx" in p for p in problems), problems
    assert len(refs) == 2


# --- 17f-4 review: the PORT's advisory locks, pinned like legacy's ----------

_PORT_OPERATIONS = os.path.join(_FABRIC_API_DIR, "services", "operations.py")
# function -> the key derivation its one lock must be called with
PORT_LOCK_SITES = {
    "lock_admission": "active_operation_advisory_key",
    "enqueue_job": "singleton_advisory_key",
}


def _port_lock_problems(source):
    """Every advisory lock in the port's operations module: exactly the two
    sites, each ONE blocking transaction-scoped ``pg_advisory_xact_lock``
    whose bound ``key`` is a direct call of the site's key derivation."""
    functions = _module_functions(ast.parse(source))
    problems = []
    sites = {n: f for n, f in functions.items() if _advisory_lock_calls(f)}
    if set(sites) != set(PORT_LOCK_SITES):
        problems.append("lock sites %r != %r" % (sorted(sites), sorted(PORT_LOCK_SITES)))
    for name, derivation in PORT_LOCK_SITES.items():
        fn = functions.get(name)
        if fn is None:
            problems.append("%s missing" % name)
            continue
        statements = _advisory_lock_calls(fn)
        if statements != ["SELECT pg_advisory_xact_lock(:key)"]:
            problems.append("%s takes %r, not one blocking xact lock" % (name, statements))
        keys = [
            v
            for n in ast.walk(fn)
            if isinstance(n, ast.Dict)
            for k, v in zip(n.keys, n.values)
            if isinstance(k, ast.Constant) and k.value == "key"
        ]
        if not (
            len(keys) == 1
            and isinstance(keys[0], ast.Call)
            and isinstance(keys[0].func, ast.Name)
            and keys[0].func.id == derivation
        ):
            problems.append("%s: key is not %s(...)" % (name, derivation))
    return problems


def test_port_advisory_lock_sites():
    """The port's admission lock AND its enqueue singleton lock are each one
    blocking xact lock on the legacy key derivation (A4(d)); the legacy walk
    above does not read fabric_api."""
    assert _port_lock_problems(_read_source(_PORT_OPERATIONS)) == []


def test_self_check_the_port_lock_pin_reds():
    """A try-lock or a session lock at either site, or a different key, is named."""
    source = _read_source(_PORT_OPERATIONS)
    blocking = "SELECT pg_advisory_xact_lock(:key)"
    assert source.count(blocking) == 2
    first, second = source.index(blocking), source.rindex(blocking)
    for at in (first, second):
        for replacement in ("SELECT pg_try_advisory_xact_lock(:key)", "SELECT pg_advisory_lock(:key)"):
            mutated = source[:at] + replacement + source[at + len(blocking):]
            assert _port_lock_problems(mutated), (at, replacement)
    other_key = source.replace(
        '{"key": singleton_advisory_key(job_type, resource_key)}',
        '{"key": active_operation_advisory_key(job_type, resource_key)}',
    )
    assert other_key != source and _port_lock_problems(other_key)
