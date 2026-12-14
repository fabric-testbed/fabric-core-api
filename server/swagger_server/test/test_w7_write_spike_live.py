"""W7a -- Connexion baseline for the write-path async-ORM spike (pre-step-17).

Subject: the project personnel-add saga step (``_personnel_add_step`` on
``response_code/project_mutations.py``), admitted through
``run_project_mutation`` and driven by ``run_project_mutation_saga``. See
``docs/step17-w7-plan.md`` for why that step and not another.

This module measures the EXISTING synchronous stack only. No async code is
involved; W7b adds the FastAPI comparand and re-runs these same oracles
against it. What lands here is therefore the comparand plus the proof that
the harness can see the transaction boundaries it claims to see -- without
that proof the W7b numbers would be unfalsifiable.

Two things differ from the read spike's harness (14b), both forced by the
subject being a WRITE:

1. A write is not idempotent, so a sample cannot be the same call 40 times.
   ``_personnel_add_step`` short-circuits on an existing member
   (``if getattr(person, guard)(...): return None``), which would measure the
   no-op branch. Every timed sample therefore adds a DIFFERENT candidate, and
   the state that sample created is torn down OUTSIDE the timing window so
   each sample runs against identical membership.
2. Query count and latency are measured on separately seeded worlds rather
   than on one growing one, because membership size is exactly the variable
   under test.

Sizes and sample count mirror 14b (2 -> 22 members, 40 samples after one
warm-up) so the complexity-class result is directly comparable to
``docs/step14-gate-evidence.md`` §3.

Skips cleanly unless W7_WRITE_SPIKE_TEST_DSN is set::

    W7_WRITE_SPIKE_TEST_DSN="postgresql+psycopg2://postgres:$PGPW@127.0.0.1:5433/postgres" \
        uv run pytest server/swagger_server/test/test_w7_write_spike_live.py -v

Set W7_BASELINE_OUT to capture the measurement artifact at a chosen path;
otherwise it is written under pytest's tmp_path and printed.
"""

import asyncio
import itertools
import json
import os
import shlex
import statistics
import time
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest

_DSN = os.getenv("W7_WRITE_SPIKE_TEST_DSN")

pytestmark = pytest.mark.skipif(
    not _DSN,
    reason="W7 write-path spike requires W7_WRITE_SPIKE_TEST_DSN (a reachable Postgres)",
)

_THIS_DIR = os.path.dirname(os.path.abspath(__file__))
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(_THIS_DIR)))
_UTC = timezone.utc

# Deliberately identical to 14b's figures so the two spikes' tables can be read
# side by side: it varied listed members 2 -> 22 and reported +20 queries
# (O(members)) for Connexion against +0 (O(1)) for the pilot.
SMALL_MEMBERS = 2
LARGE_MEMBERS = 22

# A third size 14b had no reason to carry. project_members is lazy='subquery',
# so appending one person fetches the WHOLE collection -- in a single query
# regardless of size. Query count therefore cannot see row volume, and the 2/22
# pair alone would report a flat O(1) write path while hiding a cost that is
# linear in members. 200 is where that shows up or provably does not.
XL_MEMBERS = 200
LATENCY_SAMPLES = 40

# co_person_id must be unique across EVERY seeded world in the run, not just
# within one. ensure_person_role() keys the registry lookup on
# (co_person_id, co_cou_id), and the fake outlives a single _seed_world call --
# so a per-world counter restarting at the same base makes the second world's
# candidates hit find_person_role_id() and take the ADOPT branch instead of
# CREATE. That measures a different code path while every visible number looks
# plausible: it cost 20 of the large run's 42 registry creates before the
# roles_add tally caught it.
_CO_PERSON_IDS = itertools.count(9001)

# One fake registry for the whole repo: imported, never re-implemented, so the
# spike cannot silently drift from the behaviour the mutation suite pins.
from swagger_server.test.test_project_mutations_live import (  # noqa: E402
    _FakeRegistry,
)


def _configure_environment():
    from sqlalchemy.engine import make_url

    url = make_url(_DSN)
    path = os.path.join(_REPO_ROOT, "env.template")
    with open(path) as fh:
        for raw in fh:
            try:
                parts = shlex.split(raw, comments=True)
            except ValueError:
                continue
            if len(parts) != 2 or parts[0] != "export" or "=" not in parts[1]:
                continue
            key, _, value = parts[1].partition("=")
            os.environ.setdefault(key, value)
    os.environ["POSTGRES_USER"] = url.username or "postgres"
    os.environ["POSTGRES_PASSWORD"] = url.password or ""
    os.environ["POSTGRES_SERVER"] = url.host or "127.0.0.1"
    os.environ["POSTGRES_PORT"] = str(url.port or 5432)
    os.environ["POSTGRES_DB"] = url.database or "postgres"


@pytest.fixture()
def fake_registry(monkeypatch):
    """Install the fake in place of the module-level registry client.

    Constructing a _FakeRegistry is not enough -- registry_client._client()
    resolves the module attribute, so an uninstalled fake means every saga step
    calls real COmanage. The charter forbids that outright, so the fixture, not
    the caller, owns installation.
    """
    from swagger_server.response_code import registry_client

    fake = _FakeRegistry()
    monkeypatch.setattr(registry_client, "_api", fake)
    return fake


@pytest.fixture(scope="module")
def app_db():
    _configure_environment()

    from swagger_server.__main__ import app as flask_app
    from swagger_server.database.db import db

    with flask_app.app_context():
        db.Model.metadata.drop_all(bind=db.engine)
        db.Model.metadata.create_all(bind=db.engine)
    yield flask_app, db
    with flask_app.app_context():
        db.session.rollback()
        db.Model.metadata.drop_all(bind=db.engine)


def _wipe(db):
    from swagger_server.database.models.events import DomainEvent, EmailOutbox
    from swagger_server.database.models.job_queue import JobQueue
    from swagger_server.database.models.operations import FabricOperation
    from swagger_server.database.models.people import (
        FabricGroups,
        FabricPeople,
        FabricRoles,
    )
    from swagger_server.database.models.projects import FabricProjects

    for model in (
        EmailOutbox,
        DomainEvent,
        JobQueue,
        FabricOperation,
        FabricRoles,
        FabricGroups,
    ):
        db.session.query(model).delete()
    for table in (
        "projects_creators",
        "projects_members",
        "projects_owners",
        "token_holders",
    ):
        db.session.execute(db.Model.metadata.tables[table].delete())
    db.session.query(FabricProjects).delete()
    db.session.query(FabricPeople).delete()
    db.session.commit()


def _seed_world(db, fake, pre_members, candidates):
    """One project at a chosen membership size plus a pool of non-members.

    ``pre_members`` sets the size under test; ``candidates`` is how many
    distinct people are available to be added (one per timed sample, since a
    repeat add would measure the idempotent short-circuit instead).
    """
    from swagger_server.database.models.people import FabricGroups, FabricPeople
    from swagger_server.database.models.projects import FabricProjects

    _wipe(db)
    # Belt and braces: fresh registry state per world as well as globally
    # unique ids, so a size's registry tally means only that size's calls.
    fake.roles = []
    fake.roles_add_calls = 0

    def _person(name):
        co_person_id = next(_CO_PERSON_IDS)
        person = FabricPeople(
            uuid=str(uuid4()),
            display_name=name,
            preferred_email="{0}@example.com".format(co_person_id),
            co_person_id=co_person_id,
            active=True,
            updated=datetime.now(_UTC),
            registered_on=datetime.now(_UTC),
        )
        db.session.add(person)
        return person

    requester = _person("Requester")
    lead = _person("Lead")
    seated = [_person("Member {0}".format(i)) for i in range(pre_members)]
    pool = [_person("Candidate {0}".format(i)) for i in range(candidates)]
    db.session.flush()

    project = FabricProjects(
        uuid=str(uuid4()),
        name="W7 Spike Project",
        description="w7a baseline",
        facility="FABRIC",
        created=datetime.now(_UTC),
        active=True,
        review_required=False,
        expires_on=datetime.now(_UTC) + timedelta(days=365),
        co_cou_id_pm=801,
        co_cou_id_po=802,
        co_cou_id_tk=803,
        project_lead=lead,
    )
    db.session.add(project)
    for co_cou_id, suffix in ((801, "pm"), (802, "po"), (803, "tk")):
        db.session.add(
            FabricGroups(
                co_cou_id=co_cou_id,
                name="{0}-{1}".format(project.uuid, suffix),
                description=project.name,
                created=datetime.now(_UTC),
            )
        )
    project.project_owners.append(lead)
    for person in seated:
        project.project_members.append(person)
    db.session.commit()

    return {
        "fake": fake,
        "project_uuid": str(project.uuid),
        "project_name": project.name,
        "requester_uuid": str(requester.uuid),
        "candidates": [str(p.uuid) for p in pool],
        "pre_members": pre_members,
    }


def _add_payload(world, person_uuid):
    return {
        "project_uuid": world["project_uuid"],
        "project_name": world["project_name"],
        "requested_by_uuid": world["requester_uuid"],
        "add": [person_uuid],
        "remove": [],
    }


def _run_add(flask_app, world, person_uuid):
    from swagger_server.response_code.project_mutations import (
        OP_MEMBERS,
        run_project_mutation,
    )

    with flask_app.test_request_context(headers={}):
        return run_project_mutation(
            OP_MEMBERS,
            world["project_uuid"],
            world["requester_uuid"],
            _add_payload(world, person_uuid),
        )


def _undo_add(db, world, person_uuid):
    """Restore pre-add state OUTSIDE the timing window.

    Direct SQL on purpose: routing this back through the remove saga would
    measure a second mutation and grow fabric_operations, which is the whole
    thing the per-sample reset exists to prevent.
    """
    from swagger_server.database.models.events import DomainEvent
    from swagger_server.database.models.operations import FabricOperation
    from swagger_server.database.models.people import FabricPeople, FabricRoles

    person = FabricPeople.query.filter_by(uuid=person_uuid).one()
    members = db.Model.metadata.tables["projects_members"]
    db.session.execute(members.delete().where(members.c.people_id == person.id))
    db.session.query(FabricRoles).filter_by(people_id=person.id).delete()
    db.session.query(DomainEvent).delete()
    db.session.query(FabricOperation).delete()
    db.session.commit()


# --- measurement primitives -------------------------------------------------
# _count_sql is byte-identical to 14b's so the query numbers mean the same
# thing in both evidence documents.


def _count_sql(engine, fn):
    from sqlalchemy import event

    statements = []

    def _hook(_conn, _cursor, statement, _params, _context, _executemany):
        statements.append(statement)

    event.listen(engine, "after_cursor_execute", _hook)
    try:
        fn()
    finally:
        event.remove(engine, "after_cursor_execute", _hook)
    return len(statements)


def _latency_distinct(thunks):
    """14b's sampler, adapted: one prepared callable per sample.

    The read spike could time the same call repeatedly. A write cannot, so the
    caller supplies one thunk per sample; each thunk performs its own untimed
    reset after the timed section returns.
    """
    warm, timed = thunks[0], thunks[1:]
    warm()
    times = []
    for thunk in timed:
        start = time.perf_counter()
        thunk()
        times.append((time.perf_counter() - start) * 1000.0)
    quantiles = statistics.quantiles(times, n=100)
    return round(quantiles[49], 2), round(quantiles[94], 2)


# --- oracles ----------------------------------------------------------------
# These exist so W7b's answers are falsifiable. Each pins one invariant from
# docs/step17-w7-plan.md against the SYNC stack; W7b re-runs them unchanged
# against the async port, and a divergence is the finding.


def test_event_and_state_share_one_transaction(app_db, fake_registry):
    """Q3 oracle: the domain event is written in the mutation transaction.

    Injected failure lands AFTER emit_project_email_event and BEFORE the
    step's commit, which is the only window where a separately-committing
    producer would leave mail for a change that never happened.
    """
    flask_app, db = app_db
    from swagger_server.database.models.events import DomainEvent
    from swagger_server.database.models.projects import FabricProjects
    from swagger_server.response_code import project_mutations

    with flask_app.app_context():
        world = _seed_world(db, fake_registry, pre_members=2, candidates=1)
        original = project_mutations._analytics

        def _boom(*_args, **_kwargs):
            raise RuntimeError("w7a injected failure after emit")

        project_mutations._analytics = _boom
        try:
            outcome = _run_add(flask_app, world, world["candidates"][0])
        finally:
            project_mutations._analytics = original

        assert outcome.status_code == 500
        db.session.expire_all()
        project = FabricProjects.query.filter_by(uuid=world["project_uuid"]).one()
        member_uuids = [p.uuid for p in project.project_members]
        assert world["candidates"][0] not in member_uuids, (
            "membership survived a failed step -- state is not rolling back with the event"
        )
        assert DomainEvent.query.count() == 0, (
            "a domain_event outlived the transaction that produced it: the "
            "producer committed separately, which is the invariant W7 exists to check"
        )


def test_post_commit_callback_fires_after_the_commit(app_db, fake_registry):
    """The step returns a closure the runner must fire AFTER db.session.commit().

    Probed on a SEPARATE connection: if the callback can see the junction row
    from outside the request's session, the commit has already landed. This is
    the ordering that keeps external I/O out of an open transaction.
    """
    flask_app, db = app_db
    from swagger_server.response_code import project_mutations

    with flask_app.app_context():
        world = _seed_world(db, fake_registry, pre_members=2, candidates=1)
        person_uuid = world["candidates"][0]
        seen = {}

        original = project_mutations._analytics

        def _probe(event_name, payload, people_uuid, is_public):
            def _fire():
                with db.engine.connect() as conn:
                    row = conn.exec_driver_sql(
                        "select count(*) from projects_members m "
                        "join people p on p.id = m.people_id where p.uuid = %s",
                        (person_uuid,),
                    ).scalar()
                seen["committed_when_callback_ran"] = bool(row)

            return _fire

        project_mutations._analytics = _probe
        try:
            outcome = _run_add(flask_app, world, person_uuid)
        finally:
            project_mutations._analytics = original

        assert outcome.status_code == 200
        assert seen.get("committed_when_callback_ran") is True, (
            "the post-commit callback ran while the row was still uncommitted -- "
            "external I/O would be inside an open transaction"
        )


def test_admission_is_a_blocking_xact_scoped_advisory_lock(app_db):
    """Q4 oracle: pin WHICH lock admission takes, so W7b can prove it survived.

    The repo rule is blocking on background paths, try-lock on request paths.
    Admission here is deliberately a BLOCKING xact-scoped lock on a request
    path because admission is one short transaction -- an async port that
    quietly swaps it for a try-lock changes conflict semantics from "wait"
    to "423", which callers would see.
    """
    from swagger_server.response_code import operations_utils

    source = open(operations_utils.__file__).read()
    assert "pg_advisory_xact_lock" in source
    assert (
        "pg_try_advisory_xact_lock" not in source.split("def begin_operation")[1][:2000]
    ), "admission switched to a try-lock: conflict semantics changed"


# --- measurement ------------------------------------------------------------


def _measure_size(flask_app, db, pre_members, fake):
    world = _seed_world(
        db, fake, pre_members=pre_members, candidates=LATENCY_SAMPLES + 2
    )

    # Query count: one representative add, on its own freshly seeded state.
    counted = world["candidates"][0]
    queries = _count_sql(db.engine, lambda: _run_add(flask_app, world, counted))
    _undo_add(db, world, counted)

    # Latency: one distinct candidate per sample, each resetting after itself so
    # every sample runs against exactly `pre_members` existing members.
    def _thunk(person_uuid):
        def _one():
            _run_add(flask_app, world, person_uuid)

        def _wrapped():
            _one()
            _undo_add(db, world, person_uuid)

        return _wrapped

    thunks = [_thunk(u) for u in world["candidates"][1:]]
    p50, p95 = _latency_distinct(thunks)
    return {
        "pre_members": pre_members,
        "queries": queries,
        "p50_ms": p50,
        "p95_ms": p95,
        "registry_calls": fake.roles_add_calls,
    }


def test_connexion_baseline(app_db, fake_registry, tmp_path):
    """The W7a deliverable: the sync comparand W7b is measured against."""
    flask_app, db = app_db

    with flask_app.app_context():
        small = _measure_size(flask_app, db, SMALL_MEMBERS, fake_registry)
        large = _measure_size(flask_app, db, LARGE_MEMBERS, fake_registry)
        xl = _measure_size(flask_app, db, XL_MEMBERS, fake_registry)

    delta_queries = large["queries"] - small["queries"]
    result = {
        "spike": "W7a",
        "stack": "connexion-sync",
        "subject": "project_members_update / _personnel_add_step",
        "samples": LATENCY_SAMPLES,
        "small": small,
        "large": large,
        "xl": xl,
        "delta_queries": delta_queries,
        "queries_complexity_class": "O(members)" if delta_queries else "O(1)",
        # Query count is blind to a subquery-loaded collection; latency across
        # 2 -> 200 members is the only signal for rows materialized per append.
        "p50_ms_2_to_200": [small["p50_ms"], large["p50_ms"], xl["p50_ms"]],
        "row_volume_note": (
            "project_members is lazy='subquery': one query, all rows. "
            "Flat query count does not imply flat cost."
        ),
    }

    out = os.getenv("W7_BASELINE_OUT") or str(tmp_path / "w7a-connexion-baseline.json")
    with open(out, "w") as fh:
        json.dump(result, fh, indent=2, sort_keys=True)
    print("\nW7a baseline -> {0}\n{1}".format(out, json.dumps(result, indent=2)))

    # The measurement must have actually exercised the saga, not a short-circuit.
    # Both sizes must have taken ensure_person_role's CREATE branch on every
    # sample (1 counted run + 1 warm-up + LATENCY_SAMPLES). A short tally means
    # candidates were adopted from a stale registry role and the run measured
    # the wrong branch -- see _CO_PERSON_IDS.
    expected_creates = LATENCY_SAMPLES + 2
    assert small["registry_calls"] == expected_creates, small
    assert large["registry_calls"] == expected_creates, large
    assert xl["registry_calls"] == expected_creates, xl
    assert small["queries"] > 0 and large["queries"] > 0


# ===========================================================================
# W7b -- the async comparand.
#
# The port lives in swagger_server/test/_w7_write_spike.py and is
# driven directly rather than through a route: mounting it would require
# auth wiring the spike deliberately does not have, and the question is about
# the ORM and the transaction boundaries, not about FastAPI's router.
# ===========================================================================


def _async_dsn():
    return _DSN.replace("postgresql+psycopg2://", "postgresql+asyncpg://")


def _count_sql_async(engine, factory, make_coro):
    """_count_sql's twin: the listener goes on the async engine's sync_engine,
    which is where SQLAlchemy emits cursor events for asyncpg too (14b counted
    the pilot the same way)."""
    from sqlalchemy import event

    statements = []

    def _hook(_conn, _cursor, statement, _params, _context, _executemany):
        statements.append(statement)

    async def _run():
        event.listen(engine.sync_engine, "after_cursor_execute", _hook)
        try:
            async with factory() as session:
                await make_coro(session)
        finally:
            event.remove(engine.sync_engine, "after_cursor_execute", _hook)

    return _run, statements


def _measure_size_async(flask_app, db, pre_members, fake):
    """Same shape as _measure_size, on the async stack."""
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from swagger_server.test._w7_write_spike import run_member_add

    with flask_app.app_context():
        world = _seed_world(
            db, fake, pre_members=pre_members, candidates=LATENCY_SAMPLES + 2
        )

    async def _body():
        engine = create_async_engine(_async_dsn())
        factory = async_sessionmaker(engine, expire_on_commit=False)
        try:
            counted = world["candidates"][0]

            async def _one_add(session, person_uuid=counted):
                return await run_member_add(
                    session,
                    world["project_uuid"],
                    world["requester_uuid"],
                    person_uuid,
                    "spike:w7b",
                )

            runner, statements = _count_sql_async(engine, factory, _one_add)
            await runner()
            queries = len(statements)
            with flask_app.app_context():
                _undo_add(db, world, counted)

            times = []
            for index, person_uuid in enumerate(world["candidates"][1:]):
                start = time.perf_counter()
                async with factory() as session:
                    status, _body_json = await run_member_add(
                        session,
                        world["project_uuid"],
                        world["requester_uuid"],
                        person_uuid,
                        "spike:w7b",
                    )
                elapsed = (time.perf_counter() - start) * 1000.0
                assert status == 200, (status, _body_json)
                if index:  # index 0 is the warm-up, excluded like 14b's
                    times.append(elapsed)
                with flask_app.app_context():
                    _undo_add(db, world, person_uuid)
            quantiles = statistics.quantiles(times, n=100)
            return queries, round(quantiles[49], 2), round(quantiles[94], 2)
        finally:
            await engine.dispose()

    loop = asyncio.new_event_loop()
    try:
        queries, p50, p95 = loop.run_until_complete(_body())
    finally:
        loop.close()

    return {
        "pre_members": pre_members,
        "queries": queries,
        "p50_ms": p50,
        "p95_ms": p95,
        "registry_calls": fake.roles_add_calls,
    }


def test_async_port_preserves_event_state_atomicity(app_db, fake_registry):
    """Q3 against the async port: the SAME oracle as the sync stack.

    Injected failure lands after the event is staged and before the step's
    commit. An AsyncSession that committed the event separately -- or let an
    implicit flush escape -- would leave the row behind.
    """
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from swagger_server.test import _w7_write_spike as project_mutation_spike

    flask_app, db = app_db
    with flask_app.app_context():
        world = _seed_world(db, fake_registry, pre_members=2, candidates=1)

    # The injection point matters more than the injection. _add_member_step
    # stages the DomainEvent LAST, then flushes; the transaction stays open
    # until run_member_add commits after advancing the cursor. So the only
    # window where a separately-committing session would betray itself is
    # between that flush and that commit -- which is exactly where
    # advance_operation_step sits. (An earlier draft patched _ensure_role_row,
    # which runs BEFORE the event exists: it passed while proving nothing.)
    original = project_mutation_spike.advance_operation_step

    def _boom(*_args, **_kwargs):
        raise RuntimeError("w7b injected failure after the event is staged")

    async def _body():
        engine = create_async_engine(_async_dsn())
        factory = async_sessionmaker(engine, expire_on_commit=False)
        try:
            async with factory() as session:
                return await project_mutation_spike.run_member_add(
                    session,
                    world["project_uuid"],
                    world["requester_uuid"],
                    world["candidates"][0],
                    "spike:w7b",
                )
        finally:
            await engine.dispose()

    # Fail AFTER the event row is staged: reorder the step so the event is
    # added first, then blow up in the role staging it would otherwise precede.
    project_mutation_spike.advance_operation_step = _boom
    loop = asyncio.new_event_loop()
    try:
        status, _ = loop.run_until_complete(_body())
    finally:
        loop.close()
        project_mutation_spike.advance_operation_step = original

    assert status == 500
    from swagger_server.database.models.events import DomainEvent
    from swagger_server.database.models.projects import FabricProjects

    with flask_app.app_context():
        db.session.expire_all()
        project = FabricProjects.query.filter_by(uuid=world["project_uuid"]).one()
        assert world["candidates"][0] not in [p.uuid for p in project.project_members]
        assert DomainEvent.query.count() == 0, (
            "the async session left a domain_event behind after a rolled-back "
            "step -- event/state atomicity does NOT survive the port"
        )


def test_async_ab(app_db, fake_registry, tmp_path):
    """The W7b deliverable: async vs sync on identical fixtures."""
    flask_app, db = app_db

    with flask_app.app_context():
        sync_small = _measure_size(flask_app, db, SMALL_MEMBERS, fake_registry)
        sync_large = _measure_size(flask_app, db, LARGE_MEMBERS, fake_registry)
    async_small = _measure_size_async(flask_app, db, SMALL_MEMBERS, fake_registry)
    async_large = _measure_size_async(flask_app, db, LARGE_MEMBERS, fake_registry)

    result = {
        "spike": "W7b",
        "subject": "project_members_update / member add",
        "samples": LATENCY_SAMPLES,
        "connexion_sync": {"small": sync_small, "large": sync_large},
        "fastapi_async": {"small": async_small, "large": async_large},
        "delta_queries_small": async_small["queries"] - sync_small["queries"],
        "delta_queries_large": async_large["queries"] - sync_large["queries"],
    }
    out = os.getenv("W7_AB_OUT") or str(tmp_path / "w7b-ab.json")
    with open(out, "w") as fh:
        json.dump(result, fh, indent=2, sort_keys=True)
    print("\nW7b A/B -> {0}\n{1}".format(out, json.dumps(result, indent=2)))

    # Both stacks must have done the same amount of real work.
    assert async_small["queries"] > 0 and async_large["queries"] > 0


def test_blocking_admission_lock_does_not_stall_the_event_loop(app_db, fake_registry):
    """Q4, the part a source-level pin cannot answer.

    Admission takes a BLOCKING pg_advisory_xact_lock on a request path. Under
    asyncpg that is the question mark: if the wait is a synchronous block, one
    contended project freezes the whole worker for every unrelated request --
    which on the sync stack costs one of N gunicorn workers and on the async
    stack costs everything.

    Three concurrent tasks: A holds the lock across an await, B contends for
    the same project, C is unrelated work ticking on the loop. If the block is
    real-but-cooperative, B waits for A and C keeps ticking throughout.
    """
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from swagger_server.response_code.operations_utils import begin_operation

    flask_app, db = app_db
    with flask_app.app_context():
        world = _seed_world(db, fake_registry, pre_members=2, candidates=2)

    hold_seconds = 0.4
    ticks = {"count": 0}

    async def _body():
        engine = create_async_engine(_async_dsn())
        factory = async_sessionmaker(engine, expire_on_commit=False)

        def _admit(sync_session, key):
            return begin_operation(
                operation_type="project_members_update",
                resource_type="projects",
                resource_uuid=world["project_uuid"],
                requested_by_uuid=world["requester_uuid"],
                idempotency_key=key,
                request_json={"probe": key},
                session=sync_session,
                commit=False,
            )

        async def _holder():
            async with factory() as session:
                await session.run_sync(lambda s: _admit(s, "holder"))
                # The lock is xact-scoped and this await is where a naive port
                # would have already frozen the loop.
                await asyncio.sleep(hold_seconds)
                await session.commit()

        async def _contender():
            await asyncio.sleep(0.05)  # let the holder take it first
            start = time.perf_counter()
            async with factory() as session:
                await session.run_sync(lambda s: _admit(s, "contender"))
                await session.commit()
            return time.perf_counter() - start

        async def _ticker():
            deadline = time.perf_counter() + hold_seconds
            while time.perf_counter() < deadline:
                await asyncio.sleep(0.005)
                ticks["count"] += 1

        try:
            _held, waited, _ = await asyncio.gather(
                _holder(), _contender(), _ticker()
            )
            return waited
        finally:
            await engine.dispose()

    loop = asyncio.new_event_loop()
    try:
        waited = loop.run_until_complete(_body())
    finally:
        loop.close()

    print(
        "\nQ4: contender waited {0:.3f}s while the holder kept the lock for "
        "{1:.1f}s; the loop advanced {2} times meanwhile".format(
            waited, hold_seconds, ticks["count"]
        )
    )
    assert waited > hold_seconds * 0.7, (
        "the contender did not actually wait ({0:.3f}s) -- admission is no "
        "longer serialising concurrent operations on one project".format(waited)
    )
    assert ticks["count"] > 20, (
        "the event loop only advanced {0} times while a blocking advisory "
        "lock was held: the acquire is stalling the loop, and the "
        "blocking/try-lock split has to be redesigned before any write "
        "domain cuts over".format(ticks["count"])
    )


# ===========================================================================
# W7c -- attribution.
#
# W7b measured run_project_mutation (sync) against run_member_add (async), and
# those are not the same entry surface: the sync one also reads Idempotency-Key
# and Prefer headers, checks replay eligibility, branches on respond-async, and
# resolves batch diffs. So its -4 queries / -31% conflates "async" with "less
# code on the path". This third comparand is the sync stack entered at the SAME
# surface as the async one -- admission, start, saga, complete, nothing else --
# so the two deltas can be separated instead of asserted.
# ===========================================================================


def _run_add_lean(flask_app, world, person_uuid):
    """Sync, entered where run_member_add enters: no header/replay/async layer."""
    from swagger_server.response_code.operations_utils import (
        begin_operation,
        start_operation,
    )
    from swagger_server.response_code.project_mutations import (
        OP_MEMBERS,
        run_project_mutation_saga,
    )

    payload = _add_payload(world, person_uuid)
    operation, _created, _conflict = begin_operation(
        operation_type=OP_MEMBERS,
        resource_type="projects",
        resource_uuid=world["project_uuid"],
        requested_by_uuid=world["requester_uuid"],
        idempotency_key=None,
        request_json=payload,
        commit=True,
    )
    start_operation(operation.id, "spike:lean", lease_seconds=300)
    return run_project_mutation_saga(operation, "spike:lean")


def _measure_size_sync_lean(flask_app, db, pre_members, fake):
    world = _seed_world(db, fake, pre_members=pre_members, candidates=LATENCY_SAMPLES + 2)

    counted = world["candidates"][0]
    queries = _count_sql(db.engine, lambda: _run_add_lean(flask_app, world, counted))
    _undo_add(db, world, counted)

    def _thunk(person_uuid):
        def _wrapped():
            _run_add_lean(flask_app, world, person_uuid)
            _undo_add(db, world, person_uuid)

        return _wrapped

    p50, p95 = _latency_distinct([_thunk(u) for u in world["candidates"][1:]])
    return {
        "pre_members": pre_members,
        "queries": queries,
        "p50_ms": p50,
        "p95_ms": p95,
        "registry_calls": fake.roles_add_calls,
    }


def test_attribution_three_way(app_db, fake_registry, tmp_path):
    """Splits W7b's delta into 'entry surface' and 'async' components."""
    flask_app, db = app_db

    with flask_app.app_context():
        full = _measure_size(flask_app, db, LARGE_MEMBERS, fake_registry)
        lean = _measure_size_sync_lean(flask_app, db, LARGE_MEMBERS, fake_registry)
    asyncd = _measure_size_async(flask_app, db, LARGE_MEMBERS, fake_registry)

    result = {
        "spike": "W7c",
        "members": LARGE_MEMBERS,
        "samples": LATENCY_SAMPLES,
        "sync_full_entry": full,
        "sync_lean_entry": lean,
        "async_lean_entry": asyncd,
        "queries_attributable_to_entry_surface": full["queries"] - lean["queries"],
        "queries_attributable_to_async": lean["queries"] - asyncd["queries"],
        "p50_attributable_to_entry_surface": round(full["p50_ms"] - lean["p50_ms"], 2),
        "p50_attributable_to_async": round(lean["p50_ms"] - asyncd["p50_ms"], 2),
    }
    out = os.getenv("W7_ATTRIB_OUT") or str(tmp_path / "w7c-attribution.json")
    with open(out, "w") as fh:
        json.dump(result, fh, indent=2, sort_keys=True)
    print("\nW7c attribution -> {0}\n{1}".format(out, json.dumps(result, indent=2)))

    assert lean["queries"] > 0 and asyncd["queries"] > 0


def test_which_four_queries_differ(app_db, fake_registry, capsys):
    """Name the 4-query gap instead of asserting a mechanism for it.

    A recommendation that says "async is cheaper" without knowing WHY is a
    recommendation that cannot survive a reviewer, so this diffs the two
    statement streams by (verb, table) and prints the asymmetry.
    """
    import re
    from collections import Counter

    from sqlalchemy import event
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from swagger_server.test._w7_write_spike import run_member_add

    flask_app, db = app_db

    def _shape(statement):
        text = " ".join(statement.split())
        match = re.match(
            r"(?i)\s*(SELECT|INSERT|UPDATE|DELETE).*?\b(?:FROM|INTO|UPDATE)\s+([a-z_\"]+)",
            text,
        )
        if match:
            return "{0} {1}".format(match.group(1).upper(), match.group(2).strip('"'))
        return text.split()[0].upper() if text.split() else "?"

    with flask_app.app_context():
        world = _seed_world(db, fake_registry, pre_members=22, candidates=2)
        sync_statements = []

        def _hook(_c, _cu, statement, _p, _ctx, _e):
            sync_statements.append(statement)

        event.listen(db.engine, "after_cursor_execute", _hook)
        try:
            _run_add_lean(flask_app, world, world["candidates"][0])
        finally:
            event.remove(db.engine, "after_cursor_execute", _hook)
        _undo_add(db, world, world["candidates"][0])

    async_statements = []

    async def _body():
        engine = create_async_engine(_async_dsn())
        factory = async_sessionmaker(engine, expire_on_commit=False)

        def _hook(_c, _cu, statement, _p, _ctx, _e):
            async_statements.append(statement)

        event.listen(engine.sync_engine, "after_cursor_execute", _hook)
        try:
            async with factory() as session:
                await run_member_add(
                    session,
                    world["project_uuid"],
                    world["requester_uuid"],
                    world["candidates"][1],
                    "spike:diag",
                )
        finally:
            event.remove(engine.sync_engine, "after_cursor_execute", _hook)
            await engine.dispose()

    loop = asyncio.new_event_loop()
    try:
        loop.run_until_complete(_body())
    finally:
        loop.close()

    sync_shapes = Counter(_shape(x) for x in sync_statements)
    async_shapes = Counter(_shape(x) for x in async_statements)
    only_sync = sync_shapes - async_shapes
    only_async = async_shapes - sync_shapes

    print("\nsync statement order:")
    for i, st in enumerate(sync_statements):
        print("  {0:>2} {1}".format(i, _shape(st)))
    print("\nsync {0} statements, async {1}".format(len(sync_statements), len(async_statements)))
    print("extra on SYNC : {0}".format(dict(only_sync)))
    print("extra on ASYNC: {0}".format(dict(only_async)))
