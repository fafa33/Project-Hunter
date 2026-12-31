from __future__ import annotations

from pathlib import Path

import hunter_candidate_admission as admission

ROOT = Path(__file__).resolve().parents[1]
HEAD = "a" * 40


def _pr(*, draft: bool = False) -> dict:
    return {
        "state": "open",
        "draft": draft,
        "node_id": "PR_test_node",
        "head": {"sha": HEAD, "repo": {"full_name": "fafa33/Project-Hunter"}},
        "base": {"ref": "main", "sha": "b" * 40, "repo": {"full_name": "fafa33/Project-Hunter"}},
        "mergeable": True,
    }


def test_unadmitted_ready_candidate_is_returned_to_draft(monkeypatch) -> None:
    pr = _pr()
    converted = []
    monkeypatch.setattr(admission.governance, "read_mergeability", lambda *_: pr)

    def convert(token, node):
        converted.append((token, node))
        return True

    monkeypatch.setattr(admission, "convert_to_draft", convert)
    assert not admission.demote_unadmitted_candidate(
        "fafa33/Project-Hunter", "read-token", 371, pr, "app-token", "exact-head proof failed"
    )
    assert converted == [("app-token", "PR_test_node")]


def test_convert_to_draft_requires_graphql_confirmation(monkeypatch) -> None:
    captured: dict = {}

    def fake_graphql(**kwargs):
        captured.update(kwargs)
        return {"convertPullRequestToDraft": {"pullRequest": {"id": "PR_test_node", "isDraft": True}}}

    monkeypatch.setattr(admission.transport, "request_graphql_json", fake_graphql)
    assert admission.convert_to_draft("token", "PR_test_node") is True

    assert captured["variables"] == {"pullRequestId": "PR_test_node"}
    assert "convertPullRequestToDraft" in captured["query"]


def test_convert_to_draft_handles_forbidden_error_gracefully(monkeypatch) -> None:
    def fake_graphql(**kwargs):
        raise RuntimeError(
            "GraphQL query failed: [{'type': 'FORBIDDEN', 'message': 'Resource not accessible by integration'}]"
        )

    monkeypatch.setattr(admission.transport, "request_graphql_json", fake_graphql)
    assert admission.convert_to_draft("token", "PR_test_node") is False


def test_rejected_candidate_preserves_failure_when_draft_conversion_is_forbidden(monkeypatch, capsys) -> None:
    pr = _pr()
    monkeypatch.setattr(admission.governance, "read_mergeability", lambda *_: pr)

    def forbidden(**kwargs):
        raise RuntimeError("Resource not accessible by integration")

    monkeypatch.setattr(admission.transport, "request_graphql_json", forbidden)
    assert not admission.demote_unadmitted_candidate(
        "fafa33/Project-Hunter", "token", 378, pr, "app-token", "exact-head preflight failed"
    )
    output = capsys.readouterr().out
    assert "Resource not accessible by integration" in output and "Draft transition not confirmed" in output


def test_draft_success_promotes_ready_after_exact_head_recheck(monkeypatch, capsys):
    first, final = _pr(draft=True), _pr(draft=False)
    states = iter([first, final])
    monkeypatch.setattr(admission.governance, "read_mergeability", lambda *_: next(states))
    called = []
    monkeypatch.setattr(admission, "mark_ready", lambda token, node: called.append((token, node)) or True)
    assert admission.promote_verified_candidate("fafa33/Project-Hunter", "read-token", 616, first, "app-token") == final
    assert called == [("app-token", "PR_test_node")]
    assert "promoted Ready on exact head" in capsys.readouterr().out


def test_draft_head_race_blocks_transition(monkeypatch):
    stale, changed = _pr(draft=True), _pr(draft=True)
    changed["head"]["sha"] = "c" * 40
    monkeypatch.setattr(admission.governance, "read_mergeability", lambda *_: changed)
    monkeypatch.setattr(admission, "mark_ready", lambda *_: (_ for _ in ()).throw(AssertionError("unsafe")))
    assert admission.promote_verified_candidate("fafa33/Project-Hunter", "token", 616, stale, "app-token") is None


def test_draft_fork_blocks_transition(monkeypatch):
    pr = _pr(draft=True)
    pr["head"]["repo"]["full_name"] = "other/fork"
    monkeypatch.setattr(admission, "mark_ready", lambda *_: (_ for _ in ()).throw(AssertionError("unsafe")))
    assert admission.promote_verified_candidate("fafa33/Project-Hunter", "token", 616, pr, "app-token") is None


def test_draft_ready_requires_confirmed_mutation_result(monkeypatch):
    initial = _pr(draft=True)
    monkeypatch.setattr(admission.governance, "read_mergeability", lambda *_: initial)
    monkeypatch.setattr(admission, "mark_ready", lambda *_: False)
    assert admission.promote_verified_candidate("fafa33/Project-Hunter", "token", 616, initial, "app-token") is None


def test_draft_base_race_blocks_transition(monkeypatch):
    first, second = _pr(draft=True), _pr(draft=True)
    second["base"]["sha"] = "c" * 40
    monkeypatch.setattr(admission.governance, "read_mergeability", lambda *_: second)
    monkeypatch.setattr(admission, "mark_ready", lambda *_: (_ for _ in ()).throw(AssertionError("unsafe")))
    assert admission.promote_verified_candidate("fafa33/Project-Hunter", "token", 616, first, "app-token") is None


def test_mark_ready_requires_graphql_confirmation(monkeypatch):
    monkeypatch.setattr(
        admission.transport,
        "request_graphql_json",
        lambda **_: {"markPullRequestReadyForReview": {"pullRequest": {"id": "PR_test_node", "isDraft": True}}},
    )
    assert admission.mark_ready("token", "PR_test_node") is False


def test_agents_policy_separates_ready_from_merge_approval():
    rules = (ROOT / "AGENTS.md").read_text()
    assert "owner-approved Issue #616 policy" in rules
    assert "no per-PR or per-HEAD owner comment" in rules
    assert "merging always requires separate explicit owner approval" in rules


def test_ambiguous_mutation_with_confirmed_ready_is_success(monkeypatch):
    initial, final = _pr(draft=True), _pr(draft=False)
    states = iter([initial, final])
    monkeypatch.setattr(admission.governance, "read_mergeability", lambda *_: next(states))
    monkeypatch.setattr(admission, "mark_ready", lambda *_: False)
    assert admission.promote_verified_candidate("fafa33/Project-Hunter", "token", 616, initial, "app-token") == final


def test_workflow_mints_app_token_with_exact_ready_mutation_scopes() -> None:
    """The App token requests exactly what markPullRequestReadyForReview needs.

    With pull-requests:write alone the mutation returned FORBIDDEN "Resource not
    accessible by integration" (run 42514115065, PR #703); changing a PR's stage
    also requires repository write, i.e. contents:write. Nothing else is requested:
    admission reads stay on the job's GITHUB_TOKEN.
    """
    workflow = (ROOT / ".github" / "workflows" / "hunter-merge-readiness.yml").read_text(encoding="utf-8")
    requested = {
        line.strip().removeprefix("permission-").split(":", 1)[0]: line.split(":", 1)[1].strip()
        for line in workflow.splitlines()
        if line.strip().startswith("permission-")
    }
    assert requested == {"contents": "write", "pull-requests": "write"}


def test_workflow_routes_reads_to_github_token_and_mutations_to_app_token() -> None:
    """Reads must stay on GITHUB_TOKEN; only the mutation-token env may carry the App token."""
    workflow = (ROOT / ".github" / "workflows" / "hunter-merge-readiness.yml").read_text(encoding="utf-8")
    assert "GH_TOKEN: ${{ github.token }}" in workflow
    assert "HUNTER_APP_MUTATION_TOKEN: ${{ steps.admission-token.outputs.token }}" in workflow
    # The minted App token output must never be assigned directly to GITHUB_TOKEN.
    assert "GITHUB_TOKEN: ${{ steps.admission-token.outputs.token }}" not in workflow


def test_reads_use_primary_token_mutations_use_app_token(monkeypatch) -> None:
    initial, final = _pr(draft=True), _pr(draft=False)
    states = iter([initial, final])
    reads, mutations = [], []

    def read(_repo, token, _number):
        reads.append(token)
        return next(states)

    monkeypatch.setattr(admission.governance, "read_mergeability", read)

    def mark_ready(token, _node):
        mutations.append(token)
        return True

    monkeypatch.setattr(admission, "mark_ready", mark_ready)
    assert (
        admission.promote_verified_candidate("fafa33/Project-Hunter", "read-token", 616, initial, "app-token") == final
    )
    assert reads == ["read-token", "read-token"] and mutations == ["app-token"]
    assert admission.promote_verified_candidate("fafa33/Project-Hunter", "read-token", 616, initial, "") is None
    assert mutations == ["app-token"]


# --- Copilot F6 (PR #737): ready_checks must never default a missing Knowledge Receipt to success ---------


def test_native_receipt_inventory_rejects_duplicate_runs(monkeypatch):
    import hunter_merge_readiness_v2 as readiness

    receipt = {
        "id": 8,
        "name": "Hunter Knowledge Receipt / PR #371",
        "external_id": f"knowledge-receipt:v1:371:{HEAD}",
        "head_sha": HEAD,
        "app": {"slug": "github-actions"},
        "status": "completed",
        "conclusion": "success",
        "completed_at": "2026-11-15T13:00:00Z",
        "output": {"summary": "verified [rt:44136fa355b3678a]"},
    }
    paths = []

    def read(method, path, **kwargs):
        paths.append(path)
        assert method == "GET"
        return {"check_runs": [receipt, {**receipt, "id": 99}]}

    monkeypatch.setattr(readiness, "request_json", read)
    runs = readiness.all_check_runs(HEAD)
    assert readiness.knowledge_receipt_check_bound(runs, 371, HEAD)[0] != "success"
    assert paths == [f"commits/{HEAD}/check-runs?per_page=100&page=1&filter=all"]


def test_post_ready_head_race_restores_draft(monkeypatch):
    initial, raced = _pr(draft=True), _pr(draft=False)
    raced["head"]["sha"] = "c" * 40
    states = iter([initial, raced])
    monkeypatch.setattr(admission.governance, "read_mergeability", lambda *_: next(states))
    monkeypatch.setattr(admission, "mark_ready", lambda *_: True)
    rolled_back = []
    monkeypatch.setattr(admission, "convert_to_draft", lambda token, node: rolled_back.append((token, node)) or True)
    assert (
        admission.promote_verified_candidate("fafa33/Project-Hunter", "read-token", 616, initial, "app-token") is None
    )
    assert rolled_back == [("app-token", "PR_test_node")]


def test_post_ready_base_race_restores_draft(monkeypatch):
    initial, raced = _pr(draft=True), _pr(draft=False)
    raced["base"]["sha"] = "c" * 40
    states = iter([initial, raced])
    monkeypatch.setattr(admission.governance, "read_mergeability", lambda *_: next(states))
    monkeypatch.setattr(admission, "mark_ready", lambda *_: True)
    rolled_back = []
    monkeypatch.setattr(admission, "convert_to_draft", lambda token, node: rolled_back.append((token, node)) or True)
    assert (
        admission.promote_verified_candidate("fafa33/Project-Hunter", "read-token", 616, initial, "app-token") is None
    )
    assert rolled_back == [("app-token", "PR_test_node")]


def test_post_ready_confirmation_read_failure_restores_draft(monkeypatch):
    initial = _pr(draft=True)
    calls = iter([initial])

    def read(*_args):
        try:
            return next(calls)
        except StopIteration:
            raise RuntimeError("GitHub API unavailable") from None

    monkeypatch.setattr(admission.governance, "read_mergeability", read)
    monkeypatch.setattr(admission, "mark_ready", lambda *_: True)
    rolled_back = []
    monkeypatch.setattr(admission, "convert_to_draft", lambda token, node: rolled_back.append((token, node)) or True)
    assert (
        admission.promote_verified_candidate("fafa33/Project-Hunter", "read-token", 616, initial, "app-token") is None
    )
    assert rolled_back == [("app-token", "PR_test_node")]


def test_admission_completion_is_filtered_before_a_runner_or_app_token():
    import yaml

    workflow = yaml.safe_load((ROOT / ".github/workflows/hunter-merge-readiness.yml").read_text())
    condition = workflow["jobs"]["controller"]["if"]
    assert "github.event.workflow_run.head_repository.full_name == github.repository" in condition
    assert "github.event.workflow_run.head_sha != ''" in condition
    assert "github.event.workflow_run.pull_requests[1] == null" in condition
    assert "github.event.workflow_run.path == '.github/workflows/hunter-trusted-preflight-upgrade.yml'" in condition
    assert "github.event.workflow_run.event == 'pull_request_target'" in condition
    assert workflow[True]["schedule"] == [{"cron": "7,22,37,52 * * * *"}]
