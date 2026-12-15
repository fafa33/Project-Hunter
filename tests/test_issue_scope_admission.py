from pathlib import Path

from hunter_issue_scope_admission import eligible


def test_scope_admission_accepts_canonical_complete_scope():
    from test_issue_agent_trigger import _event

    assert eligible(_event())


def test_scope_admission_rejects_marker_fragments_and_malformed_blocks():
    from test_issue_agent_trigger import _event

    for body in (
        "<!-- hunter-task-scope-v1",
        "<!-- hunter-task-scope-v1\n{}",
        "<!-- hunter-task-scope-v1\n{}\n-->",
        "",
    ):
        event = _event()
        event["issue"]["body"] = body
        assert not eligible(event)


def test_privileged_authorize_requires_unprivileged_scope_gate():
    workflow = Path(".github/workflows/hunter-issue-agent-trigger.yml").read_text()
    assert "needs: scope-admission" in workflow
    assert "needs.scope-admission.outputs.eligible == 'true'" in workflow
    assert "environment: hunter-issue-agent-control" in workflow


def test_scope_admission_reuses_the_exact_ledger_wire_rules():
    import json

    from test_issue_agent_trigger import _event

    event = _event()
    open_tag, end_tag = "<!-- hunter-task-scope-v1\n", "\n-->"
    body = event["issue"]["body"]
    start = body.index(open_tag) + len(open_tag)
    end = body.index(end_tag, start)
    scope = json.loads(body[start:end])
    assert eligible(event)
    for invalid in (
        {"branch_pattern": "issue-520-" + "[0-9a-f]" * 16},
        {"base_ref": "not-main"},
        {"allowed_paths": ["docs/../other.md"]},
        {"allowed_paths": ["docs/test.md", "docs/test.md"]},
    ):
        event["issue"]["body"] = body[:start] + json.dumps({**scope, **invalid}) + body[end:]
        assert not eligible(event), invalid
