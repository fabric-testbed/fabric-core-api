"""The ``servers`` list of the OpenAPI document Connexion serves.

Connexion 2.x does not serve the ``servers`` block of ``swagger.yaml``. On
every ``/openapi.json`` request it replaces the list with one entry whose URL
is the request's base path (``OpenAPISpecification.with_base_path``), so the
document works behind a reverse proxy. This API is mounted at the root, where
the canonical base path is the empty string, and Swagger UI renders
``{"url": ""}`` as an empty "Servers" dropdown.

``"/"`` names the same origin and is what OpenAPI itself assumes when the list
is absent, so the served document says that instead.
"""

ROOT_SERVER_URL = "/"


def root_relative_servers(spec: dict) -> dict:
    """Rewrite an empty server URL to ``/`` in a served spec, in place."""
    for server in spec.get("servers") or []:
        if isinstance(server, dict) and server.get("url") == "":
            server["url"] = ROOT_SERVER_URL
    return spec


def serve_root_relative_servers(api):
    """Make ``api`` (the object ``connexion.App.add_api`` returns) serve ``/``
    where Connexion would serve an empty server URL.

    Connexion's ``InternalHandlers`` serves the spec, and both its JSON and
    YAML views call ``_spec_for_prefix`` on the instance per request. That
    method returns a copy of the spec, so the rewrite never touches the
    specification Connexion routes from.
    """
    handlers = api._handlers
    spec_for_prefix = handlers._spec_for_prefix

    def _spec_for_prefix():
        return root_relative_servers(spec_for_prefix())

    handlers._spec_for_prefix = _spec_for_prefix
    return api
