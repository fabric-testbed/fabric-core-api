"""State oracle for the storage write domain (step 17e-2, A3 clause (b)).

Amendment A3 (``docs/step15-gate-decision.md`` §A3) lets a write operation
join the ported set only when, among other things, **(b)** its port is
covered by an A/B oracle that compares, per case, *the persisted rows and the
audit lines left behind on both stacks -- not the response bytes alone* --
and that oracle is mutation-tested (W7 condition 3: "an oracle that has never
failed is a decoration", ``docs/step17-w7-evidence.md`` §3).

This module is that oracle's pure half. It knows nothing about pytest or
about which stack answered the request; it observes one request through any
client and reduces it to five things the 17e-4 A/B can compare per case:

    Observation(status, body_bytes, md5, state_diff, metrics_lines)

* ``snapshot_storage_state(db)`` reads, by raw SQL, every column of
  ``storage`` the API can change, the ``storage_sites`` rows (ordered by id,
  the legacy relationship order) and the ``projects_storage`` links.
* ``diff_state(before, after)`` names added/removed/changed rows, sites and
  links, with the changed COLUMNS named (``{column: (before, after)}``).
* ``capture_metrics_lines()`` hooks ``metricsLogger`` -- the logger both
  stacks write their ``Storage event`` / ``Project event`` audit lines to --
  for the duration of one request.
* ``observe(db, fn)`` snapshots, runs ``fn()``, captures, snapshots again.
* ``compare_observations(legacy, port)`` returns the NAMES of the facets that
  differ (``status``, ``body``, ``state_diff``, ``metrics_lines``), so a case
  table can say *which* contract a port broke, not only that one did.

**The masked-stamp rule.** The port is allowed to differ from legacy only in
what the server stamps: the ``modified`` timestamp (dropped from every row;
``mask_state_diff`` says why its presence cannot be pinned either), the
uuid4 of a row the request itself created (and therefore the ``stg:<uuid>``
in that request's audit lines, the ``uuid`` in a POST body, and that row's
``created`` column), the DIGITS of a POST body's ``created_on`` (its shape,
``NNNN-NN-NN NN:NN:NN.NNNNNN+NN:NN``, is still compared, so a port that
renders ``2026-10-20T12:00:07Z`` is named), and the sequence ids of
``storage_sites`` rows the request inserted. Those stamps are PRESENT in
``Observation.state_diff`` and ``Observation.metrics_lines`` -- a test that
wants to see the stamp can -- and are masked only inside
``compare_observations`` via ``mask_state_diff`` and ``mask_metrics_lines``.
Everything else (``active``, ``expires_on``, ``volume_name``,
``volume_size_gb``, ``created_by_uuid``, ``modified_by_uuid``, the
``created`` of a row the request did not bear, the project link, the site
set) must match exactly.

Why raw SQL and not the ORM: the oracle must see what the database holds
after the request's commits, not what a session's identity map remembers.
Every snapshot runs in a FRESH app context of its own -- Flask-SQLAlchemy 3
keys the session on the app context object, so a fresh context is a fresh
session -- and ends its transaction with ``rollback``: it never reads
through, autoflushes or rolls back a session the caller's context holds,
and the next snapshot sees later commits under READ COMMITTED.
"""

import hashlib
import logging
import re
from contextlib import contextmanager
from dataclasses import dataclass, field, replace

# Columns of ``storage`` the API can change, in snapshot order, plus
# ``created``: not reachable through the API, but stamped on a row the
# request bears, so it is masked on born uuids only and compared exactly on
# every other row (a re-insert that lost it would show). ``id`` is
# deliberately absent (the sequence is a stamp of the heap, not of the API).
ROW_COLUMNS = (
    "active",
    "expires_on",
    "volume_name",
    "volume_size_gb",
    "modified",
    "modified_by_uuid",
    "created_by_uuid",
    "project_id",
    "requested_by_id",
    "created",
)

# Server-stamped columns dropped from every row of a masked diff.
STAMP_COLUMNS = frozenset({"modified"})

# Audit-line prefixes the storage domain emits (storage_utils.py,
# storage_controller.py). AUTHN lines and others are not this oracle's.
AUDIT_PREFIXES = ("Storage event", "Project event")

METRICS_LOGGER_NAME = "metricsLogger"

_ROWS_SQL = (
    "select uuid, active, expires_on, volume_name, volume_size_gb, modified,"
    " modified_by_uuid, created_by_uuid, project_id, requested_by_id, created"
    " from storage order by id"
)
_SITES_SQL = (
    "select s.uuid, ss.id, ss.site from storage_sites ss"
    " join storage s on s.id = ss.storage_id order by ss.id"
)
_LINKS_SQL = (
    "select p.uuid, s.uuid from projects_storage ps"
    " join projects p on p.id = ps.projects_id"
    " join storage s on s.id = ps.storage_id"
)

_UUID4_RE = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}"
)
_CREATED_ON_RE = re.compile(r'"created_on": "([^"]*)"')
_DIGIT_RE = re.compile(r"[0-9]")
NEW_UUID = "<new-uuid>"
NEW_CREATED = "<new-created>"


# --------------------------------------------------------------------------
# snapshot / diff
# --------------------------------------------------------------------------


def empty_state():
    return {"storage": {}, "storage_sites": {}, "projects_storage": set()}


def snapshot_storage_state(db, flask_app=None):
    """``{"storage": {uuid: {column: value}}, "storage_sites": {uuid: [(id,
    site), ...]}, "projects_storage": {(project uuid, storage uuid), ...}}``.

    Every storage row gets a ``storage_sites`` entry (possibly ``[]``) so a
    site-set change on an existing row reads as *changed*, never as *added*.

    Reads inside a fresh ``flask_app.app_context()`` -- always, even when the
    caller already holds one. Flask-SQLAlchemy 3 keys the session on the app
    context object, so reusing the caller's context would read through the
    caller's session: a handler's uncommitted state would be autoflushed
    into the after-snapshot and then rolled back by it. Pass the app; when
    none is passed the current app is used (so a context must be active),
    and the read still gets a fresh, nested context of its own.
    """
    from sqlalchemy import text

    if flask_app is None:
        from flask import current_app

        flask_app = current_app._get_current_object()

    with flask_app.app_context():
        try:
            rows = db.session.execute(text(_ROWS_SQL)).all()
            sites = db.session.execute(text(_SITES_SQL)).all()
            links = db.session.execute(text(_LINKS_SQL)).all()
        finally:
            db.session.rollback()

    state = empty_state()
    for row in rows:
        state["storage"][str(row[0])] = dict(zip(ROW_COLUMNS, row[1:]))
        state["storage_sites"][str(row[0])] = []
    for storage_uuid, site_id, site in sites:
        state["storage_sites"].setdefault(str(storage_uuid), []).append((site_id, site))
    for project_uuid, storage_uuid in links:
        state["projects_storage"].add((str(project_uuid), str(storage_uuid)))
    return state


def diff_state(before, after):
    """Named differences between two snapshots.

    ``{"storage": {"added": {uuid: row}, "removed": {uuid: row},
    "changed": {uuid: {column: (before, after)}}},
    "storage_sites": {"added": {uuid: [(id, site)]}, "removed": {...},
    "changed": {uuid: (before_list, after_list)}},
    "projects_storage": {"added": {(p, s)}, "removed": {(p, s)}}}``

    Facets with nothing to say are omitted, so an unchanged world diffs to
    ``{}`` and ``bool(diff)`` answers "did the request touch anything".
    """
    out = {}

    b_rows, a_rows = before["storage"], after["storage"]
    added = {k: a_rows[k] for k in a_rows if k not in b_rows}
    removed = {k: b_rows[k] for k in b_rows if k not in a_rows}
    changed = {}
    for k in a_rows:
        if k not in b_rows:
            continue
        cols = {
            col: (b_rows[k][col], a_rows[k][col])
            for col in ROW_COLUMNS
            if b_rows[k][col] != a_rows[k][col]
        }
        if cols:
            changed[k] = cols
    _put(out, "storage", added, removed, changed)

    b_sites, a_sites = before["storage_sites"], after["storage_sites"]
    added = {k: list(a_sites[k]) for k in a_sites if k not in b_sites}
    removed = {k: list(b_sites[k]) for k in b_sites if k not in a_sites}
    changed = {
        k: (list(b_sites[k]), list(a_sites[k]))
        for k in a_sites
        if k in b_sites and list(b_sites[k]) != list(a_sites[k])
    }
    _put(out, "storage_sites", added, removed, changed)

    b_links, a_links = before["projects_storage"], after["projects_storage"]
    _put(out, "projects_storage", a_links - b_links, b_links - a_links, None)
    return out


def _put(out, facet, added, removed, changed):
    entry = {}
    if added:
        entry["added"] = added
    if removed:
        entry["removed"] = removed
    if changed:
        entry["changed"] = changed
    if entry:
        out[facet] = entry


# --------------------------------------------------------------------------
# audit lines
# --------------------------------------------------------------------------


@contextmanager
def capture_metrics_lines(prefixes=AUDIT_PREFIXES):
    """Yield a list that fills with the ``metricsLogger`` messages starting
    with one of ``prefixes`` while the block runs. Uses the logger by name so
    this module imports without the app; the level is the app's (set by
    ``api_logger``'s ``logging.ini`` once the app is imported)."""
    lines = []

    class _Capture(logging.Handler):
        def emit(self, record):
            message = record.getMessage()
            if message.startswith(prefixes):
                lines.append(message)

    logger = logging.getLogger(METRICS_LOGGER_NAME)
    handler = _Capture(level=logging.DEBUG)
    logger.addHandler(handler)
    try:
        yield lines
    finally:
        logger.removeHandler(handler)


# --------------------------------------------------------------------------
# observation
# --------------------------------------------------------------------------


@dataclass
class Observation:
    status: int
    body_bytes: bytes
    md5: str
    state_diff: dict
    metrics_lines: list
    # uuids of storage rows this request BORE (in the after-snapshot, not the
    # before): the only uuids the mask replaces with NEW_UUID. A row a
    # previous step created is not a stamp of this request; a case that must
    # mask one anyway extends the set via ``with_facets(born_uuids=...)``.
    born_uuids: frozenset = field(default_factory=frozenset)

    def with_facets(self, **changes):
        """A copy with some facets replaced (tests build a fake 'port' with it)."""
        return replace(self, **changes)


def _status_and_bytes(resp):
    """Accept a Flask response, an httpx response or a ``(status, bytes)``."""
    if isinstance(resp, tuple):
        return int(resp[0]), bytes(resp[1])
    if hasattr(resp, "get_data"):
        return resp.status_code, resp.get_data()
    return resp.status_code, resp.content


def observe(db, fn, flask_app=None, prefixes=AUDIT_PREFIXES):
    """Snapshot, run ``fn()`` (one request through either client), capture the
    audit lines it wrote, snapshot again. ``fn`` may return a Flask response,
    an httpx response or ``(status, body_bytes)``."""
    before = snapshot_storage_state(db, flask_app)
    with capture_metrics_lines(prefixes) as lines:
        resp = fn()
    after = snapshot_storage_state(db, flask_app)
    status, body = _status_and_bytes(resp)
    return Observation(
        status=status,
        body_bytes=body,
        md5=hashlib.md5(body).hexdigest(),
        state_diff=diff_state(before, after),
        metrics_lines=list(lines),
        born_uuids=frozenset(after["storage"]) - frozenset(before["storage"]),
    )


# --------------------------------------------------------------------------
# masking + comparison
# --------------------------------------------------------------------------


def _mask_uuid(value, born_uuids):
    return NEW_UUID if value in born_uuids else value


def _mask_text(text, born_uuids):
    return _UUID4_RE.sub(lambda m: _mask_uuid(m.group(0), born_uuids), text)


def mask_state_diff(diff, born_uuids):
    """The diff with server stamps removed: ``STAMP_COLUMNS`` dropped from
    every row, the uuids in ``born_uuids`` replaced by NEW_UUID and their
    rows' ``created`` by NEW_CREATED, and ``storage_sites`` ids dropped so
    only the ordered site names remain. An entry with nothing left to say
    once masked drops out: a changed row whose only moved column was a
    stamp, a changed site list that is the same names in the same order
    under new ids (what ``restore_storage_world`` leaves behind) -- so an
    untouched or restored world masks to ``{}``.

    ``modified`` is dropped by PRESENCE, never compared. Its presence cannot
    be pinned against legacy: ``TimestampMixin.modified``'s ``onupdate`` is
    an import-time constant (``database/models/mixins.py:22``), so legacy
    moves the column on the process's first UPDATE of a row and never again
    -- the same PATCH diffs with ``modified`` on one run and without it on
    the next. 17e-4 adds a port-only pin that ``modified`` moved."""
    out = {}
    rows = diff.get("storage", {})
    added = {
        _mask_uuid(k, born_uuids): _mask_row(k, v, born_uuids)
        for k, v in rows.get("added", {}).items()
    }
    removed = {
        _mask_uuid(k, born_uuids): _mask_row(k, v, born_uuids)
        for k, v in rows.get("removed", {}).items()
    }
    changed = {}
    for k, cols in rows.get("changed", {}).items():
        kept = {
            c: (b, a)
            for c, (b, a) in _mask_row(k, cols, born_uuids).items()
            if b != a
        }
        if kept:
            changed[_mask_uuid(k, born_uuids)] = kept
    _put(out, "storage", added, removed, changed)

    sites = diff.get("storage_sites", {})
    added = {
        _mask_uuid(k, born_uuids): _site_names(v)
        for k, v in sites.get("added", {}).items()
    }
    removed = {
        _mask_uuid(k, born_uuids): _site_names(v)
        for k, v in sites.get("removed", {}).items()
    }
    changed = {}
    for k, (b, a) in sites.get("changed", {}).items():
        b_names, a_names = _site_names(b), _site_names(a)
        if b_names != a_names:
            changed[_mask_uuid(k, born_uuids)] = (b_names, a_names)
    _put(out, "storage_sites", added, removed, changed)

    links = diff.get("projects_storage", {})
    added = {(p, _mask_uuid(s, born_uuids)) for p, s in links.get("added", set())}
    removed = {(p, _mask_uuid(s, born_uuids)) for p, s in links.get("removed", set())}
    _put(out, "projects_storage", added, removed, None)
    return out


def _mask_row(uuid, columns, born_uuids):
    """``columns`` (``{col: value}`` or ``{col: (before, after)}``) without
    STAMP_COLUMNS; ``created`` masked when ``uuid`` is a row the request
    bore, kept as-is on every other row."""
    out = {c: v for c, v in columns.items() if c not in STAMP_COLUMNS}
    if uuid in born_uuids and "created" in out:
        value = out["created"]
        out["created"] = (
            (NEW_CREATED, NEW_CREATED) if isinstance(value, tuple) else NEW_CREATED
        )
    return out


def _site_names(pairs):
    return [site for _id, site in pairs]


def mask_metrics_lines(lines, born_uuids):
    return [_mask_text(line, born_uuids) for line in lines]


def mask_body(body_bytes, born_uuids):
    """Body bytes with request-born uuids replaced and the DIGITS of
    ``created_on`` masked -- the digits only, so the rendering (space vs
    ``T``, microseconds, ``+00:00`` vs ``Z``) is still compared."""
    text = body_bytes.decode("utf-8", "replace")
    text = _CREATED_ON_RE.sub(
        lambda m: '"created_on": "%s"' % _DIGIT_RE.sub("N", m.group(1)), text
    )
    return _mask_text(text, born_uuids).encode("utf-8")


def masked_md5(obs):
    return hashlib.md5(mask_body(obs.body_bytes, obs.born_uuids)).hexdigest()


def compare_observations(legacy, port):
    """Names of the facets on which ``port`` differs from ``legacy`` after the
    masked-stamp rule: a subset of ``["status", "body", "state_diff",
    "metrics_lines"]``, each with a short detail. Empty means parity.

    ``body`` compares the masked md5 (see ``mask_body``). ``state_diff`` and
    ``metrics_lines`` compare the masked forms; the raw forms stay on the
    observations for the case table to print side by side.
    """
    names = []
    if legacy.status != port.status:
        names.append("status: legacy {0} port {1}".format(legacy.status, port.status))
    if masked_md5(legacy) != masked_md5(port):
        names.append(
            "body: masked md5 differs ({0} vs {1})".format(legacy.md5, port.md5)
        )
    l_diff = mask_state_diff(legacy.state_diff, legacy.born_uuids)
    p_diff = mask_state_diff(port.state_diff, port.born_uuids)
    if l_diff != p_diff:
        names.append("state_diff: legacy {0!r} port {1!r}".format(l_diff, p_diff))
    l_lines = mask_metrics_lines(legacy.metrics_lines, legacy.born_uuids)
    p_lines = mask_metrics_lines(port.metrics_lines, port.born_uuids)
    if l_lines != p_lines:
        names.append("metrics_lines: legacy {0!r} port {1!r}".format(l_lines, p_lines))
    return names


def facet_names(differences):
    """``["status", "state_diff"]`` from ``compare_observations`` output."""
    return [d.split(":", 1)[0] for d in differences]
