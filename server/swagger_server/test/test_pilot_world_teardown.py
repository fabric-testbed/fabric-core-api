"""#253 — a module that seeds the pilot world must hand the database back empty.

The pilot world (``_pilot_fixture``) is seeded into one throwaway Postgres and is
densely cross-linked. When a seeding module left it behind, every later module
on the same DSN that clears its own tables with row deletes was exposed:
``test_admin_jobs_live``'s ``DELETE FROM people`` failed on
``profiles_people_people_id_fkey`` — 23 errors in the full live matrix on one
database (fabric-dev, 2026-09-13), and the reason "run the matrix only on a
fresh PG" became folklore. The residue also survives into the NEXT pytest run
against that database.

The fix is structural: every fixture that seeds the world arranges for
``reset_schema`` to run however the module exits. This pin accepts the two
forms that survive a setup failure part-way through seeding --
``request.addfinalizer(... reset_schema ...)`` registered before the first
seed, or a ``try``/``finally`` whose ``finally`` resets and whose ``try`` holds
every seed -- and rejects a bare reset after ``yield``, which never runs when
setup raises. It follows the module's own import of ``_pilot_fixture`` (any
alias, or directly imported names) and module-level helpers that seed on a
fixture's behalf, and it is exercised against synthetic modules below so its
blind spots are tested rather than assumed. DB-free; the behavior itself is
proven by the live matrix on one DSN.
"""

import ast
import os

HERE = os.path.dirname(os.path.abspath(__file__))

SEEDERS = frozenset(
    {
        "seed_announcements",
        "seed_projects_world",
        "seed_metrics_world",
        "seed_identity_world",
        "seed_people_world",
        "seed_storage_world",
        "seed_quotas_world",
        "seed_service_tokens",
    }
)
RESET = "reset_schema"

KNOWN_SEEDING_MODULES = {
    "test_fastapi_auth_live.py",
    "test_fastapi_pilot_live.py",
    "test_fastapi_pilot_spike_live.py",
}


def _pilot_bindings(tree):
    """(module aliases, {local name: _pilot_fixture attribute}) bound by imports."""
    aliases, direct = set(), {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            module = node.module or ""
            for alias in node.names:
                if alias.name == "_pilot_fixture" and (
                    module in ("", "swagger_server.test") or module.endswith(".test")
                ):
                    aliases.add(alias.asname or alias.name)
                elif module.endswith("_pilot_fixture"):
                    direct[alias.asname or alias.name] = alias.name
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.endswith("._pilot_fixture") and alias.asname:
                    aliases.add(alias.asname)
    return aliases, direct


def _is_fixture(fn):
    for dec in fn.decorator_list:
        target = dec.func if isinstance(dec, ast.Call) else dec
        if (
            isinstance(target, ast.Attribute)
            and target.attr == "fixture"
            and isinstance(target.value, ast.Name)
            and target.value.id == "pytest"
        ):
            return True
    return False


def seeding_offenders(source, filename="<module>"):
    """Names of functions in ``source`` that seed the pilot world unguarded."""
    tree = ast.parse(source, filename=filename)
    aliases, direct = _pilot_bindings(tree)

    def refers_to(node, names):
        if isinstance(node, ast.Attribute):
            return (
                isinstance(node.value, ast.Name)
                and node.value.id in aliases
                and node.attr in names
            )
        if isinstance(node, ast.Name):
            return direct.get(node.id) in names
        return False

    functions = {
        n.name: n
        for n in tree.body
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    helpers = {
        name
        for name, fn in functions.items()
        if any(
            isinstance(c, ast.Call) and refers_to(c.func, SEEDERS) for c in ast.walk(fn)
        )
    }

    def seed_lines(fn):
        return [
            c.lineno
            for c in ast.walk(fn)
            if isinstance(c, ast.Call)
            and (
                refers_to(c.func, SEEDERS)
                or (
                    isinstance(c.func, ast.Name)
                    and c.func.id in helpers
                    and c.func.id != fn.name
                )
            )
        ]

    def mentions_reset(node):
        return any(refers_to(sub, {RESET}) for sub in ast.walk(node))

    def guarded(fn, lines):
        for sub in ast.walk(fn):
            if (
                isinstance(sub, ast.Call)
                and isinstance(sub.func, ast.Attribute)
                and sub.func.attr == "addfinalizer"
                and mentions_reset(sub)
                and sub.lineno < min(lines)
            ):
                return True
            if (
                isinstance(sub, ast.Try)
                and sub.body
                and any(mentions_reset(stmt) for stmt in sub.finalbody)
                and sub.body[0].lineno <= min(lines)
                and max(lines) <= sub.body[-1].end_lineno
            ):
                return True
        return False

    offenders = []
    for name, fn in functions.items():
        lines = seed_lines(fn)
        if not lines:
            continue
        if not _is_fixture(fn):
            if name in helpers:
                continue  # seeds on a caller's behalf; the caller is checked
            offenders.append(name)
        elif not guarded(fn, lines):
            offenders.append(name)
    return offenders


def _module_sources():
    for name in sorted(os.listdir(HERE)):
        if name.endswith(".py") and name != "_pilot_fixture.py":
            with open(os.path.join(HERE, name)) as fh:
                yield name, fh.read()


# ---------------------------------------------------------------------------
# The pin, over the real test modules
# ---------------------------------------------------------------------------


def test_the_scan_still_finds_the_known_seeding_modules():
    # guards the pin itself against silently seeing nothing
    seeding = set()
    for name, source in _module_sources():
        tree = ast.parse(source, filename=name)
        aliases, direct = _pilot_bindings(tree)
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and (
                (
                    isinstance(node.func, ast.Attribute)
                    and isinstance(node.func.value, ast.Name)
                    and node.func.value.id in aliases
                    and node.func.attr in SEEDERS
                )
                or (
                    isinstance(node.func, ast.Name)
                    and direct.get(node.func.id) in SEEDERS
                )
            ):
                seeding.add(name)
    assert KNOWN_SEEDING_MODULES <= seeding, sorted(seeding)


def test_every_pilot_world_fixture_resets_however_the_module_exits():
    offenders = [
        "{0}::{1}".format(name, fn)
        for name, source in _module_sources()
        for fn in seeding_offenders(source, name)
    ]
    assert not offenders, (
        "these seed the pilot world without a failure-safe reset_schema "
        "(request.addfinalizer registered before seeding, or try/finally), so "
        "the next module on the same DSN can inherit the rows (#253): "
        "{0}".format(offenders)
    )


def test_seeding_starts_from_the_same_reset():
    with open(os.path.join(HERE, "_pilot_fixture.py")) as fh:
        tree = ast.parse(fh.read())
    seed = next(
        n
        for n in tree.body
        if isinstance(n, ast.FunctionDef) and n.name == "seed_announcements"
    )
    assert any(
        isinstance(c, ast.Call) and isinstance(c.func, ast.Name) and c.func.id == RESET
        for c in ast.walk(seed)
    ), "seed_announcements must start from reset_schema, the teardown's twin"


# ---------------------------------------------------------------------------
# The checker, over synthetic modules: its blind spots, tested
# ---------------------------------------------------------------------------

_IMPORTS = "import pytest\nfrom swagger_server.test import _pilot_fixture as fixture\n"


def _offenders(body, imports=_IMPORTS):
    return seeding_offenders(imports + body)


def test_checker_accepts_a_finalizer_registered_before_seeding():
    assert (
        _offenders(
            "@pytest.fixture(scope='module')\n"
            "def world(request):\n"
            "    request.addfinalizer(lambda: fixture.reset_schema(db, app))\n"
            "    fixture.seed_announcements(db, app)\n"
            "    yield\n"
        )
        == []
    )


def test_checker_accepts_try_finally_around_every_seed():
    assert (
        _offenders(
            "@pytest.fixture\n"
            "def world():\n"
            "    try:\n"
            "        fixture.seed_announcements(db, app)\n"
            "        fixture.seed_metrics_world(db, app)\n"
            "        yield\n"
            "    finally:\n"
            "        fixture.reset_schema(db, app)\n"
        )
        == []
    )


def test_checker_rejects_a_bare_reset_after_yield():
    # never runs when setup raises part-way through seeding
    assert _offenders(
        "@pytest.fixture\n"
        "def world():\n"
        "    fixture.seed_announcements(db, app)\n"
        "    yield\n"
        "    fixture.reset_schema(db, app)\n"
    ) == ["world"]


def test_checker_rejects_a_finalizer_registered_after_seeding():
    assert _offenders(
        "@pytest.fixture\n"
        "def world(request):\n"
        "    fixture.seed_announcements(db, app)\n"
        "    request.addfinalizer(lambda: fixture.reset_schema(db, app))\n"
        "    yield\n"
    ) == ["world"]


def test_checker_follows_any_import_alias():
    assert _offenders(
        "@pytest.fixture\ndef world():\n    pf.seed_metrics_world(db, app)\n    yield\n",
        imports="import pytest\nfrom swagger_server.test import _pilot_fixture as pf\n",
    ) == ["world"]


def test_checker_follows_directly_imported_seeders():
    assert _offenders(
        "@pytest.fixture\ndef world():\n    seed_metrics_world(db, app)\n    yield\n",
        imports=(
            "import pytest\n"
            "from swagger_server.test._pilot_fixture import seed_metrics_world\n"
        ),
    ) == ["world"]


def test_checker_credits_a_guarded_fixture_that_seeds_through_a_helper():
    assert (
        _offenders(
            "def _seed_all():\n"
            "    fixture.seed_announcements(db, app)\n"
            "@pytest.fixture\n"
            "def world(request):\n"
            "    request.addfinalizer(lambda: fixture.reset_schema(db, app))\n"
            "    _seed_all()\n"
            "    yield\n"
        )
        == []
    )


def test_checker_rejects_an_unguarded_caller_of_a_seeding_helper():
    assert _offenders(
        "def _seed_all():\n"
        "    fixture.seed_announcements(db, app)\n"
        "@pytest.fixture\n"
        "def world():\n"
        "    _seed_all()\n"
        "    yield\n"
        "def test_direct():\n"
        "    _seed_all()\n"
    ) == ["world", "test_direct"]
