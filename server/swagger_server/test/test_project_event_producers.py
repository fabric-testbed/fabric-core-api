"""DB-free tests for step 10c: project/personnel mutations stage domain
events (emit_project_email_event) in the mutation transaction instead of
sending SMTP inline from the request thread.

The producer files (projects_utils.py / projects_controller.py) instantiate
the COmanage client at import, so their wiring is pinned by AST -- the same
pattern as the 9a/9b controller pins. The helper itself lives on the lean
events_utils path and is exercised directly. End-to-end emit -> dispatch ->
rendered/suppressed outbox rows against real Postgres is proven by
test_project_events_live.py.
"""

import ast
from pathlib import Path
from types import SimpleNamespace

from swagger_server.response_code import email_utils, events_utils

_RESPONSE_CODE = Path(__file__).resolve().parents[1] / "response_code"
_DB_UTILS = Path(__file__).resolve().parents[1] / "database" / "utils"

# (file, event_type, emits_as_service_account) -- one row per legacy send site
_EXPECTED_EMITS = [
    # step 12d: create_fabric_project_from_api was removed (dead since the
    # 12b saga); its project_create / project_add_lead emits live in
    # project_create_saga.py, covered by test_project_create_saga*.py.
    # (add_project_personnel's GUARDED project_add_lead emit remains.)
    ("projects_utils.py", "project_add_lead", True),
    ("projects_utils.py", "project_add_creator", False),
    ("projects_utils.py", "project_add_member", False),
    ("projects_utils.py", "project_add_owner", False),
    ("projects_utils.py", "project_remove_creator", False),
    ("projects_utils.py", "project_remove_member", False),
    ("projects_utils.py", "project_remove_owner", False),
    ("projects_utils.py", "project_add_tokenholder", False),
    ("projects_utils.py", "project_remove_tokenholder", False),
    # step 12d: the retire and lead-change emits moved into the
    # project_mutations saga steps (their commits are owned by the saga
    # runner and covered by test_project_mutations.py); projects_controller
    # no longer emits directly.
]


# ---------------------------------------------------------------------------
# emit_project_email_event: payload contract, byte-parity, never commits
# ---------------------------------------------------------------------------


def _fab_project():
    return SimpleNamespace(uuid="prj-uuid", name="My Project")


def _person(uuid, display_name, email):
    return SimpleNamespace(uuid=uuid, display_name=display_name, preferred_email=email)


def test_helper_stages_event_for_actor_without_commit():
    added = []
    session = SimpleNamespace(add=added.append)  # no commit attribute AT ALL

    event = events_utils.emit_project_email_event(
        event_type="project_add_member",
        fab_project=_fab_project(),
        recipient=_person("member-uuid", "Member Person", "member@test"),
        actor=_person("actor-uuid", "Actor Person", "actor@test"),
        session=session,
    )

    assert added == [event]
    assert event.event_type == "project_add_member"
    assert event.subject_type == "projects"
    assert event.subject_uuid == "prj-uuid"
    assert event.actor_uuid == "actor-uuid"
    # single-shot request mutations carry NO idempotency key: a replayed emit
    # must surface as a duplicate event, not be silently swallowed
    assert event.idempotency_key is None

    email = event.payload_json["email"]
    assert email["template_key"] == "project_add_member"
    assert email["recipients"] == [
        {"email": "member@test", "people_uuid": "member-uuid"}
    ]
    # project mail is promotional: gated on receive_promotional_email at
    # dispatch (confirmed decision 3)
    assert email["promotional"] is True
    assert "dedupe_key" not in email
    # context strings byte-match the legacy send_fabric_email lookups
    assert email["context"]["project_info"] == "My Project (prj-uuid)"
    assert email["context"]["people_info"] == "Actor Person (actor-uuid)"
    assert "sshkey_info" not in email["context"]


def test_helper_renders_service_account_when_no_actor(monkeypatch):
    monkeypatch.setenv("SERVICE_ACCOUNT_UUID", "svc-uuid")
    session = SimpleNamespace(add=lambda event: None)

    event = events_utils.emit_project_email_event(
        event_type="project_create",
        fab_project=_fab_project(),
        recipient=_person("creator-uuid", "Creator Person", "creator@test"),
        session=session,
    )

    assert event.actor_uuid == "svc-uuid"
    context = event.payload_json["email"]["context"]
    assert context["people_info"] == "FABRIC Service Account (svc-uuid)"


def test_helper_context_renders_byte_identical_to_legacy_wrapper():
    # the legacy wrapper did EMAIL_TEMPLATES[t]['subject'/'body'].format(
    #   project_info, people_info, sshkey_info) -- prove the helper's context
    # fed through the same template yields the exact legacy strings
    session = SimpleNamespace(add=lambda event: None)
    event = events_utils.emit_project_email_event(
        event_type="project_add_member",
        fab_project=_fab_project(),
        recipient=_person("member-uuid", "Member Person", "member@test"),
        actor=_person("actor-uuid", "Actor Person", "actor@test"),
        session=session,
    )
    context = event.payload_json["email"]["context"]
    template = email_utils.EMAIL_TEMPLATES["project_add_member"]
    slots = (
        context["project_info"],
        context["people_info"],
        context.get("sshkey_info"),
    )
    assert template["subject"].format(*slots) == (
        "[FABRIC] Project Add Member - My Project (prj-uuid)"
    )
    assert template["body"].format(*slots) == (
        "Actor Person (actor-uuid) has added you as a member of project: "
        "My Project (prj-uuid)"
    )


# ---------------------------------------------------------------------------
# AST wiring pins: every legacy send site now emits, atomically with commit
# ---------------------------------------------------------------------------


def _parse(name):
    return ast.parse((_RESPONSE_CODE / name).read_text())


def _emit_calls(tree):
    """Yield every emit_project_email_event Call node."""
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and ast.unparse(node.func) == (
            "emit_project_email_event"
        ):
            yield node


def _keyword(call, name):
    for kw in call.keywords:
        if kw.arg == name:
            return kw
    return None


def _is_emit(stmt):
    return (
        isinstance(stmt, ast.Expr)
        and isinstance(stmt.value, ast.Call)
        and ast.unparse(stmt.value.func) == "emit_project_email_event"
    )


def _is_commit(stmt):
    return (
        isinstance(stmt, ast.Expr)
        and isinstance(stmt.value, ast.Call)
        and ast.unparse(stmt.value.func) == "db.session.commit"
    )


def _emit_event_type(stmt):
    event_type = _keyword(stmt.value, "event_type")
    return event_type.value.value


def test_send_fabric_email_is_retired_from_request_path():
    for filename in ("projects_utils.py", "projects_controller.py"):
        source = (_RESPONSE_CODE / filename).read_text()
        assert "send_fabric_email" not in source, (
            "retired inline sender reappeared in {0}".format(filename)
        )
        assert "email_utils" not in source, (
            "{0} must not import email_utils (seed catalog only)".format(filename)
        )


def test_every_legacy_send_site_emits_the_matching_event():
    for filename in ("projects_utils.py", "projects_controller.py"):
        tree = _parse(filename)
        found = []
        for call in _emit_calls(tree):
            event_type = _keyword(call, "event_type")
            assert event_type is not None and isinstance(
                event_type.value, ast.Constant
            ), "{0}: emit_project_email_event needs a literal event_type".format(
                filename
            )
            # every emit names project + recipient explicitly
            assert _keyword(call, "fab_project") is not None
            assert _keyword(call, "recipient") is not None
            as_service_account = _keyword(call, "actor") is None
            found.append((filename, event_type.value.value, as_service_account))
        expected = [row for row in _EXPECTED_EMITS if row[0] == filename]
        assert sorted(found) == sorted(expected), (
            "{0}: emit sites drifted from the 13-site legacy send inventory".format(
                filename
            )
        )


def test_every_emit_is_immediately_followed_by_its_commit():
    # the atomicity contract: an emitted event MUST ride the very next
    # db.session.commit() (chains of consecutive emits share one commit,
    # e.g. remove_lead + add_lead; a guarded emit can also share the next
    # commit when the whole if-body is just emit statements)
    def _emit_group_count(stmt):
        if _is_emit(stmt):
            return 1
        if isinstance(stmt, ast.If):
            child_statements = list(stmt.body) + list(stmt.orelse)
            child_counts = [_emit_group_count(child) for child in child_statements]
            if child_counts and all(child_counts):
                return sum(child_counts)
        return 0

    def _scan_statements(statements, filename):
        emits_checked = 0
        for index, stmt in enumerate(statements):
            group_count = _emit_group_count(stmt)
            if group_count:
                emits_checked += group_count
                follower = statements[index + 1 : index + 2]
                assert follower and (
                    _emit_group_count(follower[0]) or _is_commit(follower[0])
                ), (
                    "{0}: emit at line {1} is not followed by db.session.commit()".format(
                        filename, stmt.lineno
                    )
                )
                continue
            for block in ("body", "orelse", "finalbody"):
                child = getattr(stmt, block, None)
                if isinstance(child, list):
                    emits_checked += _scan_statements(child, filename)
        return emits_checked

    for filename in ("projects_utils.py", "projects_controller.py"):
        tree = _parse(filename)
        emits_checked = _scan_statements(tree.body, filename)
        assert emits_checked == len(
            [row for row in _EXPECTED_EMITS if row[0] == filename]
        )

# The create-flow structural pin retired in 12d: the legacy create function
# was removed; the saga equivalents are pinned in test_project_create_saga.py.


def test_every_emitted_event_type_has_a_seeded_template():
    # emit event_types double as template keys; each must be seeded either
    # from the legacy EMAIL_TEMPLATES dict or init_email_templates'
    # MISSING_LEGACY_TEMPLATES (the never-sent creator notifications)
    seed_tree = ast.parse((_DB_UTILS / "init_email_templates.py").read_text())
    missing_legacy = set()
    for node in ast.walk(seed_tree):
        if (
            isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
            and node.targets[0].id == "MISSING_LEGACY_TEMPLATES"
        ):
            missing_legacy = {key.value for key in node.value.keys}
    assert missing_legacy == {"project_add_creator", "project_remove_creator"}

    seeded = set(email_utils.EMAIL_TEMPLATES) | missing_legacy
    emitted = {event_type for _, event_type, _ in _EXPECTED_EMITS}
    assert emitted <= seeded, "unseeded template keys: {0}".format(emitted - seeded)
