"""DB-free tests for the step 12a saga engine: the lean registry_client
(lazy COmanage client + idempotent step primitives) and the guarded
current_step CAS in operations_utils.

Primitives take an explicit session, so fakes stand in for both the client
(the _client seam) and the session; real mapped models are never
instantiated (step-9c rule) - model classes are monkeypatched with fakes.
Real-DB behavior lives in test_saga_engine_live.py.
"""

import ast
import os
import subprocess
import sys

from types import SimpleNamespace

import pytest
from requests.exceptions import HTTPError

from swagger_server.response_code import registry_client

_THIS_DIR = os.path.dirname(os.path.abspath(__file__))
_RESPONSE_CODE_DIR = os.path.join(os.path.dirname(_THIS_DIR), "response_code")
_REGISTRY_CLIENT_PATH = os.path.join(_RESPONSE_CODE_DIR, "registry_client.py")
_OPERATIONS_UTILS_PATH = os.path.join(_RESPONSE_CODE_DIR, "operations_utils.py")
_SERVER_DIR = os.path.dirname(os.path.dirname(_THIS_DIR))


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------


class _FakeQuery:
    def __init__(self, result=None):
        self.result = result

    def filter_by(self, **_kwargs):
        return self

    def one_or_none(self):
        return self.result


def _fake_model_class(existing=None):
    """A stand-in for a mapped model class: instantiable, class-level query."""

    class _Fake:
        query = _FakeQuery(existing)

        def __init__(self):
            pass

    return _Fake


class _FakeSession:
    def __init__(self):
        self.added = []
        self.deleted = []
        self.flushes = 0
        self.queries = []

    def query(self, model):
        self.queries.append(model)
        return getattr(model, "query", _FakeQuery())

    def add(self, obj):
        self.added.append(obj)

    def delete(self, obj):
        self.deleted.append(obj)

    def flush(self):
        self.flushes += 1


def _fake_client(
    cous=None, roles=None, add_cou_id=111, add_role_id=222, delete_raises=None
):
    calls = SimpleNamespace(cous_add=0, roles_add=0, roles_delete=0)

    def cous_view_per_co():
        return {"Cous": cous or []}

    def cous_add(name, description=None, parent_id=None):
        calls.cous_add += 1
        return {"Id": add_cou_id}

    def coperson_roles_view_per_coperson(coperson_id):
        return {"CoPersonRoles": roles or []}

    def coperson_roles_add(coperson_id, cou_id, status, affiliation):
        calls.roles_add += 1
        return {"Id": add_role_id}

    def coperson_roles_delete(coperson_role_id):
        calls.roles_delete += 1
        if delete_raises is not None:
            raise delete_raises
        return True

    client = SimpleNamespace(
        cous_view_per_co=cous_view_per_co,
        cous_add=cous_add,
        coperson_roles_view_per_coperson=coperson_roles_view_per_coperson,
        coperson_roles_add=coperson_roles_add,
        coperson_roles_delete=coperson_roles_delete,
    )
    return client, calls


def _http_404():
    return HTTPError(response=SimpleNamespace(status_code=404))


# ---------------------------------------------------------------------------
# Lazy construction (the whole point of the lean module)
# ---------------------------------------------------------------------------


def test_registry_client_imports_without_comanage_environment():
    """Importing the module must not construct a client (the legacy modules
    explode on int(COMANAGE_API_CO_ID) at import when env is absent)."""
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("COMANAGE_")
    }
    env["PYTHONPATH"] = _SERVER_DIR
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import swagger_server.response_code.registry_client as rc; "
            "assert rc._api is None; print('lazy-ok')",
        ],
        env=env,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    assert "lazy-ok" in result.stdout


def test_reset_client_drops_the_memo(monkeypatch):
    monkeypatch.setattr(registry_client, "_api", "sentinel")
    registry_client._reset_client()
    assert registry_client._api is None


# ---------------------------------------------------------------------------
# Idempotent step primitives (fake client + fake session)
# ---------------------------------------------------------------------------


def test_ensure_cou_returns_existing_without_creating(monkeypatch):
    client, calls = _fake_client(cous=[{"Id": "42", "Name": "abc-pm", "Deleted": "false"}])
    monkeypatch.setattr(registry_client, "_client", lambda: client)
    monkeypatch.setattr(
        registry_client, "FabricGroups", _fake_model_class(existing=object())
    )
    session = _FakeSession()

    assert registry_client.ensure_cou("abc-pm", session=session) == 42
    assert calls.cous_add == 0
    assert session.added == []  # mirror row already present


def test_ensure_cou_ignores_deleted_registry_cous(monkeypatch):
    client, calls = _fake_client(cous=[{"Id": "42", "Name": "abc-pm", "Deleted": "true"}])
    monkeypatch.setattr(registry_client, "_client", lambda: client)
    monkeypatch.setattr(registry_client, "FabricGroups", _fake_model_class())
    session = _FakeSession()

    assert registry_client.ensure_cou("abc-pm", session=session) == 111
    assert calls.cous_add == 1


def test_ensure_cou_creates_and_stages_when_missing(monkeypatch):
    client, calls = _fake_client()
    monkeypatch.setattr(registry_client, "_client", lambda: client)
    monkeypatch.setattr(registry_client, "FabricGroups", _fake_model_class())
    session = _FakeSession()

    assert registry_client.ensure_cou("abc-po", description="d", session=session) == 111
    assert calls.cous_add == 1
    assert len(session.added) == 1
    staged = session.added[0]
    assert staged.co_cou_id == 111
    assert staged.name == "abc-po"
    assert session.flushes == 1


def test_ensure_cou_raises_on_missing_id(monkeypatch):
    client, _calls = _fake_client(add_cou_id=None)
    monkeypatch.setattr(registry_client, "_client", lambda: client)
    monkeypatch.setattr(registry_client, "FabricGroups", _fake_model_class())

    with pytest.raises(registry_client.RegistryStepError):
        registry_client.ensure_cou("abc-tk", session=_FakeSession())


def test_ensure_person_role_returns_existing_without_creating(monkeypatch):
    client, calls = _fake_client(roles=[{"Id": "7", "CouId": "42", "Status": "Active"}])
    monkeypatch.setattr(registry_client, "_client", lambda: client)
    monkeypatch.setattr(
        registry_client, "FabricRoles", _fake_model_class(existing=object())
    )
    person = SimpleNamespace(co_person_id=5, id=50)
    group = SimpleNamespace(co_cou_id=42, name="abc-pm", description="d")

    assert (
        registry_client.ensure_person_role(person, group, session=_FakeSession()) == 7
    )
    assert calls.roles_add == 0


def test_ensure_person_role_ignores_deleted_registry_roles(monkeypatch):
    client, calls = _fake_client(roles=[{"Id": "7", "CouId": "42", "Deleted": "true"}])
    monkeypatch.setattr(registry_client, "_client", lambda: client)
    monkeypatch.setattr(registry_client, "FabricRoles", _fake_model_class())
    person = SimpleNamespace(co_person_id=5, id=50)
    group = SimpleNamespace(co_cou_id=42, name="abc-pm", description="d")

    assert registry_client.ensure_person_role(person, group, session=_FakeSession()) == 222
    assert calls.roles_add == 1


def test_ensure_person_role_creates_and_stages_when_missing(monkeypatch):
    client, calls = _fake_client()
    monkeypatch.setattr(registry_client, "_client", lambda: client)
    monkeypatch.setattr(registry_client, "FabricRoles", _fake_model_class())
    person = SimpleNamespace(co_person_id=5, id=50)
    group = SimpleNamespace(co_cou_id=42, name="abc-pm", description="d")
    session = _FakeSession()

    assert registry_client.ensure_person_role(person, group, session=session) == 222
    assert calls.roles_add == 1
    (staged,) = session.added
    assert staged.co_cou_id == 42
    assert staged.co_person_role_id == 222
    assert staged.people_id == 50


def test_remove_person_role_treats_404_as_removed(monkeypatch):
    client, calls = _fake_client(delete_raises=_http_404())
    monkeypatch.setattr(registry_client, "_client", lambda: client)
    monkeypatch.setattr(registry_client, "FabricRoles", _fake_model_class())

    assert registry_client.remove_person_role(999, session=_FakeSession()) is True
    assert calls.roles_delete == 1


def test_remove_person_role_reraises_non_404(monkeypatch):
    client, _calls = _fake_client(
        delete_raises=HTTPError(response=SimpleNamespace(status_code=500))
    )
    monkeypatch.setattr(registry_client, "_client", lambda: client)
    monkeypatch.setattr(registry_client, "FabricRoles", _fake_model_class())

    with pytest.raises(HTTPError):
        registry_client.remove_person_role(999, session=_FakeSession())


def test_remove_person_role_stages_local_delete(monkeypatch):
    client, _calls = _fake_client()
    existing_row = object()
    monkeypatch.setattr(registry_client, "_client", lambda: client)
    monkeypatch.setattr(
        registry_client, "FabricRoles", _fake_model_class(existing=existing_row)
    )
    session = _FakeSession()

    assert registry_client.remove_person_role(999, session=session) is True
    assert session.deleted == [existing_row]


# ---------------------------------------------------------------------------
# AST pins
# ---------------------------------------------------------------------------


def _file_ast(path):
    with open(path) as fh:
        return ast.parse(fh.read())


def _function(tree, name):
    for node in ast.walk(tree):
        if (
            isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name == name
        ):
            return node
    raise AssertionError("function {0} not found".format(name))


def test_registry_client_never_constructs_at_module_level():
    """The client may only be built inside _client() - never at import."""
    tree = _file_ast(_REGISTRY_CLIENT_PATH)
    for node in tree.body:  # module top level only
        for inner in ast.walk(node):
            if (
                isinstance(inner, ast.Call)
                and isinstance(inner.func, ast.Name)
                and inner.func.id == "ComanageApi"
            ):
                enclosing = [
                    fn
                    for fn in ast.walk(tree)
                    if isinstance(fn, ast.FunctionDef)
                    and fn.lineno <= inner.lineno
                    and inner.lineno
                    <= max(getattr(fn, "end_lineno", fn.lineno), fn.lineno)
                ]
                assert any(fn.name == "_client" for fn in enclosing), (
                    "ComanageApi constructed outside _client() at line {0}".format(
                        inner.lineno
                    )
                )


def test_registry_client_stays_lean():
    """No people_utils/decorators/vouch_utils/comanage_utils imports - the
    library import (comanage_api) is the ONLY allowed comanage-ish name."""
    forbidden = ("people_utils", "decorators", "vouch_utils", "comanage_utils")
    for node in ast.walk(_file_ast(_REGISTRY_CLIENT_PATH)):
        if isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            names = [node.module or ""]
        else:
            continue
        for name in names:
            assert not any(marker in name for marker in forbidden), name


def test_registry_client_primitives_never_commit():
    """Stage + flush only; the saga orchestration owns every commit."""
    tree = _file_ast(_REGISTRY_CLIENT_PATH)
    commits = [
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "commit"
    ]
    assert commits == []


def test_registry_client_mirror_reads_use_the_caller_session():
    """Mirror lookups must share the caller's transaction with staged writes."""
    tree = _file_ast(_REGISTRY_CLIENT_PATH)
    class_query_lines = [
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, ast.Attribute)
        and node.attr == "query"
        and isinstance(node.value, ast.Name)
        and node.value.id in {"FabricGroups", "FabricRoles"}
    ]
    assert class_query_lines == []


def test_advance_operation_step_is_guarded_by_running_and_owner():
    """The cursor advance must be the same guarded CAS as the terminal
    transitions: running status + lock_owner."""
    advance = _function(_file_ast(_OPERATIONS_UTILS_PATH), "advance_operation_step")
    guarded_calls = [
        node
        for node in ast.walk(advance)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "_guarded_select"
    ]
    assert len(guarded_calls) == 1
    (call,) = guarded_calls
    assert isinstance(call.args[1], ast.Attribute) and call.args[1].attr == "running"
    assert isinstance(call.args[2], ast.Name) and call.args[2].id == "lock_owner"
