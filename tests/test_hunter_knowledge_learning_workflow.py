import json
import subprocess
from pathlib import Path

import pytest
from test_issue_agent_knowledge import (
    KEY,
    REVIEWERS,
    TRUST,
    ingest_with_receipt,
    knowledge,
    receipt_observation,
    recorded_by,
    state,
    trusted,
    write,
)
from test_issue_agent_knowledge import (
    store as store,
)

WORKFLOW_PATH = Path(".github/workflows/hunter-knowledge-learning.yml")
COLLECTOR = Path("scripts/hunter_collect_learning_observations.py").read_text()


def test_collector_does_not_invent_defect_classification():
    assert '"classification": None' in COLLECTOR
    assert '"claimed_family_id": None' in COLLECTOR


def test_learning_workflow_has_no_write_authority():
    text = WORKFLOW_PATH.read_text()
    assert "contents: read" in text
    assert "pull-requests: read" in text
    assert "contents: write" not in text
    assert "statuses: write" not in text
    assert "actions: write" not in text


def test_learning_workflow_executes_trusted_default_branch_engine():
    text = WORKFLOW_PATH.read_text()
    assert "github.event.repository.default_branch" in text
    assert "persist-credentials: false" in text


def test_collector_preserves_findings_from_older_heads_for_catch_up(monkeypatch):
    import sys

    sys.path.insert(0, str(Path("scripts").resolve()))
    import hunter_collect_learning_observations as collector

    head = "a" * 40
    base = "b" * 40
    payload = [
        {
            "id": 1,
            "commit_id": head,
            "user": {"login": "chatgpt-codex-connector[bot]"},
            "path": "x.py",
            "line": 7,
            "body": "finding",
        },
        {
            "id": 2,
            "commit_id": "c" * 40,
            "user": {"login": "chatgpt-codex-connector[bot]"},
            "path": "y.py",
            "line": 9,
            "body": "stale",
        },
    ]

    def fake(_repo, _token, _method, path):
        return payload if "/comments?" in path else []

    monkeypatch.setattr(collector.governance, "request_json", fake)
    result = collector.collect("fafa33/Project-Hunter", "token", 492, head, base)
    assert [item["event_id"] for item in result] == ["review-comment-1", "review-comment-2"]
    assert result[0]["event_id"] == "review-comment-1"
    assert result[0]["reviewed_head_sha"] == head
    assert result[0]["source_event_head_sha"] == head
    assert result[1]["source_event_head_sha"] == "c" * 40
    assert result[0]["classification"] is None


def test_learning_workflow_never_uses_pull_request_target():
    text = WORKFLOW_PATH.read_text()
    assert "pull_request_target:" not in text
    assert "pull_request_target:" not in text
    assert "pull_request:\n" not in text
    assert "pull_request_review:" not in text
    assert "schedule:" not in text
    assert "pull_request_review_comment:" in text
    assert "types: [created, edited, deleted]" in text
    assert "github.event.sender.id == github.event.repository.owner.id" in text


def test_bootstrap_never_executes_candidate_learning_code():
    assert "Detect trusted learning engine" in WORKFLOW_PATH.read_text()
    assert "available=false" in WORKFLOW_PATH.read_text()
    assert "if: steps.engine.outputs.available == 'true'" in WORKFLOW_PATH.read_text()
    assert "no candidate code will be executed" in WORKFLOW_PATH.read_text()


def test_learning_workflow_exposes_src_package():
    assert "PYTHONPATH: src" in WORKFLOW_PATH.read_text()


def test_collector_reads_top_level_reviews(monkeypatch):
    import sys

    sys.path.insert(0, str(Path("scripts").resolve()))
    import hunter_collect_learning_observations as collector

    head = "a" * 40
    base = "b" * 40

    def fake(_repo, _token, _method, path):
        if "/comments?" in path:
            return []
        if "/reviews?" in path:
            return [
                {
                    "id": 7,
                    "commit_id": head,
                    "user": {"login": "chatgpt-codex-connector[bot]"},
                    "body": "top level finding",
                    "state": "CHANGES_REQUESTED",
                }
            ]
        raise AssertionError(path)

    monkeypatch.setattr(collector.governance, "request_json", fake)
    result = collector.collect("fafa33/Project-Hunter", "token", 492, head, base)
    assert [item["event_id"] for item in result] == ["review-7"]


def test_learning_workflow_collects_optional_sonar_without_granting_write_authority():
    text = WORKFLOW_PATH.read_text(encoding="utf-8")
    assert "hunter_collect_sonar_observations.py" in text
    assert '--head "$HEAD_SHA"' in text
    assert '--base "$BASE_SHA"' in text
    assert "sonar-learning-observations.json" in text
    assert "pull_request_target" not in text
    assert "contents: write" not in text


def test_learning_workflow_renders_controlled_registry_candidate_without_write_authority():
    text = WORKFLOW_PATH.read_text(encoding="utf-8")
    assert "hunter_integrate_learning_ledger.py" in text
    assert "hunter-defect-registry-candidate.json" in text
    assert "contents: write" not in text
    assert "git commit" not in text
    assert "git push" not in text


def test_learning_workflow_bootstrap_gate_covers_the_canonicalization_cli():
    text = WORKFLOW_PATH.read_text(encoding="utf-8")
    detect_step = text.split("Detect trusted learning engine", 1)[1].split("Build exact-head", 1)[0]
    assert "scripts/hunter_canonicalize_learning.py" in detect_step


def test_learning_workflow_proves_materialization_automatically_and_only_as_dry_run():
    text = WORKFLOW_PATH.read_text(encoding="utf-8")
    # The one and only invocation of the CLI in this workflow must carry
    # --dry-run on the same line: this job has no contents: write permission
    # and must never attempt the real atomic registry write.
    assert (
        'python scripts/hunter_canonicalize_learning.py --pr "$PR_NUMBER" --head "$HEAD_SHA" '
        '--base "$BASE_SHA" --observations learning-observations.json --dry-run' in text
    )
    invocations = [line for line in text.splitlines() if "hunter_canonicalize_learning.py" in line and "python" in line]
    assert len(invocations) == 1
    assert all("--dry-run" in line for line in invocations)


def test_learning_workflow_materialization_proof_cannot_block_the_job():
    text = WORKFLOW_PATH.read_text(encoding="utf-8")
    step = text.split("Prove canonicalization materialization", 1)[1].split("Publish non-authoritative", 1)[0]
    assert "continue-on-error: true" in step


def test_learning_workflow_publishes_the_materialization_proof_log():
    text = WORKFLOW_PATH.read_text(encoding="utf-8")
    publish_step = text.split("Publish non-authoritative learning artifact", 1)[1]
    assert "hunter-canonicalization-dry-run.log" in publish_step


def test_automatic_canonicalization_uses_existing_local_git_push_without_token_write_authority():
    path = Path(".github/workflows/hunter-canonicalization-auto.yml")
    text = path.read_text(encoding="utf-8")
    assert "hunter_collect_learning_observations.py" in text
    assert "hunter_canonicalization_candidate_pr.py" in text
    assert "Detect trusted canonicalization engine" in text
    assert "candidate code will not be executed" in text
    assert "actions/setup-python@v6" in text
    assert "pip install --only-binary" in text
    assert "--no-binary cryptography" in text  # cryptography 50 has no Intel macOS wheel
    assert "steps.engine.outputs.available == 'true'" in text
    import yaml

    workflow = yaml.safe_load(text)
    assert workflow["permissions"] == {"contents": "read", "pull-requests": "read"}
    job = workflow["jobs"]["canonicalize"]
    assert job["runs-on"] == ["self-hosted", "macOS", "hunter-reviewer"]
    assert "permissions" not in job
    steps = job["steps"]
    identity = next(step["run"] for step in steps if "--json headRefOid,baseRefOid" in step.get("run", ""))
    assert 'read -r HEAD_SHA BASE_SHA <<< "$identity"' in identity
    assert '[[ "$HEAD_SHA" =~ ^[0-9a-f]{40}$ && "$BASE_SHA" =~ ^[0-9a-f]{40}$ ]]' in identity
    assert sum("gh pr view" in step.get("run", "") for step in steps) == 1
    assert "contents: read" in text
    assert "pull-requests: read" in text
    assert "contents: write" not in text
    assert "pull-requests: write" not in text
    # GitHub Actions does not support pull_request_review_thread as an `on:` event.
    # Declaring it invalidates the workflow before any job can be created.
    assert "pull_request_review_thread:" not in text
    assert "pull_request_review:" not in text
    assert "pull_request_review_comment:" not in text
    assert "workflow_dispatch:" in text
    assert "path: reviewed-pr" in text
    assert "HUNTER_REGRESSION_ROOT: ${{ github.workspace }}/reviewed-pr" in text
    reader = next(step for step in steps if step["name"] == "Plan canonical knowledge with read-only authority")
    assert reader["env"]["GH_TOKEN"] == "${{ github.token }}"
    assert reader["env"]["GIT_CONFIG_VALUE_0"] == ""
    assert reader["env"]["GIT_CONFIG_VALUE_3"] == "never"
    assert 'test "$(git remote get-url origin)" = "https://github.com/${REPOSITORY}"' in reader["run"]
    assert "--repo origin --read-only --handoff" in reader["run"]
    assert "GIT_CONFIG_KEY_4=protocol.https.allow" in reader["run"]
    assert all(
        step["with"]["persist-credentials"] is False
        for step in steps
        if step.get("uses", "").startswith("actions/checkout@")
    )
    for forbidden in ("git@github.com:", "core.hooksPath", "git push", "hunter_push.py", "gh pr create", "secrets."):
        assert forbidden not in text
    assert "hunter-canonicalization-handoff.json" in text
    assert "gh pr merge" not in text
    assert "refs/heads/main" not in text


def test_structured_owner_disposition_requires_replayable_evidence():
    import sys

    sys.path.insert(0, str(Path("scripts").resolve()))
    import hunter_collect_learning_observations as collector

    parsed = collector._structured_owner_disposition(
        "confirmed and fixed 0123456789abcdef0123456789abcdef01234567: "
        "One canonical invariant [family:DFF-008] "
        "[test:tests/test_hunter_knowledge_learning_workflow.py::test_collector_does_not_invent_defect_classification]"
    )
    assert parsed == (
        "confirmed",
        "One canonical invariant",
        "0123456789abcdef0123456789abcdef01234567",
        "DFF-008",
        ["tests/test_hunter_knowledge_learning_workflow.py::test_collector_does_not_invent_defect_classification"],
    )
    from hunter.automation import issue_agent_control as control
    from hunter.evidence_intelligence import knowledge_extraction_authority as extraction

    assert control.owner_test_selectors is extraction.owner_test_selectors
    prefix = "confirmed and fixed 0123456789abcdef0123456789abcdef01234567: Required [family:DFF-008] "
    excess = " ".join(f"[test:tests/test_a.py::test_{i}]" for i in range(65))
    assert extraction.structured_owner_disposition(prefix + excess) is None
    assert extraction.owner_test_selectors("[test:" + "a::" * 30_000) == ()


def test_collector_rejects_untrusted_reviewer_and_keeps_trusted_history(monkeypatch):
    import sys

    sys.path.insert(0, str(Path("scripts").resolve()))
    import hunter_collect_learning_observations as collector

    head, base = "a" * 40, "b" * 40
    payload = [
        {
            "id": 11,
            "commit_id": "c" * 40,
            "user": {"login": "chatgpt-codex-connector[bot]"},
            "path": "x.py",
            "line": 3,
            "body": "trusted",
        },
        {"id": 12, "commit_id": head, "user": {"login": "random-user"}, "path": "x.py", "line": 4, "body": "untrusted"},
    ]
    monkeypatch.setattr(collector, "_trusted_reviewer_logins", lambda: frozenset({"chatgpt-codex-connector"}))
    monkeypatch.setattr(
        collector.governance, "request_json", lambda _r, _t, _m, path: payload if "/comments?" in path else []
    )
    result = collector.collect("fafa33/Project-Hunter", "token", 530, head, base)
    assert [item["event_id"] for item in result] == ["review-comment-11", "review-comment-12"]
    assert result[0]["classification"] is None


def test_resolved_owner_disposition_becomes_replayable_confirmed_observation(monkeypatch):
    import sys

    sys.path.insert(0, str(Path("scripts").resolve()))
    import hunter_collect_learning_observations as collector

    head, base = "a" * 40, "b" * 40
    fix = "1" * 40
    test_ref = "tests/test_hunter_knowledge_learning_workflow.py::test_collector_does_not_invent_defect_classification"
    comments = [
        {
            "id": 21,
            "commit_id": "c" * 40,
            "user": {"login": "chatgpt-codex-connector[bot]"},
            "path": "scripts/x.py",
            "line": 8,
            "body": "real defect",
        },
        {
            "id": 22,
            "in_reply_to_id": 21,
            "user": {"login": "fafa33"},
            "body": f"confirmed and fixed {fix}: canonical invariant [family:DFF-008] [test:{test_ref}]",
        },
    ]
    monkeypatch.setattr(collector, "_trusted_reviewer_logins", lambda: frozenset({"chatgpt-codex-connector"}))
    monkeypatch.setattr(collector, "_review_threads", lambda *_args: {21: True})
    monkeypatch.setattr(
        collector.governance, "request_json", lambda _r, _t, _m, path: comments if "/comments?" in path else []
    )
    result = collector.collect("fafa33/Project-Hunter", "token", 530, head, base)
    assert len(result) == 1
    finding = result[0]
    assert finding["classification"] == "confirmed"
    assert finding["reviewed_head_sha"] == head
    assert finding["invariant"] == "canonical invariant"
    assert finding["fix_reference"] == fix
    assert finding["claimed_family_id"] == "DFF-008"
    assert finding["regression_evidence"] == [test_ref]


def test_unresolved_thread_cannot_be_falsely_canonicalized(monkeypatch):
    import sys

    sys.path.insert(0, str(Path("scripts").resolve()))
    import hunter_collect_learning_observations as collector

    head, base = "a" * 40, "b" * 40
    comments = [
        {
            "id": 31,
            "user": {"login": "chatgpt-codex-connector[bot]"},
            "path": "scripts/x.py",
            "line": 8,
            "body": "real defect",
        },
        {
            "id": 32,
            "in_reply_to_id": 31,
            "user": {"login": "fafa33"},
            "body": "confirmed and fixed "
            + "1" * 40
            + ": invariant [family:DFF-008] [test:tests/test_hunter_knowledge_learning_workflow.py::test_collector_does_not_invent_defect_classification]",
        },
    ]
    monkeypatch.setattr(collector, "_trusted_reviewer_logins", lambda: frozenset({"chatgpt-codex-connector"}))
    monkeypatch.setattr(collector, "_review_threads", lambda *_args: {31: False})
    monkeypatch.setattr(
        collector.governance, "request_json", lambda _r, _t, _m, path: comments if "/comments?" in path else []
    )
    result = collector.collect("fafa33/Project-Hunter", "token", 530, head, base)
    assert result[0]["classification"] is None
    assert result[0]["claimed_family_id"] is None


def test_resolved_confirmed_disposition_creates_a_receipt_obligation(monkeypatch):
    """ADR 0039 L11 (Issue #527): a resolved thread plus a confirmed owner disposition is the
    authoritative signal that a finding entered the receipt-required lifecycle -- independent of
    whether the full family/test tuple needed for deterministic DFF classification is present."""
    import sys

    sys.path.insert(0, str(Path("scripts").resolve()))
    import hunter_collect_learning_observations as collector

    head, base = "a" * 40, "b" * 40
    fix = "1" * 40
    test_ref = "tests/test_hunter_knowledge_learning_workflow.py::test_collector_does_not_invent_defect_classification"
    comments = [
        {
            "id": 41,
            "commit_id": "c" * 40,
            "user": {"login": "chatgpt-codex-connector[bot]"},
            "path": "scripts/x.py",
            "line": 8,
            "body": "real defect",
        },
        {
            "id": 42,
            "in_reply_to_id": 41,
            "user": {"login": "fafa33"},
            "body": f"confirmed and fixed {fix}: canonical invariant [family:DFF-008] [test:{test_ref}]",
        },
    ]
    monkeypatch.setattr(collector, "_trusted_reviewer_logins", lambda: frozenset({"chatgpt-codex-connector"}))
    monkeypatch.setattr(collector, "_review_threads", lambda *_args: {41: True})
    monkeypatch.setattr(
        collector.governance, "request_json", lambda _r, _t, _m, path: comments if "/comments?" in path else []
    )
    result = collector.collect("fafa33/Project-Hunter", "token", 530, head, base)
    finding = result[0]
    assert finding["obligation"] is True
    assert finding["receipt_eligible"] is True
    assert finding["receipt_invariant"] == "canonical invariant"
    assert finding["receipt_fix_reference"] == fix
    assert finding["receipt_affected_path"] == "scripts/x.py"
    assert finding["receipt_regression_evidence"] == [test_ref]
    assert finding["receipt_family_id"] == "DFF-008"


def test_an_unresolved_thread_is_receipt_eligible_but_creates_no_obligation_yet(monkeypatch):
    """The mandated lifecycle writes the receipt *before* the thread is resolved, so receipt
    eligibility must not wait on thread resolution -- but the obligation Merge Readiness enforces
    (the thread was already closed out without ever producing a receipt) cannot exist yet either."""
    import sys

    sys.path.insert(0, str(Path("scripts").resolve()))
    import hunter_collect_learning_observations as collector

    head, base = "a" * 40, "b" * 40
    fix = "1" * 40
    test_ref = "tests/test_hunter_knowledge_learning_workflow.py::test_collector_does_not_invent_defect_classification"
    comments = [
        {
            "id": 51,
            "commit_id": "c" * 40,
            "user": {"login": "chatgpt-codex-connector[bot]"},
            "path": "scripts/x.py",
            "line": 8,
            "body": "real defect",
        },
        {
            "id": 52,
            "in_reply_to_id": 51,
            "user": {"login": "fafa33"},
            "body": f"confirmed and fixed {fix}: canonical invariant [family:DFF-008] [test:{test_ref}]",
        },
    ]
    monkeypatch.setattr(collector, "_trusted_reviewer_logins", lambda: frozenset({"chatgpt-codex-connector"}))
    monkeypatch.setattr(collector, "_review_threads", lambda *_args: {51: False})
    monkeypatch.setattr(
        collector.governance, "request_json", lambda _r, _t, _m, path: comments if "/comments?" in path else []
    )
    result = collector.collect("fafa33/Project-Hunter", "token", 530, head, base)
    finding = result[0]
    assert finding["obligation"] is False
    assert finding["receipt_eligible"] is True
    assert finding["receipt_fix_reference"] == fix


def test_a_resolved_false_positive_disposition_creates_no_obligation_and_no_receipt(monkeypatch):
    import sys

    sys.path.insert(0, str(Path("scripts").resolve()))
    import hunter_collect_learning_observations as collector

    head, base = "a" * 40, "b" * 40
    comments = [
        {
            "id": 61,
            "commit_id": "c" * 40,
            "user": {"login": "chatgpt-codex-connector[bot]"},
            "path": "scripts/x.py",
            "line": 8,
            "body": "claimed defect",
        },
        {
            "id": 62,
            "in_reply_to_id": 61,
            "user": {"login": "fafa33"},
            "body": "false positive: the guard already handles this case",
        },
    ]
    monkeypatch.setattr(collector, "_trusted_reviewer_logins", lambda: frozenset({"chatgpt-codex-connector"}))
    monkeypatch.setattr(collector, "_review_threads", lambda *_args: {61: True})
    monkeypatch.setattr(
        collector.governance, "request_json", lambda _r, _t, _m, path: comments if "/comments?" in path else []
    )
    result = collector.collect("fafa33/Project-Hunter", "token", 530, head, base)
    finding = result[0]
    assert finding["classification"] == "false-positive"
    assert finding["obligation"] is False
    assert finding["receipt_eligible"] is False


def test_a_confirmed_disposition_without_a_correction_commit_is_not_receipt_eligible(monkeypatch):
    """A confirmed-but-undocumented disposition cannot deterministically mint a receipt: the fast
    path never fabricates a correction commit, so the obligation stays unsatisfiable until the
    owner (or a follow-up reply) supplies the structured evidence."""
    import sys

    sys.path.insert(0, str(Path("scripts").resolve()))
    import hunter_collect_learning_observations as collector

    head, base = "a" * 40, "b" * 40
    comments = [
        {
            "id": 71,
            "commit_id": "c" * 40,
            "user": {"login": "chatgpt-codex-connector[bot]"},
            "path": "scripts/x.py",
            "line": 8,
            "body": "real defect",
        },
        {
            "id": 72,
            "in_reply_to_id": 71,
            "user": {"login": "fafa33"},
            "body": "confirmed, will fix shortly",
        },
    ]
    monkeypatch.setattr(collector, "_trusted_reviewer_logins", lambda: frozenset({"chatgpt-codex-connector"}))
    monkeypatch.setattr(collector, "_review_threads", lambda *_args: {71: True})
    monkeypatch.setattr(
        collector.governance, "request_json", lambda _r, _t, _m, path: comments if "/comments?" in path else []
    )
    result = collector.collect("fafa33/Project-Hunter", "token", 530, head, base)
    finding = result[0]
    assert finding["obligation"] is True  # the owner confirmed it; the thread is resolved
    assert finding["receipt_eligible"] is False  # but no correction commit exists to mint a receipt from


def _confirmed_disposition_observation(fix: str, monkeypatch, resolved: bool = True):
    import sys

    sys.path.insert(0, str(Path("scripts").resolve()))
    import hunter_collect_learning_observations as collector

    head, base = "a" * 40, "b" * 40
    test_ref = "tests/test_hunter_knowledge_learning_workflow.py::test_collector_does_not_invent_defect_classification"
    comments = [
        {
            "id": 81,
            "commit_id": "c" * 40,
            "user": {"login": "chatgpt-codex-connector[bot]"},
            "path": "scripts/x.py",
            "line": 8,
            "body": "real defect",
        },
        {
            "id": 82,
            "in_reply_to_id": 81,
            "user": {"login": "fafa33"},
            "body": f"confirmed and fixed {fix}: canonical invariant [family:DFF-008] [test:{test_ref}]",
        },
    ]
    monkeypatch.setattr(collector, "_trusted_reviewer_logins", lambda: frozenset({"chatgpt-codex-connector"}))
    monkeypatch.setattr(collector, "_review_threads", lambda *_args: {81: resolved})
    monkeypatch.setattr(
        collector.governance, "request_json", lambda _r, _t, _m, path: comments if "/comments?" in path else []
    )
    result = collector.collect("fafa33/Project-Hunter", "token", 530, head, base)
    return result[0]


@pytest.mark.parametrize("length", [7, 10, 39])
def test_an_abbreviated_correction_sha_is_not_receipt_eligible(monkeypatch, length):
    """Copilot F2 (PR #737): split_owner_disposition accepts a 7-39 character abbreviated SHA, but
    the knowledge_receipt schema requires a full SHA40 -- the collector must not mark an abbreviated
    reference as receipt-eligible, since receipt_writes would otherwise build a schema-invalid write."""
    finding = _confirmed_disposition_observation("1" * length, monkeypatch)
    assert finding["obligation"] is True  # thread resolved, owner confirmed: the obligation still exists
    assert finding["receipt_eligible"] is False  # but the abbreviated SHA can never mint a valid receipt


def test_a_full_sha40_correction_commit_is_receipt_eligible(monkeypatch):
    finding = _confirmed_disposition_observation("1" * 40, monkeypatch)
    assert finding["obligation"] is True
    assert finding["receipt_eligible"] is True
    assert finding["receipt_fix_reference"] == "1" * 40


def test_a_41_character_correction_commit_is_not_receipt_eligible(monkeypatch):
    """The historical-evidence SHA extractor's word-boundary match caps at 40, but assert the
    boundary explicitly: anything that is not exactly 40 lowercase hex characters is rejected."""
    finding = _confirmed_disposition_observation("1" * 41, monkeypatch)
    # A 41-character run of hex digits is not itself a valid SHA reference the extractor treats
    # as one; either way it must never become receipt-eligible with an invalid correction commit.
    assert finding["receipt_eligible"] is False


def test_collector_preserves_deleted_review_comment_from_event_payload(tmp_path, monkeypatch):
    import json

    import hunter_collect_learning_observations as collector

    event = {
        "repository": {"full_name": "fafa33/Project-Hunter"},
        "pull_request": {"number": 530},
        "comment": {
            "id": 991,
            "user": {"login": "chatgpt-codex-connector"},
            "body": "P1 durable finding",
            "commit_id": "a" * 40,
            "path": "scripts/example.py",
            "line": 7,
        },
    }
    event_path = tmp_path / "event.json"
    event_path.write_text(json.dumps(event), encoding="utf-8")
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event_path))
    monkeypatch.setattr(collector, "_trusted_reviewer_logins", lambda: frozenset({"chatgpt-codex-connector"}))
    monkeypatch.setattr(collector, "_review_threads", lambda *args: {})

    def request_json(repository, token, method, endpoint):
        if "/comments?" in endpoint or "/reviews?" in endpoint:
            return []
        raise AssertionError(endpoint)

    monkeypatch.setattr(collector.governance, "request_json", request_json)
    observations = collector.collect("fafa33/Project-Hunter", "token", 530, "b" * 40, "c" * 40)
    assert [item["event_id"] for item in observations] == ["review-comment-991"]
    assert observations[0]["message"] == "P1 durable finding"
    assert observations[0]["source_event_head_sha"] == "a" * 40


def test_collector_preserves_deleted_trusted_reviewer_finding_via_deleted_action(tmp_path, monkeypatch):
    """Codex P1-A (PR #530), invariant 1: a deleted trusted-reviewer opening
    finding is still recovered as durable neutral evidence when the webhook
    event explicitly carries ``action: deleted``."""
    import json

    import hunter_collect_learning_observations as collector

    event = {
        "action": "deleted",
        "repository": {"full_name": "fafa33/Project-Hunter"},
        "pull_request": {"number": 530},
        "comment": {
            "id": 992,
            "user": {"login": "chatgpt-codex-connector"},
            "body": "deleted trusted finding",
            "commit_id": "a" * 40,
            "path": "scripts/example.py",
            "line": 7,
        },
    }
    event_path = tmp_path / "event.json"
    event_path.write_text(json.dumps(event), encoding="utf-8")
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event_path))
    monkeypatch.setattr(collector, "_trusted_reviewer_logins", lambda: frozenset({"chatgpt-codex-connector"}))
    monkeypatch.setattr(collector, "_review_threads", lambda *args: {})

    def request_json(_repository, _token, _method, endpoint):
        if "/comments?" in endpoint or "/reviews?" in endpoint:
            return []
        raise AssertionError(endpoint)

    monkeypatch.setattr(collector.governance, "request_json", request_json)
    observations = collector.collect("fafa33/Project-Hunter", "token", 530, "b" * 40, "c" * 40)
    assert [item["event_id"] for item in observations] == ["review-comment-992"]
    assert observations[0]["message"] == "deleted trusted finding"
    assert observations[0]["classification"] is None


def test_deleted_owner_disposition_reply_is_not_revived_as_active_disposition(tmp_path, monkeypatch):
    """Codex P1-A (PR #530), invariants 2 and 3: a deleted OWNER structured
    disposition reply recovered from the webhook payload must not be treated
    as an active disposition, and must not confirm/canonicalize the finding
    it replied to -- even though the thread itself remains resolved."""
    import json

    import hunter_collect_learning_observations as collector

    fix = "1" * 40
    test_ref = "tests/test_hunter_knowledge_learning_workflow.py::test_collector_does_not_invent_defect_classification"
    live_comments = [
        {
            "id": 21,
            "commit_id": "c" * 40,
            "user": {"login": "chatgpt-codex-connector[bot]"},
            "path": "scripts/x.py",
            "line": 8,
            "body": "real defect",
        }
    ]
    event = {
        "action": "deleted",
        "repository": {"full_name": "fafa33/Project-Hunter"},
        "pull_request": {"number": 530},
        "comment": {
            "id": 22,
            "in_reply_to_id": 21,
            "user": {"login": "fafa33"},
            "body": f"confirmed and fixed {fix}: canonical invariant [family:DFF-008] [test:{test_ref}]",
        },
    }
    event_path = tmp_path / "event.json"
    event_path.write_text(json.dumps(event), encoding="utf-8")
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event_path))
    monkeypatch.setattr(collector, "_trusted_reviewer_logins", lambda: frozenset({"chatgpt-codex-connector"}))
    # The underlying thread is (and remains) resolved -- exactly the condition
    # under which a live owner "confirmed" disposition would canonicalize the
    # finding. A retracted/deleted one must not be able to do the same.
    monkeypatch.setattr(collector, "_review_threads", lambda *args: {21: True})
    monkeypatch.setattr(
        collector.governance,
        "request_json",
        lambda _r, _t, _m, endpoint: live_comments if "/comments?" in endpoint else [],
    )
    observations = collector.collect("fafa33/Project-Hunter", "token", 530, "b" * 40, "c" * 40)
    assert [item["event_id"] for item in observations] == ["review-comment-21"]
    finding = observations[0]
    assert finding["classification"] is None
    assert finding["claimed_family_id"] is None
    assert finding["invariant"] is None
    assert finding["fix_reference"] is None


def test_scheduled_learning_rotates_over_paginated_open_pr_set():
    from pathlib import Path

    workflow = (Path(__file__).resolve().parents[1] / ".github/workflows/hunter-knowledge-learning.yml").read_text()
    # The approved native owner-event route supersedes the broad periodic rotation.
    assert "pull_request_review_comment:" in workflow and "schedule:" not in workflow
    assert "pulls?state=open" not in workflow
    assert "github.event.sender.id == github.event.repository.owner.id" in workflow
    assert "gh pr view" in workflow and "headRefOid,baseRefOid,state" in workflow
    assert '[[ "$identity" == "$EVENT_HEAD $EVENT_BASE OPEN" ]]' in workflow


def test_authenticated_copilot_inline_finding_is_collected_without_review_authority(monkeypatch):
    import sys

    sys.path.insert(0, str(Path("scripts").resolve()))
    import hunter_collect_learning_observations as collector

    head, base = "a" * 40, "b" * 40
    comments = [
        {
            "id": 4222896715,
            "commit_id": head,
            "user": {"login": "Copilot"},
            "path": "scripts/example.py",
            "line": 8,
            "body": "Potential regression",
        }
    ]
    monkeypatch.setattr(collector, "_trusted_reviewer_logins", lambda: frozenset({"chatgpt-codex-connector"}))
    monkeypatch.setattr(
        collector.governance, "request_json", lambda _r, _t, _m, path: comments if "/comments?" in path else []
    )
    result = collector.collect("fafa33/Project-Hunter", "token", 579, head, base)
    assert len(result) == 1
    assert result[0]["reviewer"] == "Copilot"
    assert result[0]["event_id"] == "review-comment-4222896715"


def test_bounded_merged_pr_backfill_dispatch_is_explicit_and_main_only():
    from pathlib import Path

    content = Path(".github/workflows/hunter-issue-agent-knowledge.yml").read_text()
    assert "workflow_dispatch:" in content
    assert "BACKFILL_PR: ${{ inputs.pr" in content
    assert 'historical-assess --pr "$BACKFILL_PR"' in content
    assert "579|581|582)" in content
    assert "Unsupported historical PR scope" in content
    assert "python scripts/hunter_issue_agent_lifecycle.py knowledge-ingest" in content
    assert "github.ref == 'refs/heads/main'" in content
    assert "HUNTER_ISSUE_AGENT_STATE_SIGNING_KEY" in content


def test_knowledge_producer_publishes_the_authenticated_readiness_handoff():
    """Issue #794 / DFF-063: knowledge ingestion wakes readiness through the canonical handoff.

    ``Hunter / Issue Agent Knowledge`` is a default-branch producer without a
    ``pull_requests`` association. Without this artifact its completion always
    yields an empty candidate set, so a freshly published Knowledge Receipt is
    not reflected until scheduled recovery. The identities come from the
    ingestion step's explicit output; the artifact contract is identical to the
    one Governance Reconcile publishes and the trusted consumer authenticates.
    """
    import yaml

    document = yaml.safe_load(Path(".github/workflows/hunter-issue-agent-knowledge.yml").read_text())
    steps = document["jobs"]["knowledge-ingest"]["steps"]
    ingest = next(step for step in steps if step.get("id") == "ingest")
    assert "python scripts/hunter_issue_agent_lifecycle.py knowledge-ingest" in ingest["run"]

    handoff_step = next(step for step in steps if step.get("id") == "handoff")
    assert "steps.ingest.outputs.affected_pr_numbers" in handoff_step["if"]
    assert '--arg schema "hunter-readiness-handoff-v1"' in handoff_step["run"]
    assert '--arg workflow "Hunter / Issue Agent Knowledge"' in handoff_step["run"]
    assert "pr_numbers: $prs[0]" in handoff_step["run"]

    publish = steps[steps.index(handoff_step) + 1]
    assert publish["uses"].startswith("actions/upload-artifact@")
    assert publish["with"]["name"] == "hunter-readiness-handoff-${{ github.run_id }}-${{ github.run_attempt }}"
    assert publish["with"]["path"].endswith("/hunter-readiness-handoff/readiness-handoff.json")
    assert publish["with"]["if-no-files-found"] == "error"


def _run_knowledge_dispatch_shell(tmp_path, replay, pr, event, head="", base="", exit_code=0):
    import os
    import subprocess

    import yaml

    content = yaml.safe_load(Path(".github/workflows/hunter-issue-agent-knowledge.yml").read_text())
    steps = content["jobs"]["knowledge-ingest"]["steps"]
    script = next(step["run"] for step in steps if "BACKFILL_PR" in step.get("env", {}))
    # Execute the actual dispatch shell, replacing only the external Python process.
    executable = tmp_path / "python"
    executable.write_text('#!/bin/sh\nprintf "%s\\n" "$*" >> "$CALLS"\nexit "$EXIT_CODE"\n')
    executable.chmod(0o755)
    calls = tmp_path / "calls"
    result = subprocess.run(
        ["bash", "-e", "-c", script],
        env={
            **os.environ,
            "PATH": str(tmp_path) + os.pathsep + os.environ["PATH"],
            "CALLS": str(calls),
            "EXIT_CODE": str(exit_code),
            "BACKFILL_PR": pr,
            "REPLAY_PR737": replay,
            "GITHUB_EVENT_NAME": event,
            "EXPECTED_HEAD": head,
            "EXPECTED_BASE": base,
            "GITHUB_SHA": "b" * 40,
        },
        capture_output=True,
    )
    return result, calls


@pytest.mark.parametrize(
    ("replay", "pr", "event", "permitted"),
    [
        ("true", "", "workflow_dispatch", True),
        ("true", "579", "workflow_dispatch", False),
        ("true", "", "schedule", False),
        ("false", "737", "workflow_dispatch", False),
    ],
)
def test_pr737_dispatch_cannot_select_other_historical_scopes(tmp_path, replay, pr, event, permitted):
    result, calls = _run_knowledge_dispatch_shell(tmp_path, replay, pr, event)
    assert (result.returncode == 0) is permitted
    if permitted:
        assert calls.read_text().splitlines() == [
            "scripts/hunter_issue_agent_lifecycle.py knowledge-ingest --replay-pr737"
        ]
    else:
        assert not calls.exists()


@pytest.mark.parametrize("eligible", [True, False])
def test_a2_native_knowledge_handoff_preserves_exact_target_or_explicit_pending(tmp_path, eligible):
    import json
    import os
    import subprocess

    import yaml

    doc = yaml.safe_load(Path(".github/workflows/hunter-issue-agent-knowledge.yml").read_text())
    step = next(s for s in doc["jobs"]["knowledge-ingest"]["steps"] if s.get("id") == "handoff")
    target = {"pr": 561, "head": "a" * 40, "base": "b" * 40}
    out = tmp_path / "output"
    out.touch()
    result = subprocess.run(
        ["bash", "-e", "-c", step["run"]],
        env={
            **os.environ,
            "RUNNER_TEMP": str(tmp_path),
            "GITHUB_OUTPUT": str(out),
            "GITHUB_REPOSITORY": "fafa33/Project-Hunter",
            "GITHUB_RUN_ID": "900",
            "GITHUB_RUN_ATTEMPT": "1",
            "GITHUB_SHA": "c" * 40,
            "AFFECTED_PR_NUMBERS": "561" if eligible else "",
            "NATIVE_TARGET": json.dumps(target),
        },
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    handoff = json.loads((tmp_path / "hunter-readiness-handoff" / "readiness-handoff.json").read_text())
    assert handoff["target"] == target
    assert handoff["pr_numbers"] == ([561] if eligible else [])
    assert "handoff_ready=true" in out.read_text()


def _assert_pr788_receipt_promotes(store: state.GitLedgerStore, comment: int, path: str, selector: str) -> None:
    from hunter_issue_agent_lifecycle import _registry_applicability

    head = "b885e3ff5fd77592a378402e86db783b6ddbc6b9"
    event = receipt_observation(
        comment,
        family="DFF-075",
        path=path,
        receipt_affected_path=path,
        receipt_fix_reference=head,
        receipt_regression_evidence=[f"tests/test_discovery_identity_handoff.py::{selector}"],
    )
    view, _, _ = ingest_with_receipt(store, event, exact_head=head)
    identity = knowledge.finding_id(1, 561, comment)
    assert view.findings[identity].receipt["outcome"] == "pending-adjudication"
    writes, refusals = knowledge.receipt_writes(
        view,
        [event],
        repository_id=1,
        trusted_reviewers=REVIEWERS,
        applicability=_registry_applicability(Path(__file__).resolve().parents[1]),
        exact_head=head,
    )
    assert not refusals
    _, view, _ = write(store, *writes, by={**recorded_by(), "role": "knowledge-ingest"})
    assert knowledge.verified_manual_adoption_at_head(view, identity, exact_head=head) is not None
    assert view.findings[identity].receipt["family_id"] == "DFF-075"
    assert view.findings[identity].proven is None

    current_head = "265b49d0683f5bfe9cc4ab189a0ef55a0b082d5b"
    promotion = knowledge.verified_manual_adoption_at_head(view, identity, exact_head=head)
    writes, refusals = knowledge.receipt_writes(
        view,
        [{**event, "receipt_fix_reference": current_head}],
        repository_id=1,
        trusted_reviewers=REVIEWERS,
        applicability=_registry_applicability(Path(__file__).resolve().parents[1]),
        exact_head=current_head,
    )
    assert not refusals
    assert len(writes) == 1
    assert writes[0].kind == "knowledge_receipt_superseded"
    assert writes[0].evidence["previous_receipt_sha256"] == promotion
    _, view, _ = write(store, *writes, by={**recorded_by(), "role": "knowledge-ingest"})
    assert knowledge.verified_manual_adoption_at_head(view, identity, exact_head=head) is None
    assert knowledge.verified_manual_adoption_at_head(view, identity, exact_head=current_head)


def test_pr788_engine_receipt_promotes_for_trusted_family(store: state.GitLedgerStore) -> None:
    _assert_pr788_receipt_promotes(
        store, 4738983588, "src/hunter/discovery/engine.py", "test_bounded_rediscovery_preserves_accepted_lifecycle"
    )


def test_pr788_provider_receipt_promotes_for_trusted_family(store: state.GitLedgerStore) -> None:
    _assert_pr788_receipt_promotes(
        store, 4738983595, "src/hunter/discovery/providers.py", "test_paginated_source_refresh_preserves_identity"
    )


def _fixture_registry_commit(tmp_path: Path) -> tuple[Path, str]:
    repo = tmp_path / "trusted-registry"
    repo.mkdir()
    registry = repo / "docs" / "DEFECT_REGISTRY.json"
    registry.parent.mkdir()
    registry.write_bytes(Path("docs/DEFECT_REGISTRY.json").read_bytes())
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "add", "docs/DEFECT_REGISTRY.json"], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "-c",
            "user.name=fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "-c",
            "commit.gpgsign=false",
            "-c",
            "core.hooksPath=/dev/null",
            "commit",
            "-qm",
            "test fixture registry",
        ],
        check=True,
    )
    return registry, subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()


def test_dff099_v2_scoped_signed_receipt_requires_verified_registry_and_explicit_emitter(
    store: state.GitLedgerStore,
    tmp_path: Path,
) -> None:
    from test_incremental_knowledge_learning import scoped_dff099_observation

    raw = scoped_dff099_observation()
    registry, writer_head = _fixture_registry_commit(tmp_path)
    _, view = knowledge.read(store, trust=TRUST, provenance=trusted)

    def applies(family: str, path: str) -> bool:
        return family == "DFF-099" and path == raw["path"]

    ingestion, refused = knowledge.ingestion_writes(
        view, [raw], repository_id=1, trusted_reviewers=REVIEWERS, applicability=applies
    )
    assert not refused
    receipts, refused = knowledge.receipt_writes(
        view,
        [raw],
        repository_id=1,
        trusted_reviewers=REVIEWERS,
        applicability=applies,
        exact_head=raw["reviewed_head_sha"],
        scoped_registry=registry,
        repository="fafa33/Project-Hunter",
        owner_login="fafa33",
    )
    assert not refused
    receipt = next(w for w in receipts if w.kind == "knowledge_receipt")
    assert receipt.evidence["adjudication"]["source"] == raw["owner_adjudication"]
    assert receipt.evidence["adjudication"]["scoped_clause"]["canonical_clause"].startswith("Endpoint identity")
    # Default production append has no v2 authorization and must not mutate on this refusal.
    with pytest.raises(state.LedgerCorruptError, match="v2"):
        write(store, *ingestion, *receipts, by={**recorded_by(), "role": "knowledge-ingest"})
    assert store.ref_head(knowledge.KNOWLEDGE_LEDGER_REF) is None
    head, view, written = knowledge.append(
        store,
        [*ingestion, *receipts],
        trust=TRUST,
        provenance=trusted,
        signing_key=KEY,
        recorded_by={**recorded_by(), "role": "knowledge-ingest", "head_sha": writer_head},
        recorded_at="2026-10-04T12:00:00Z",
        v2_registry=registry,
        repository="fafa33/Project-Hunter",
        owner_login="fafa33",
    )
    assert head and written >= 2
    _, restored = knowledge.read(store, trust=TRUST, provenance=trusted)
    identity = knowledge.finding_id(1, 861, 5057007273)
    logical = restored.findings[identity].receipt
    assert logical is not None and logical["adjudication"] == receipt.evidence["adjudication"]
    assert restored.findings[identity].receipt_digest == state.sha256_hex(state.canonical_json(dict(receipt.evidence)))
    assert (
        knowledge.verified_manual_adoption_at_head(restored, identity, exact_head=raw["source_event_head_sha"]) is None
    )
    # Historical scoped learning does not grant live manual resolution to a consumer
    # that has not independently authenticated the current exact owner reply.
    assert knowledge.verified_manual_adoption_at_head(restored, identity, exact_head=raw["reviewed_head_sha"]) is None
    assert (
        knowledge.verified_manual_adoption_at_head(
            restored, identity, exact_head=raw["reviewed_head_sha"], owner_adjudication=raw["owner_adjudication"]
        )
        == restored.findings[identity].receipt_digest
    )
    assert (
        knowledge.receipt_verdict(
            restored,
            [raw],
            repository_id=1,
            trusted_reviewers=REVIEWERS,
            exact_head=raw["reviewed_head_sha"],
            pull_request_number=861,
        )[0]
        == "success"
    )
    assert (
        knowledge.receipt_verdict(
            restored,
            [],
            repository_id=1,
            trusted_reviewers=REVIEWERS,
            exact_head=raw["reviewed_head_sha"],
            pull_request_number=861,
        )[0]
        == "failure"
    )
    downgraded = dict(raw)
    downgraded.pop("owner_adjudication")
    assert (
        knowledge.receipt_verdict(
            restored,
            [downgraded],
            repository_id=1,
            trusted_reviewers=REVIEWERS,
            exact_head=raw["reviewed_head_sha"],
            pull_request_number=861,
        )[0]
        == "failure"
    )

    # Re-sign a malicious wire fixture after changing the registry bytes and
    # recomputing its manifest. The Reader must independently reject the
    # native object proof, before folding the receipt.
    prefix = knowledge.KnowledgeView(repository_id=1)
    captured = []

    def capture(record_bytes, load):
        record = json.loads(record_bytes)
        attachments = load(knowledge._attachment_layout(record))
        if record["kind"] == "knowledge_receipt":
            captured.append((record, attachments))
        elif not captured:
            knowledge.apply(prefix, record, trust=TRUST, provenance=trusted, attachments=attachments)

    store.read_knowledge_files(capture)
    record, attachments = captured[0]
    witness_bytes = knowledge._hydrate_manifest("registry", record["evidence"]["registry_witness"], attachments)
    witness = json.loads(witness_bytes)
    witness["registry"] = witness["registry"].replace("DFF-099", "DFF-098", 1)
    manifest, replacement = knowledge._pack_manifest("registry", state.canonical_json(witness))
    record["evidence"]["registry_witness"] = manifest
    attachments = {k: v for k, v in attachments.items() if not k.startswith("registry-")}
    attachments.update(replacement)
    forged_record = state.sign_record(record, KEY, domain=knowledge.KNOWLEDGE_LEDGER_DOMAIN)
    with pytest.raises(state.LedgerCorruptError, match="registry blob digest mismatch"):
        knowledge.apply(prefix, forged_record, trust=TRUST, provenance=trusted, attachments=attachments)
    assert prefix.findings[identity].receipt is None


def test_v2_emitter_rejects_registry_not_bound_to_authenticated_writer_head(store: state.GitLedgerStore) -> None:
    from test_incremental_knowledge_learning import scoped_dff099_observation

    raw = scoped_dff099_observation()
    registry = Path("docs/DEFECT_REGISTRY.json")
    _, view = knowledge.read(store, trust=TRUST, provenance=trusted)

    def applies(family: str, path: str) -> bool:
        return family == "DFF-099" and path == raw["path"]

    ingestion, _ = knowledge.ingestion_writes(
        view, [raw], repository_id=1, trusted_reviewers=REVIEWERS, applicability=applies
    )
    receipts, refused = knowledge.receipt_writes(
        view,
        [raw],
        repository_id=1,
        trusted_reviewers=REVIEWERS,
        applicability=applies,
        exact_head=raw["reviewed_head_sha"],
        scoped_registry=registry,
        repository="fafa33/Project-Hunter",
        owner_login="fafa33",
    )
    assert not refused
    # The fixture HEAD does not identify a Git commit containing the supplied registry.
    with pytest.raises(state.LedgerCorruptError, match="registry.*head|registry.*commit"):
        knowledge.append(
            store,
            [*ingestion, *receipts],
            trust=TRUST,
            provenance=trusted,
            signing_key=KEY,
            recorded_by={**recorded_by(), "role": "knowledge-ingest"},
            recorded_at="2026-10-04T12:00:00Z",
            v2_registry=registry,
            repository="fafa33/Project-Hunter",
            owner_login="fafa33",
        )
    assert store.ref_head(knowledge.KNOWLEDGE_LEDGER_REF) is None


@pytest.mark.parametrize(
    ("pr", "head", "base", "event", "expected"),
    [
        ("863", "a" * 40, "b" * 40, "workflow_dispatch", True),
        ("863", "a" * 39, "b" * 40, "workflow_dispatch", False),
        ("863", "a" * 40, "", "workflow_dispatch", False),
        ("863", "a" * 40, "b" * 40, "schedule", False),
        ("824", "a" * 40, "b" * 40, "workflow_dispatch", False),
        ("836", "a" * 40, "b" * 40, "workflow_dispatch", False),
    ],
)
def test_bootstrap_exact_receipt_dispatch_never_falls_back_to_inventory(tmp_path, pr, head, base, event, expected):
    result, calls = _run_knowledge_dispatch_shell(tmp_path, "false", pr, event, head, base)
    assert (result.returncode == 0) is expected
    if expected:
        assert calls.read_text().splitlines() == [
            f"scripts/hunter_issue_agent_lifecycle.py knowledge-ingest --pr 863 --expected-head {head} --expected-base {base}"
        ]
    else:
        assert not calls.exists()


def test_bootstrap_exact_receipt_dispatch_propagates_refusal(tmp_path):
    result, calls = _run_knowledge_dispatch_shell(
        tmp_path, "false", "863", "workflow_dispatch", "a" * 40, "b" * 40, exit_code=2
    )
    assert result.returncode == 2
    assert len(calls.read_text().splitlines()) == 1
