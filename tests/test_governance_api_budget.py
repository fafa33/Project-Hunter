"""Issue #794: control-plane completions must not multiply candidate reads."""

import io
import json
import os
import shlex
import subprocess
import sys
import urllib.error
from pathlib import Path

import hunter_codeql_bridge as codeql_bridge
import hunter_github_transport as transport
import hunter_merge_readiness_v2 as readiness
import pytest


@pytest.mark.parametrize("producer", ["Hunter Governance Review Reconcile", "Hunter / Issue Agent Knowledge"])
def test_control_completion_uses_authoritative_pr_associations(monkeypatch, producer):
    monkeypatch.setenv("GITHUB_EVENT_NAME", "workflow_run")
    monkeypatch.setattr(
        readiness,
        "event_payload",
        lambda: {
            "workflow_run": {
                "name": producer,
                "head_sha": "a" * 40,
                "pull_requests": [{"number": 794}, {"number": 795}, {"number": 794}],
            }
        },
    )
    calls = []

    def request(method, path, payload=None):
        calls.append((method, path))
        return [{"number": 788}, {"number": 794}, {"number": 795}]

    monkeypatch.setattr(readiness, "request_json", request)
    assert readiness.candidate_prs() == (794, 795)
    assert calls == []


@pytest.mark.parametrize("producer", ["Hunter Governance Review Reconcile", "Hunter / Issue Agent Knowledge"])
def test_unscoped_control_completion_cannot_silently_sweep(monkeypatch, producer):
    monkeypatch.setenv("GITHUB_EVENT_NAME", "workflow_run")
    monkeypatch.setattr(
        readiness,
        "event_payload",
        lambda: {"workflow_run": {"name": producer, "head_sha": "a" * 40, "pull_requests": []}},
    )
    calls = []

    def request(method, path, payload=None):
        calls.append((method, path))
        return []

    monkeypatch.setattr(readiness, "request_json", request)
    # Missing authenticated handoff yields an empty affected set, never a sweep.
    assert readiness.candidate_prs() == ()
    assert calls == []


@pytest.mark.parametrize(
    ("status", "body"),
    [(403, "API rate limit exceeded for installation"), (429, "secondary rate limit")],
)
def test_exhausted_api_budget_does_not_retry_before_server_cooldown(status, body):
    calls = []
    sleeps = []

    def exhausted():
        calls.append(1)
        raise urllib.error.HTTPError(
            "https://api.github.com/test",
            status,
            "rate limited",
            {"Retry-After": "3600", "X-RateLimit-Remaining": "0"},
            io.BytesIO(body.encode()),
        )

    with pytest.raises(transport.GitHubRequestError):
        transport.execute_with_retry(exhausted, what="budget regression", sleeper=sleeps.append)
    assert len(calls) == 1
    assert sleeps == []


def test_scheduled_recovery_still_discovers_open_candidates(monkeypatch):
    monkeypatch.setenv("GITHUB_EVENT_NAME", "schedule")
    monkeypatch.setattr(readiness, "event_payload", lambda: {})
    calls = []

    def request(method, path, payload=None):
        calls.append((method, path))
        return [{"number": 794}, {"number": 795}]

    monkeypatch.setattr(readiness, "request_json", request)
    assert readiness.candidate_prs() == (794, 795)
    assert len(calls) == 1


def test_live_readiness_reuses_review_inputs_for_advisory_review(monkeypatch):
    import hunter_governance_review_v2 as governance

    calls = []

    def unresolved(pr):
        calls.append(("threads", pr))
        return ()

    def requested(pr):
        calls.append(("reviews", pr))
        return ()

    monkeypatch.setattr(readiness, "unresolved_review_threads", unresolved)
    monkeypatch.setattr(readiness, "changes_requested_reviewers", requested)
    monkeypatch.setattr(governance, "check_reviewer_dispositions", lambda: (False, "end probe"))
    one = readiness.LiveReadinessObservation(794, {"draft": False}, "a" * 40)
    assert one.unresolved_review_threads == () and one.changes_requested == ()
    assert one.review_authority == ("failure", "BLOCKING_FINDINGS: end probe")
    assert calls == [("threads", 794), ("reviews", 794)]
    # A new observation, and the standalone consumer, must both read fresh state.
    two = readiness.LiveReadinessObservation(794, {"draft": False}, "b" * 40)
    assert two.review_authority == ("failure", "BLOCKING_FINDINGS: end probe")
    assert readiness.review_authority_state("b" * 40, 794) == ("failure", "BLOCKING_FINDINGS: end probe")
    assert calls == [("threads", 794), ("reviews", 794)] * 3


def test_governed_http_metrics_count_attempts_without_identifiers_or_secrets(monkeypatch, capsys):
    import json
    from contextlib import contextmanager

    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_WORKFLOW", "Hunter / Merge Readiness")
    monkeypatch.setenv("GITHUB_JOB", "controller")
    # The correctly emitted run ID can contain the same digits as the fake PR.
    monkeypatch.setenv("GITHUB_RUN_ID", "10081822")
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "1")

    class Response:
        status = 200
        headers = {"X-RateLimit-Remaining": "975", "X-RateLimit-Resource": "core"}

        def read(self):
            return b"{}"

    @contextmanager
    def open_response(*args, **kwargs):
        yield Response()

    monkeypatch.setattr(transport.urllib.request, "urlopen", open_response)
    emit = getattr(transport, "emit_api_usage_summary", None)
    assert callable(emit)
    for _ in range(2):
        transport.request_rest_json(
            url="https://api.github.com/repos/private/company/pulls/818/reviews?cursor=sensitive",
            method="GET",
            headers={},
            data=None,
            token="dummy-sensitive-credential",
            what="metrics test",
        )
    emit()
    out = capsys.readouterr().err
    assert '"attempts": 2' in out and '"responses": 2' in out and '"remaining": 975' in out
    assert '"operation": "GET pull_reviews"' in out and '"job": "controller"' in out
    prefix = "[Hunter GitHub API usage] "
    assert out.startswith(prefix)
    record = json.loads(out.removeprefix(prefix))
    assert record.pop("run_id") == "10081822"
    assert record.pop("run_attempt") == "1"
    assert set(record) == {"workflow", "job", "operations"}
    assert all(value not in json.dumps(record) for value in ("private/company", "dummy-sensitive", "cursor", "818"))
    assert all(value not in out for value in ("private/company", "dummy-sensitive", "cursor"))
    emit()
    assert capsys.readouterr().err == ""


def test_failed_default_branch_producer_spends_no_artifact_reads(monkeypatch):
    event = {
        "repository": {"full_name": "fafa33/Project-Hunter", "id": 7, "default_branch": "main"},
        "workflow_run": {
            "id": 42,
            "run_attempt": 1,
            "name": readiness.GOVERNANCE_RECONCILE_WORKFLOW,
            "path": ".github/workflows/hunter-governance-reconcile.yml",
            "head_sha": "a" * 40,
            "head_branch": "main",
            "conclusion": "failure",
            "status": "completed",
            "pull_requests": [],
        },
    }
    hits = []
    monkeypatch.setenv("GITHUB_EVENT_NAME", "workflow_run")
    monkeypatch.setattr(readiness, "REPO", "fafa33/Project-Hunter")
    monkeypatch.setattr(readiness, "event_payload", lambda: event)
    monkeypatch.setattr(readiness, "request_json", lambda *a, **k: hits.append(a) or {"artifacts": []})
    assert readiness.candidate_prs() == ()
    assert hits == []


def test_installation_quota_error_without_retry_after_is_not_replayed():
    requests = []

    def exhausted():
        requests.append(1)
        raise urllib.error.HTTPError(
            "https://api.github.com/test",
            403,
            "rate limited",
            {},
            io.BytesIO(b"API rate limit exceeded for installation"),
        )

    with pytest.raises(transport.GitHubUnavailable) as error:
        transport.execute_with_retry(exhausted, what="same exhausted bucket", sleeper=lambda _: None)
    assert error.value.attempts == len(requests) == 1


def test_workflow_readiness_logs_only_safe_source_metadata(monkeypatch, capsys):
    monkeypatch.setenv("GITHUB_EVENT_NAME", "workflow_run")
    monkeypatch.setattr(
        readiness,
        "event_payload",
        lambda: {
            "workflow_run": {
                "name": readiness.GOVERNANCE_RECONCILE_WORKFLOW,
                "id": 48307645443,
                "run_attempt": 2,
                "conclusion": "success",
                "pull_requests": [],
                "html_url": "do-not-log-this-url",
            },
        },
    )
    monkeypatch.setattr(readiness, "_producer_handoff_prs", lambda payload: ())
    assert readiness.candidate_prs() == ()
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.splitlines() == [
        'Readiness workflow source: {"attempt":2,"conclusion":"success","producer":"governance_reconcile","run_id":48307645443}'
    ]


def test_workflow_readiness_source_omits_malformed_fields(monkeypatch, capsys):
    monkeypatch.setenv("GITHUB_EVENT_NAME", "workflow_run")
    monkeypatch.setattr(
        readiness,
        "event_payload",
        lambda: {
            "workflow_run": {
                "name": "unknown\n::error::do-not-log",
                "id": "malformed-id",
                "run_attempt": True,
                "conclusion": "unexpected\nmalformed",
                "pull_requests": [{"number": 794}],
            },
        },
    )
    assert readiness.candidate_prs() == (794,)
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.splitlines() == [
        'Readiness workflow source: {"attempt":null,"conclusion":"unknown","producer":"unknown","run_id":null}'
    ]


@pytest.mark.parametrize("numbers", [(), (794,)])
def test_candidate_admission_substitution_keeps_only_pr_numbers(tmp_path, numbers):
    root = Path(__file__).resolve().parents[1]
    workflow = (root / ".github/workflows/hunter-candidate-admission.yml").read_text()
    command = next(line.strip() for line in workflow.splitlines() if "python -c" in line and "candidate_prs()" in line)
    command = command.replace("python ", f"{shlex.quote(sys.executable)} ", 1)
    event = tmp_path / "event.json"
    event.write_text(
        json.dumps({"workflow_run": {"name": "CI", "id": 123, "pull_requests": [{"number": n} for n in numbers]}})
    )
    result = subprocess.run(
        ["/bin/bash", "-ec", f'PR_NUMBERS="$({command})"; printf "%s" "$PR_NUMBERS"'],
        cwd=root / "scripts",
        env={**os.environ, "GITHUB_EVENT_NAME": "workflow_run", "GITHUB_EVENT_PATH": str(event)},
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    assert result.stdout == "\n".join(map(str, numbers))
    assert result.stderr.startswith("Readiness workflow source: ")


@pytest.mark.parametrize("event", [{}, {"workflow_run": []}, {"workflow_run": {"name": "CI"}}])
def test_unbound_workflow_completion_never_runs_the_open_pr_sweep(monkeypatch, event):
    monkeypatch.setenv("GITHUB_EVENT_NAME", "workflow_run")
    monkeypatch.setattr(readiness, "event_payload", lambda: event)
    sweeps = []

    def spy_sweep():
        sweeps.append(True)
        return (794,)

    monkeypatch.setattr(readiness, "open_pull_requests", spy_sweep)
    assert readiness.candidate_prs() == ()
    assert sweeps == []


def _install_live_readiness_snapshot(monkeypatch, *, request):
    monkeypatch.setattr(readiness, "request_json", request)
    monkeypatch.setattr(readiness, "knowledge_receipt_obligation_fingerprint", lambda _pr: "0123456789abcdef")
    monkeypatch.setattr(readiness, "unresolved_review_threads", lambda _pr: ())
    monkeypatch.setattr(readiness, "changes_requested_reviewers", lambda _pr: ())
    monkeypatch.setattr(readiness, "review_authority_state", lambda *_args, **_kwargs: ("success", "reviewed"))
    monkeypatch.setattr(readiness, "candidate_admission_state", lambda *_args, **_kwargs: ("success", "admitted"))
    monkeypatch.setattr(readiness, "issue_acceptance_state", lambda *_args, **_kwargs: ("success", "accepted"))
    monkeypatch.setattr(readiness, "open_prs_for_head", lambda _sha: (501,))


def test_readiness_shares_one_exact_head_check_run_snapshot_per_decision(monkeypatch):
    from datetime import UTC, datetime

    head = "a" * 40
    created = datetime.now(UTC).isoformat().replace("+00:00", "Z")
    checks = [
        {
            "id": index,
            "name": name,
            "head_sha": head,
            "status": "completed",
            "conclusion": "success",
            "app": {"slug": "github-actions"},
        }
        for index, name in enumerate(readiness.REQUIRED_CHECKS, start=1)
    ]
    checks.append(
        {
            "id": 4,
            "name": "Hunter Knowledge Receipt / PR #501",
            "head_sha": head,
            "status": "completed",
            "conclusion": "success",
            "external_id": f"knowledge-receipt:v1:501:{head}",
            "app": {"slug": "github-actions"},
            "completed_at": created,
            "output": {"summary": "1 receipt(s) verified [rt:0123456789abcdef]"},
        }
    )
    calls = []

    def request(method, path, payload=None):
        calls.append((method, path))
        return {"total_count": len(checks), "check_runs": checks}

    _install_live_readiness_snapshot(monkeypatch, request=request)
    for _ in range(2):
        observation = readiness.LiveReadinessObservation(501, {"draft": False, "mergeable": True}, head)
        assert readiness.evaluate(observation).state == "success"
    check_run_gets = [path for method, path in calls if method == "GET" and "check-runs" in path]
    # One snapshot per decision, and no cross-decision reuse of mutable GitHub state.
    assert len(check_run_gets) == 2, check_run_gets


def test_readiness_unavailable_check_runs_remains_pending(monkeypatch):
    calls = []

    def request(method, path, payload=None):
        calls.append((method, path))
        raise transport.GitHubRequestError("exact-head checks unavailable", category="transient", status_code=503)

    _install_live_readiness_snapshot(monkeypatch, request=request)
    observation = readiness.LiveReadinessObservation(501, {"draft": False, "mergeable": True}, "a" * 40)
    decision = readiness.evaluate(observation)
    assert decision.state == "pending"
    assert "Knowledge Receipt" in decision.description
    assert len(calls) == 1


@pytest.mark.parametrize(
    ("status", "conclusion"),
    [("queued", None), ("in_progress", None), ("completed", "failure"), ("completed", "cancelled")],
)
def test_reconcile_codeql_recovery_non_success_native_snapshot_stops_without_pr_reread_or_write(status, conclusion):
    head = "a" * 40
    checks = [
        {
            "id": 40,
            "name": "CodeQL",
            "head_sha": head,
            "app": {"id": codeql_bridge.NATIVE_APP},
            "status": status,
            "conclusion": conclusion,
        },
        {
            "id": 50,
            "name": "CodeQL",
            "head_sha": head,
            "app": {"id": codeql_bridge.ACTIONS_APP},
            "status": "completed",
            "conclusion": "failure",
            "details_url": "https://github.com/fafa33/Project-Hunter/actions/runs/60/job/70",
        },
    ]
    calls = []

    def request(method, path, body=None):
        calls.append((method, path))
        if path == "pulls/796":
            return {
                "state": "open",
                "head": {"sha": head, "repo": {"full_name": "fafa33/Project-Hunter"}},
                "base": {"ref": "main"},
                "merge_commit_sha": "",
            }
        if path.startswith("commits/") and "/check-runs" in path:
            return {"total_count": len(checks), "check_runs": checks}
        raise AssertionError((method, path))

    result = codeql_bridge.recover(request, 796, repository="fafa33/Project-Hunter", expected_head=head)
    assert result == "waiting"
    assert calls == [("GET", f"commits/{head}/check-runs?per_page=100&filter=latest")]


def test_readiness_rejects_truncated_exact_head_pages(monkeypatch):
    head = "b" * 40
    calls = []

    def request(method, path, payload=None):
        calls.append((method, path))
        return {"total_count": 2, "check_runs": [{"id": 42, "head_sha": head}]}

    _install_live_readiness_snapshot(monkeypatch, request=request)
    monkeypatch.setattr(readiness, "knowledge_receipt_check_bound", lambda *_args: ("success", "fixture"))
    observation = readiness.LiveReadinessObservation(501, {"draft": False, "mergeable": True}, head)
    assert observation.knowledge_receipt[0] == "pending"
    assert calls == [("GET", f"commits/{head}/check-runs?per_page=100&page=1&filter=all")]
