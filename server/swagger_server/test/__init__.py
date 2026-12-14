"""Test package for the FABRIC Core API.

The legacy ``nose`` + ``flask_testing`` controller tests were retired in favor of
a ``pytest``-based scaffold (the ``test_*`` modules in this package), which grows
alongside the core-api modernization. This package intentionally performs no
imports at collection time so that test discovery never depends on:

* ``flask_testing`` — pins ``from flask import json_available``, removed in Flask 2.x.
* ``nose`` — imports the stdlib ``imp`` module, removed in Python 3.12.

Run the suite with ``uv run pytest`` (see ``[tool.pytest.ini_options]`` in
``pyproject.toml`` for ``pythonpath``/``testpaths`` configuration).
"""
