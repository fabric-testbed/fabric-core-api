"""Two defects found walking production's Swagger UI on 2.0.0-beta.2.

1. ``GET /admin/jobs`` answered ``"status": null``. The schema inherits
   ``default: 200`` from ``status_200_ok_paginated``, but the checked-in
   ``AdminJobs`` model had lost the default and the list handler never set the
   field. Every success envelope must default to 200, so a handler that
   forgets the assignment still serves a truthful body.
2. The served ``/openapi.json`` carried ``servers: [{"url": ""}]``, which
   Swagger UI renders as an empty "Servers" dropdown.
"""

import ast
import copy
import importlib
import inspect
import os
import pkgutil

import pytest
import yaml

import swagger_server.models as models_pkg
from swagger_server.openapi_servers import (
    root_relative_servers,
    serve_root_relative_servers,
)

_HERE = os.path.dirname(os.path.abspath(__file__))
_SERVER = os.path.dirname(_HERE)
_SWAGGER = os.path.join(_SERVER, "swagger", "swagger.yaml")
_MAIN = os.path.join(_SERVER, "__main__.py")

_ERROR_STATUS = {
    "Status400BadRequest": 400,
    "Status401Unauthorized": 401,
    "Status403Forbidden": 403,
    "Status404NotFound": 404,
    "Status409Conflict": 409,
    "Status423Locked": 423,
    "Status500InternalServerError": 500,
}


def _envelope_models():
    found = []
    for info in pkgutil.iter_modules(models_pkg.__path__):
        module = importlib.import_module("swagger_server.models." + info.name)
        for name, cls in inspect.getmembers(module, inspect.isclass):
            if cls.__module__ != module.__name__:
                continue
            instance = cls()
            if getattr(instance, "swagger_types", {}).get("status") is int:
                found.append((name, instance))
    return found


def test_the_scan_sees_the_envelope_models():
    """A scan that finds nothing would pass the default check vacuously."""
    names = {name for name, _ in _envelope_models()}
    assert {"AdminJobs", "AdminJobsDetails", "AdminWorkerHealth"} <= names
    assert set(_ERROR_STATUS) <= names
    assert len(names) >= 50


@pytest.mark.parametrize("name,instance", _envelope_models())
def test_every_envelope_defaults_its_status(name, instance):
    assert instance.status == _ERROR_STATUS.get(name, 200), name


def _schema_defaults():
    """``{normalised schema name: {property: default}}`` from ``swagger.yaml``,
    with ``allOf`` references resolved, so an inherited default counts."""
    with open(_SWAGGER) as fh:
        schemas = yaml.safe_load(fh)["components"]["schemas"]

    def properties(schema):
        merged = {}
        if "$ref" in schema:
            merged.update(properties(schemas[schema["$ref"].rsplit("/", 1)[1]]))
        for part in schema.get("allOf", []):
            merged.update(properties(part))
        merged.update(schema.get("properties", {}))
        return merged

    return {
        key.replace("_", "").lower(): {
            name: prop["default"]
            for name, prop in properties(schema).items()
            if isinstance(prop, dict) and "default" in prop
        }
        for key, schema in schemas.items()
    }


def _sized_models():
    defaults = _schema_defaults()
    found = []
    for name, instance in _envelope_models():
        if instance.swagger_types.get("size") is int:
            found.append((name, instance, defaults[name.lower()].get("size")))
    return found


def test_the_size_scan_sees_the_single_envelopes():
    expected = {name: size for name, _instance, size in _sized_models()}
    assert expected["AdminJobsDetails"] == 1
    assert expected["AdminWorkerHealth"] == 1
    assert sum(1 for size in expected.values() if size == 1) >= 30


@pytest.mark.parametrize("name,instance,size", _sized_models())
def test_every_envelope_carries_the_size_default_of_its_schema(name, instance, size):
    """A single-object envelope says ``size: 1`` by default; a paginated one
    has no default and the handler counts. The schema decides which."""
    assert instance.size == size, name


def test_admin_jobs_list_serialises_a_status_without_the_handler_setting_it():
    from swagger_server.models.admin_jobs import AdminJobs

    assert AdminJobs().to_dict()["status"] == 200


# --- served servers list ---------------------------------------------------


@pytest.fixture(scope="module")
def served_spec():
    """``/openapi.json`` from a Connexion app built as ``__main__`` builds it,
    minus the database."""
    import connexion

    with open(_SWAGGER) as fh:
        specification = yaml.safe_load(fh)
    for path_item in specification["paths"].values():
        for operation in path_item.values():
            if isinstance(operation, dict):
                operation.pop("security", None)
    # The routing spec carries the very value the rewrite looks for, so a
    # rewrite that reached it would show.
    specification["servers"] = [{"url": ""}]
    app = connexion.App(__name__)
    api = app.add_api(specification, pythonic_params=True)
    client = app.app.test_client()
    before = client.get("/openapi.json").get_json()
    routing = copy.deepcopy(api.specification.raw)
    serve_root_relative_servers(api)
    after = client.get("/openapi.json").get_json()
    return before, after, api, routing, app.app


def test_connexion_alone_serves_an_empty_server_url(served_spec):
    """The defect, pinned: if a Connexion upgrade stops doing this, the
    wrapper is dead code and this test says so."""
    before, _after, _api, _routing, _flask = served_spec
    assert before["servers"] == [{"url": ""}]


def test_served_spec_names_the_root_as_its_server(served_spec):
    _before, after, _api, _routing, _flask = served_spec
    assert after["servers"] == [{"url": "/"}]


def test_the_rewrite_does_not_touch_the_routing_specification(served_spec):
    """Serving the document through the wrapper leaves the specification
    Connexion routes from exactly as it was, empty server URL included."""
    _before, after, api, routing, _flask = served_spec
    assert after["servers"] == [{"url": "/"}]
    assert api.specification.raw["servers"] == [{"url": ""}]
    assert api.specification.raw == routing
    assert api.specification.base_path == ""


def test_the_served_copy_is_not_the_routing_specification(served_spec):
    """The rewrite is in place, so it is only safe on a copy."""
    _before, _after, api, _routing, flask_app = served_spec
    with flask_app.test_request_context("/openapi.json"):
        served = api._handlers._spec_for_prefix()
    assert served["servers"] == [{"url": "/"}]
    assert served is not api.specification.raw
    assert served["servers"] is not api.specification.raw["servers"]


def test_a_non_empty_server_url_is_left_alone():
    spec = {"servers": [{"url": "/prefix"}, {"url": ""}]}
    assert root_relative_servers(spec)["servers"] == [{"url": "/prefix"}, {"url": "/"}]
    assert root_relative_servers({}) == {}


def test_main_applies_the_rewrite_to_the_api_it_adds():
    """``__main__`` cannot be imported without a database, so read it."""
    with open(_MAIN) as fh:
        tree = ast.parse(fh.read())
    main = next(
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == "main"
    )
    added = [
        target.id
        for node in ast.walk(main)
        if isinstance(node, ast.Assign)
        and isinstance(node.value, ast.Call)
        and isinstance(node.value.func, ast.Attribute)
        and node.value.func.attr == "add_api"
        for target in node.targets
        if isinstance(target, ast.Name)
    ]
    assert len(added) == 1, added
    wrapped = [
        node.args[0].id
        for node in ast.walk(main)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "serve_root_relative_servers"
        and len(node.args) == 1
        and isinstance(node.args[0], ast.Name)
    ]
    assert wrapped == added
