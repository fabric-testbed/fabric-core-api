"""DB-free tests for the step 10d /admin/email response-code controller and
the 10a dispatch render-guard it depends on.

Real mapped models are never instantiated here (configuring one SQLAlchemy
mapper configures them all and dies on unimported models); fakes stand in,
per the step-9c test-infra rule.
"""

import ast
import os

from types import SimpleNamespace

from swagger_server.database.models.events import EnumEmailOutboxStatus
from swagger_server.response_code import admin_email_controller as admin_email
from swagger_server.response_code import email_outbox_utils

_THIS_DIR = os.path.dirname(os.path.abspath(__file__))
_ADMIN_EMAIL_PATH = os.path.join(
    os.path.dirname(_THIS_DIR), "response_code", "admin_email_controller.py"
)


def _fake_template(
    subject="subject {0}", body_text="body {1}", enabled=True, key="project_create"
):
    return SimpleNamespace(
        subject=subject, body_text=body_text, enabled=enabled, key=key
    )


def _row_values(template, promotional=False):
    event = SimpleNamespace(id=7)
    email = {
        "template_key": getattr(template, "key", "project_create"),
        "context": {
            "project_info": "Proj (p-uuid)",
            "people_info": "Person (u-uuid)",
            "sshkey_info": "key (k-uuid)",
        },
        "dedupe_key": None,
        "promotional": promotional,
    }
    recipient = {"email": "person@example.com", "people_uuid": None}
    return email_outbox_utils._outbox_row_values(event, email, recipient, template)


# ---------------------------------------------------------------------------
# 10a dispatch render-guard (defense in depth behind the PATCH validation)
# ---------------------------------------------------------------------------


def test_render_error_suppresses_row_instead_of_raising():
    values = _row_values(_fake_template(subject="bad {3}"))

    assert values["status"] == EnumEmailOutboxStatus.suppressed
    assert values["error_json"]["reason"] == "template render error"
    assert values["error_json"]["template_key"] == "project_create"
    assert values["rendered_subject"] is None
    assert values["rendered_body"] is None


def test_unbalanced_brace_template_suppresses_row():
    values = _row_values(_fake_template(body_text="dangling {"))

    assert values["status"] == EnumEmailOutboxStatus.suppressed
    assert values["error_json"]["reason"] == "template render error"


def test_good_template_still_renders_pending():
    values = _row_values(_fake_template())

    assert values["status"] == EnumEmailOutboxStatus.pending
    assert values["rendered_subject"] == "subject Proj (p-uuid)"
    assert values["rendered_body"] == "body Person (u-uuid)"
    assert values["error_json"] is None


def test_disabled_template_suppression_still_renders_content():
    values = _row_values(_fake_template(enabled=False))

    assert values["status"] == EnumEmailOutboxStatus.suppressed
    assert values["error_json"]["reason"] == "template disabled"
    # rendered content is kept for operator observability (resume remains
    # admin-suppressions-only, so this row is visible but not deliverable)
    assert values["rendered_subject"] == "subject Proj (p-uuid)"


# ---------------------------------------------------------------------------
# Admin controller helpers
# ---------------------------------------------------------------------------


def test_render_candidate_uses_positional_slot_convention():
    rendered_subject, rendered_body = admin_email._render_candidate(
        "s {0}|{1}|{2}",
        "b {2}",
        {
            "project_info": "P",
            "people_info": "U",
            "sshkey_info": "K",
        },
    )

    assert rendered_subject == "s P|U|K"
    assert rendered_body == "b K"


def test_preview_context_defaults_and_overlay():
    defaults = admin_email._preview_context(None)
    assert set(defaults) == {"project_info", "people_info", "sshkey_info"}
    assert all(defaults.values())

    body = SimpleNamespace(
        project_info="My Project (x)", people_info=None, sshkey_info=None
    )
    overlaid = admin_email._preview_context(body)
    assert overlaid["project_info"] == "My Project (x)"
    assert overlaid["people_info"] == defaults["people_info"]
    assert overlaid["sshkey_info"] == defaults["sshkey_info"]


def test_page_base_urlencodes_filter_values(monkeypatch):
    monkeypatch.setattr(admin_email, "_SERVER_URL", "")
    base = admin_email._page_base(
        "/admin/email/outbox",
        {
            "status": "failed",
            "event_type": "project create",
            "recipient_email": "alice+tag@example.com",
        },
    )

    assert base == (
        "/admin/email/outbox?status=failed&event_type=project+create&"
        "recipient_email=alice%2Btag%40example.com&"
    )


def test_resume_policy_allows_only_admin_suppressed_rendered_rows():
    admin_suppressed = SimpleNamespace(
        uuid="admin-row",
        rendered_subject="subject",
        rendered_body="body",
        recipient_email="person@example.com",
        error_json={"reason": "suppressed by administrator"},
    )
    assert admin_email._resume_block_details(admin_suppressed) is None

    opt_out = SimpleNamespace(
        uuid="opt-out-row",
        rendered_subject="subject",
        rendered_body="body",
        recipient_email="person@example.com",
        error_json={"reason": "recipient opted out (receive_promotional_email)"},
    )
    assert "only rows suppressed by an administrator" in admin_email._resume_block_details(opt_out)

    unrendered = SimpleNamespace(
        uuid="unrendered-row",
        rendered_subject=None,
        rendered_body=None,
        recipient_email="person@example.com",
        error_json={"reason": "template missing"},
    )
    assert "before rendering" in admin_email._resume_block_details(unrendered)


def test_transition_sources_are_pinned():
    """Regression pin: which CURRENT statuses each admin action may claim."""
    assert admin_email._TRANSITION_SOURCES == {
        "retry": (EnumEmailOutboxStatus.failed, EnumEmailOutboxStatus.dead),
        "suppress": (EnumEmailOutboxStatus.pending, EnumEmailOutboxStatus.failed),
        "resume": (EnumEmailOutboxStatus.suppressed,),
    }


# ---------------------------------------------------------------------------
# AST pins (locking rule + validate-before-commit ordering)
# ---------------------------------------------------------------------------


def _module_ast():
    with open(_ADMIN_EMAIL_PATH) as fh:
        return ast.parse(fh.read())


def _function(tree, name):
    for node in ast.walk(tree):
        if (
            isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name == name
        ):
            return node
    raise AssertionError("function {0} not found".format(name))


def test_claim_uses_nonblocking_skip_locked():
    """Request paths never block on background work (step-9 locking rule):
    the guarded claim must be FOR UPDATE SKIP LOCKED, not a blocking lock."""
    claim = _function(_module_ast(), "_claim_outbox_row")
    skip_locked_calls = [
        node
        for node in ast.walk(claim)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "with_for_update"
    ]
    assert len(skip_locked_calls) == 1
    (call,) = skip_locked_calls
    assert any(
        kw.arg == "skip_locked"
        and isinstance(kw.value, ast.Constant)
        and kw.value.value is True
        for kw in call.keywords
    )


def _call_names_in_order(func_node):
    names = []
    for node in ast.walk(func_node):
        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Attribute):
                names.append((node.func.attr, node.lineno))
            elif isinstance(node.func, ast.Name):
                names.append((node.func.id, node.lineno))
    return sorted(names, key=lambda pair: pair[1])


def test_patch_render_validates_before_commit():
    """A template edit must prove it renders BEFORE the commit persists it;
    the dispatch-side guard is only defense in depth."""
    patch = _function(_module_ast(), "admin_email_templates_key_patch")
    calls = _call_names_in_order(patch)
    render_line = min(line for name, line in calls if name == "_render_candidate")
    commit_line = min(line for name, line in calls if name == "commit")
    assert render_line < commit_line


def test_patch_claims_template_row_for_update():
    """Concurrent template edits must serialize so content version increments
    cannot collapse multiple commits into one version bump."""
    patch = _function(_module_ast(), "admin_email_templates_key_patch")
    lock_calls = [
        node
        for node in ast.walk(patch)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "with_for_update"
    ]
    assert len(lock_calls) == 1


def test_mutating_handlers_claim_through_the_guard():
    """retry/suppress/resume all pass through _claim_outbox_row with their
    own action key; no handler mutates a row it did not claim."""
    tree = _module_ast()
    for handler, action in [
        ("admin_email_outbox_uuid_retry_post", "retry"),
        ("admin_email_outbox_uuid_suppress_post", "suppress"),
        ("admin_email_outbox_uuid_resume_post", "resume"),
    ]:
        func = _function(tree, handler)
        claim_calls = [
            node
            for node in ast.walk(func)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "_claim_outbox_row"
        ]
        assert len(claim_calls) == 1, handler
        (call,) = claim_calls
        assert isinstance(call.args[1], ast.Constant) and call.args[1].value == action
