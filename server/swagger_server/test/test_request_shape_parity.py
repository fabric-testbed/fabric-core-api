"""Request-shape parity checks for the Connexion contract.

Golden-response tests prove response bodies, but they do not catch accidental
query/path parameter renames. These file-only checks pin the current wire
parameter vocabulary and verify the generated Connexion controller signatures
can receive the same names.
"""

from __future__ import absolute_import

import ast
import os


def _load_harness():
    try:
        from swagger_server.test import _harness_util as h  # noqa: WPS433

        return h
    except Exception:  # pragma: no cover - env-dependent fallback
        import importlib.util

        path = os.path.join(
            os.path.dirname(os.path.abspath(__file__)), "_harness_util.py"
        )
        spec = importlib.util.spec_from_file_location("_request_shape_harness", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module


_h = _load_harness()
_SPEC = _h.load_swagger()

EXPECTED_QUERY_PARAMETER_NAMES = {
    "announcement_type",
    "as_self",
    "end_date",
    "event_type",
    "exact_match",
    "is_active",
    "job_type",
    "limit",
    "offset",
    "operation",
    "operation_type",
    "order_by",
    "person_uuid",
    "project_uuid",
    "recipient_email",
    "resource_uuid",
    "search",
    "search_set",
    "secret",
    "since_date",
    "sort_by",
    "start_date",
    "status",
    "sub",
    "task",
}

EXPECTED_PATH_PARAMETER_NAMES = {"key", "name", "uuid"}


def _resolve_ref(ref):
    assert ref.startswith("#/"), "only local OpenAPI refs are supported: %r" % ref
    node = _SPEC
    for part in ref[2:].split("/"):
        node = node[part]
    return node


def _operation_parameters(op):
    params = []
    for param in op.get("parameters") or []:
        if "$ref" in param:
            param = _resolve_ref(param["$ref"])
        params.append(param)
    return params


def _controller_signature_args(op_id):
    controllers_dir = os.path.join(_h._SWAGGER_SERVER_DIR, "controllers")
    for filename in sorted(os.listdir(controllers_dir)):
        if not filename.endswith("_controller.py"):
            continue
        path = os.path.join(controllers_dir, filename)
        with open(path) as fh:
            tree = ast.parse(fh.read(), filename=path)
        for node in tree.body:
            if isinstance(node, ast.FunctionDef) and node.name == op_id:
                return [arg.arg for arg in node.args.args]
    raise AssertionError("controller function not found for %s" % op_id)


def test_wire_query_parameter_names_are_pinned():
    actual = {
        param["name"]
        for _op_id, _path, _method, op in _h.iter_swagger_operations(_SPEC)
        for param in _operation_parameters(op)
        if param.get("in") == "query"
    }
    assert actual == EXPECTED_QUERY_PARAMETER_NAMES


def test_wire_path_parameter_names_are_pinned():
    actual = {
        param["name"]
        for _op_id, _path, _method, op in _h.iter_swagger_operations(_SPEC)
        for param in _operation_parameters(op)
        if param.get("in") == "path"
    }
    assert actual == EXPECTED_PATH_PARAMETER_NAMES


def test_controller_signatures_accept_documented_request_names():
    for op_id, _path, _method, op in _h.iter_swagger_operations(_SPEC):
        documented = {
            param["name"]
            for param in _operation_parameters(op)
            if param.get("in") in {"query", "path"}
        }
        if "requestBody" in op:
            documented.add("body")
        signature_args = set(_controller_signature_args(op_id))
        missing = documented - signature_args
        assert not missing, (
            "%s controller signature is missing documented request args: %s"
            % (op_id, sorted(missing))
        )
