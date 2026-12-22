"""Exact-head asynchronous CodeQL evidence and bounded canonical recovery."""

from __future__ import annotations

import copy
import importlib

import pytest

HEAD = "a" * 40
MERGE = "b" * 40
REPO = "fafa33/Project-Hunter"


def module():
    spec = importlib.util.find_spec("hunter_codeql_bridge")
    assert spec is not None, "CodeQL has no persistent asynchronous evidence lifecycle"
    return importlib.import_module("hunter_codeql_bridge")


class API:
    def __init__(self):
        self.calls = []
        self.pr = {
            "number": 796,
            "state": "open",
            "draft": False,
            "head": {"sha": HEAD, "repo": {"full_name": REPO}},
            "base": {"ref": "main"},
            "merge_commit_sha": MERGE,
        }
        self.native = {
            "id": 40,
            "name": "CodeQL",
            "head_sha": HEAD,
            "app": {"id": 57789},
            "status": "queued",
            "conclusion": None,
        }
        self.bridge = {
            "id": 50,
            "name": "CodeQL",
            "head_sha": HEAD,
            "app": {"id": 15368},
            "status": "completed",
            "conclusion": "failure",
            "details_url": f"https://github.com/{REPO}/actions/runs/60/job/70",
        }
        self.checks = [self.native, self.bridge]
        self.analyses = []
        self.languages = ["python", "actions"]
        self.by_ref = None
        self.analysis_run = {
            "id": 80,
            "head_sha": HEAD,
            "head_repository": {"full_name": REPO},
            "event": "dynamic",
            "path": "dynamic/github-code-scanning/codeql",
            "status": "completed",
            "conclusion": "success",
            "run_attempt": 1,
        }
        self.analysis_jobs = [
            {
                "id": 81 + i,
                "run_id": 80,
                "run_attempt": 1,
                "head_sha": HEAD,
                "name": f"Analyze ({language})",
                "status": "completed",
                "conclusion": "success",
            }
            for i, language in enumerate(self.languages)
        ]
        self.incomplete_jobs = False
        self.markers = []
        self.run = {
            "id": 60,
            "head_sha": HEAD,
            "head_repository": {"full_name": REPO},
            "event": "pull_request",
            "path": ".github/workflows/codeql-default-setup-bridge.yml",
            "status": "completed",
            "conclusion": "failure",
            "run_attempt": 1,
        }
        self.job = {
            "id": 70,
            "run_id": 60,
            "run_attempt": 1,
            "name": "CodeQL",
            "status": "completed",
            "conclusion": "failure",
            "steps": [{"name": "CodeQL evidence: pending", "conclusion": "failure"}],
        }
        self.unavailable = False
        self.race = False

    def ready(self):
        self.native.update(status="completed", conclusion="success")
        self.checks.extend(
            {
                "id": job["id"],
                "name": job["name"],
                "head_sha": HEAD,
                "status": "completed",
                "conclusion": "success",
                "app": {"id": 15368},
                "details_url": f"https://github.com/{REPO}/actions/runs/80/job/{job['id']}",
            }
            for job in self.analysis_jobs
        )

        self.analyses = [
            {
                "id": i + 1,
                "commit_sha": HEAD,
                "ref": "refs/pull/796/head",
                "tool": {"name": "CodeQL"},
                "category": "/language:" + language,
                "error": "",
                "rules_count": 10,
            }
            for i, language in enumerate(self.languages)
        ]

    def __call__(self, method, path, body=None):
        self.calls.append((method, path, body))
        if self.unavailable:
            raise OSError("infrastructure unavailable")
        if path == "pulls/796":
            value = copy.deepcopy(self.pr)
            if self.race and len([c for c in self.calls if c[1] == path]) > 1:
                value["head"]["sha"] = "c" * 40
            return value
        if path.startswith("commits/") and "/check-runs" in path:
            return {"total_count": len(self.checks), "check_runs": copy.deepcopy(self.checks)}
        if path.startswith("code-scanning/analyses"):
            if self.by_ref is not None:
                from urllib.parse import parse_qs

                ref = parse_qs(path.split("?", 1)[1])["ref"][0]
                return copy.deepcopy(self.by_ref.get(ref, []))
            from urllib.parse import parse_qs

            page = int(parse_qs(path.split("?", 1)[1]).get("page", ["1"])[0])
            return copy.deepcopy(self.analyses[(page - 1) * 100 : page * 100])
        if path == "code-scanning/default-setup":
            raise module().transport.GitHubRequestError(
                "workflow token has no Administration read", category="permanent", status_code=403
            )
        if path == "actions/runs/80":
            return copy.deepcopy(self.analysis_run)
        if path == "actions/runs/80/attempts/1/jobs?per_page=100":
            return {
                "total_count": len(self.analysis_jobs) + int(self.incomplete_jobs),
                "jobs": copy.deepcopy(self.analysis_jobs),
            }
        if path == "actions/runs/60":
            return copy.deepcopy(self.run)
        if path == "actions/jobs/70":
            return copy.deepcopy(self.job)
        if path.startswith("commits/") and "/status?" in path:
            latest = {m["context"]: m for m in self.markers}
            page = int(path.rsplit("page=", 1)[1])
            values = list(latest.values())
            return {"total_count": len(values), "statuses": copy.deepcopy(values[(page - 1) * 100 : page * 100])}
        if path.startswith("statuses/") and method == "POST":
            self.markers.append({**body, "creator": {"login": "github-actions[bot]"}})
            return {}
        if path.startswith("actions/jobs/") and path.endswith("/rerun") and method == "POST":
            self.run["status"] = "queued"
            return {}
        raise AssertionError((method, path))


def observe(api):
    return module().observe(api, 796, repository=REPO, expected_head=HEAD)


def test_delayed_processing_is_pending_and_bounded():
    api = API()
    result = observe(api)
    assert result.state == "pending"
    assert len(api.calls) <= 4
    assert not any(c[0] != "GET" for c in api.calls)


def test_processing_after_deadline_converges_through_existing_recovery_once():
    m = module()
    api = API()
    assert observe(api).state == "pending"
    assert m.recover(api, 796, repository=REPO, expected_head=HEAD) == "waiting"
    api.ready()
    assert m.recover(api, 796, repository=REPO, expected_head=HEAD) == "requested"
    assert m.recover(api, 796, repository=REPO, expected_head=HEAD) == "waiting"
    assert sum(c[1] == "actions/jobs/70/rerun" for c in api.calls) == 1


@pytest.mark.parametrize("commit", ["c" * 40, ""])
def test_wrong_or_missing_head_analysis_never_satisfies_security(commit):
    api = API()
    api.ready()
    for item in api.analyses:
        item["commit_sha"] = commit
    assert observe(api).state == "pending"


def test_partial_processing_does_not_authorize_success():
    api = API()
    api.ready()
    api.analyses.pop()
    assert observe(api).state == "pending"


@pytest.mark.parametrize("kind", ["analysis", "security", "execution"])
def test_actual_failure_remains_failure(kind):
    api = API()
    api.ready()
    if kind == "analysis":
        api.analyses[0]["error"] = "analysis execution failed"
    elif kind == "security":
        api.native["conclusion"] = "failure"
    else:
        api.analysis_jobs[0]["conclusion"] = "failure"
    assert observe(api).state == "failure"


def test_unavailable_infrastructure_is_pending_without_retry():
    api = API()
    api.unavailable = True
    assert observe(api).state == "pending"
    assert len(api.calls) == 1


def test_untrusted_native_check_is_not_security_authority():
    api = API()
    api.ready()
    api.native["app"]["id"] = 999
    assert observe(api).state == "pending"


def test_api_budget_for_available_evidence_is_explicit():
    api = API()
    api.ready()
    assert observe(api).state == "success"
    assert len(api.calls) == 6


def test_head_race_blocks_recovery_mutation():
    m = module()
    api = API()
    api.ready()
    api.race = True
    assert m.recover(api, 796, repository=REPO, expected_head=HEAD) == "stale"
    assert not any(c[1] == "actions/jobs/70/rerun" for c in api.calls)


def test_same_proof_does_not_retry_an_unchanged_failure():
    m = module()
    api = API()
    api.ready()
    assert m.recover(api, 796, repository=REPO, expected_head=HEAD) == "requested"
    api.run["status"] = "completed"
    api.run["run_attempt"] = api.job["run_attempt"] = 2
    assert m.recover(api, 796, repository=REPO, expected_head=HEAD) == "unchanged"
    assert sum(c[1] == "actions/jobs/70/rerun" for c in api.calls) == 1


def test_workflow_pending_is_non_success_and_verified_state_is_required(tmp_path, monkeypatch):
    import os
    import subprocess
    from pathlib import Path
    from urllib.parse import urlsplit

    import yaml

    m = module()
    api = API()
    root = Path(__file__).resolve().parents[1]
    steps = yaml.safe_load((root / m.WORKFLOW).read_text())["jobs"]["codeql"]["steps"]
    observation = next((s for s in steps if s.get("id") == "evidence"), None)
    assert observation is not None, "workflow must consume the bounded observer"
    assert "hunter_codeql_bridge.py" in observation["run"]

    def request(**kwargs):
        url = urlsplit(kwargs["url"])
        path = url.path.split("/repos/" + REPO + "/", 1)[1]
        if url.query:
            path += "?" + url.query
        return api(kwargs["method"], path)

    monkeypatch.setattr(m.transport, "request_rest_json", request)
    monkeypatch.setenv("GITHUB_TOKEN", "scoped-workflow-token")
    output = tmp_path / "output"
    output.touch()
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path))
    assert m.main(["--repository", REPO, "--pr", "796", "--head", HEAD, "--github-output"]) == 0
    assert output.read_text() == "state=pending\n"
    pending = next((s for s in steps if s.get("name") == m.PENDING_STEP), None)
    assert pending is not None and "steps.evidence.outputs.state" in pending["if"]
    assert subprocess.run(["bash", "-c", pending["run"]], env=os.environ.copy()).returncode != 0
    api.ready()
    output.write_text("")
    assert m.main(["--repository", REPO, "--pr", "796", "--head", HEAD, "--github-output"]) == 0
    assert output.read_text() == "state=success\n"


def test_recovery_is_wired_into_existing_trusted_event_and_schedule():
    from pathlib import Path

    import yaml

    root = Path(__file__).resolve().parents[1]
    source = (root / ".github/workflows/hunter-governance-reconcile.yml").read_text()
    workflow = yaml.safe_load(source)
    events = workflow.get("on", workflow.get(True))
    assert "CodeQL" in events["workflow_run"]["workflows"]
    assert "CodeQL default setup bridge" not in events["workflow_run"]["workflows"]
    assert '== "dynamic/github-code-scanning/codeql"' in source
    assert '== "success"' in source
    assert events["schedule"] == [{"cron": "3,18,33,48 * * * *"}]
    assert workflow["permissions"]["actions"] == "write"
    assert "hunter_codeql_bridge.py --recover" in source
    assert "refs/heads/" not in str(events.get("pull_request_target", {}))
    # Keep the trust boundary and permit only the proven no-op agent handoff
    # to be skipped. CodeQL completion and scheduled recovery must still enter.
    condition = workflow["jobs"]["reconcile"]["if"]
    assert condition.startswith("github.ref == format('refs/heads/{0}', github.event.repository.default_branch)")
    assert "github.event.workflow_run.name == 'Hunter / Issue Agent Reconcile'" in condition
    assert "github.event.workflow_run.conclusion != 'success'" in condition
    assert "github.event.workflow_run.name == 'Hunter Governance Review'" in condition
    assert "github.event.workflow_run.event == 'workflow_run'" in condition
    assert "github.event.workflow_run.path == '.github/workflows/hunter-governance-review.yml'" in condition
    assert "!github.event.workflow_run.pull_requests[1].number" in condition


def test_completed_bridge_never_reexecutes_analysis_or_reads_processing_history():
    m = module()
    api = API()
    api.bridge.update(status="completed", conclusion="success")
    assert m.recover(api, 796, repository=REPO, expected_head=HEAD) == "complete"
    assert not any(c[0] != "GET" or c[1].startswith("code-scanning/") for c in api.calls)


@pytest.mark.parametrize("change", ["run-id", "job-id", "workflow", "repository", "attempt"])
def test_foreign_recovery_identity_cannot_dispatch(change):
    m = module()
    api = API()
    api.ready()
    if change == "run-id":
        api.run["id"] = 61
    elif change == "job-id":
        api.job["id"] = 71
    elif change == "workflow":
        api.run["path"] = ".github/workflows/other.yml"
    elif change == "repository":
        api.run["head_repository"]["full_name"] = "foreign/repo"
    else:
        api.job["run_attempt"] = 9
    assert m.recover(api, 796, repository=REPO, expected_head=HEAD) != "requested"
    assert not any(c[1] == "actions/jobs/70/rerun" for c in api.calls)


def test_authenticated_pending_bridge_is_pending_in_live_readiness(monkeypatch):
    import hunter_merge_readiness_v2 as readiness

    api = API()
    monkeypatch.setattr(readiness, "request_json", api)
    monkeypatch.setattr(readiness, "REPO", REPO)
    live = readiness.LiveReadinessObservation(796, api.pr, HEAD)
    assert live.codeql_evidence[0] == "pending"
    checks = tuple(
        {"id": i, "name": name, "status": "completed", "conclusion": "success"}
        for i, name in enumerate(readiness.REQUIRED_CHECKS)
    )
    checks = tuple(dict(c, conclusion="failure") if c["name"] == "CodeQL" else c for c in checks)
    decision = readiness.evaluate(
        readiness.StaticReadinessObservation(
            knowledge_receipt=("success", "verified"), check_runs=checks, codeql_evidence=live.codeql_evidence
        )
    )
    assert decision.state == "pending", decision


def test_readiness_does_not_hide_unrelated_bridge_failure(monkeypatch):
    import hunter_merge_readiness_v2 as readiness

    api = API()
    api.ready()
    api.job["steps"] = [{"name": "Unexpected application failure", "conclusion": "failure"}]
    monkeypatch.setattr(readiness, "request_json", api)
    monkeypatch.setattr(readiness, "REPO", REPO)
    live = readiness.LiveReadinessObservation(796, api.pr, HEAD)
    assert live.codeql_evidence is None


def test_native_security_failure_vetoes_successful_bridge_in_readiness(monkeypatch):
    import hunter_merge_readiness_v2 as readiness

    api = API()
    api.ready()
    api.native["conclusion"] = "failure"
    api.bridge["conclusion"] = "success"
    monkeypatch.setattr(readiness, "request_json", api)
    monkeypatch.setattr(readiness, "REPO", REPO)
    live = readiness.LiveReadinessObservation(796, api.pr, HEAD)
    assert live.codeql_evidence[0] == "failure"
    decision = readiness.evaluate(
        readiness.StaticReadinessObservation(
            knowledge_receipt=("success", "verified"), codeql_evidence=live.codeql_evidence
        )
    )
    assert decision.state == "failure", decision


def test_unacknowledged_recovery_intent_can_resume_without_repeating_executed_attempt():
    m = module()
    api = API()
    api.ready()
    result = observe(api)
    api.markers = [
        {
            "context": "hunter-codeql-recovery/60",
            "state": "pending",
            "description": f"attempt=1;proof={result.digest}",
            "creator": {"login": "github-actions[bot]"},
        }
    ]
    assert m.recover(api, 796, repository=REPO, expected_head=HEAD) == "requested"
    api.run.update(status="completed", run_attempt=2)
    api.job["run_attempt"] = 2
    assert m.recover(api, 796, repository=REPO, expected_head=HEAD) == "unchanged"
    assert sum(c[1].endswith("/rerun") for c in api.calls) == 1


def test_status_history_does_not_exhaust_recovery_snapshot():
    m = module()
    api = API()
    api.ready()
    api.markers = [{"context": "irrelevant", "state": "success"} for _ in range(120)]
    assert m.recover(api, 796, repository=REPO, expected_head=HEAD) == "requested"
    assert any("/status?" in c[1] for c in api.calls)


def test_interruption_before_dispatch_does_not_permanently_consume_proof():
    m = module()
    api = API()
    api.ready()
    interrupted = False

    def interrupted_api(method, path, body=None):
        nonlocal interrupted
        if path.endswith("/rerun") and not interrupted:
            interrupted = True
            raise OSError("request did not reach GitHub")
        return api(method, path, body)

    assert m.recover(interrupted_api, 796, repository=REPO, expected_head=HEAD) == "waiting"
    assert m.recover(interrupted_api, 796, repository=REPO, expected_head=HEAD) == "requested"


@pytest.mark.parametrize("kind", ["application", "foreign-event"])
def test_only_authenticated_pending_observation_can_be_recovered(kind):
    m = module()
    api = API()
    api.ready()
    if kind == "application":
        api.job["steps"] = [{"name": "Real execution failure", "conclusion": "failure"}]
    else:
        api.run["event"] = "workflow_dispatch"
    assert m.recover(api, 796, repository=REPO, expected_head=HEAD) == "waiting"
    assert not any(c[0] == "POST" for c in api.calls)


@pytest.mark.parametrize("kind", ["deadline", "rate-limit", "malformed"])
def test_unavailable_evidence_fails_closed_without_retry_or_mutation(kind):
    m = module()
    calls = []

    def unavailable(method, path, body=None):
        calls.append((method, path))
        if kind == "deadline":
            raise m.transport.RequestDeadlineExceeded("bounded operation expired")
        if kind == "rate-limit":
            raise m.transport.GitHubRequestError("rate limit", category="transient", status_code=429)
        return []

    assert m.observe(unavailable, 796, repository=REPO, expected_head=HEAD).state == "pending"
    assert len(calls) == 1 and calls[0][0] == "GET"


@pytest.mark.parametrize(
    "status,conclusion,expected",
    [
        ("queued", None, "pending"),
        ("in_progress", None, "pending"),
        ("completed", "cancelled", "pending"),
        ("completed", "timed_out", "failure"),
        ("completed", "action_required", "failure"),
        ("completed", "success", "success"),
    ],
)
def test_processed_sarif_cannot_bypass_native_security_verdict(monkeypatch, status, conclusion, expected):
    import hunter_merge_readiness_v2 as readiness

    api = API()
    api.ready()
    api.native.update(status=status, conclusion=conclusion)
    api.bridge.update(status="completed", conclusion="success")
    assert observe(api).state == expected
    monkeypatch.setattr(readiness, "request_json", api)
    monkeypatch.setattr(readiness, "REPO", REPO)
    live = readiness.LiveReadinessObservation(796, api.pr, HEAD)
    if expected != "success":
        assert live.codeql_evidence[0] == expected
    else:
        assert live.codeql_evidence is None


def test_partial_head_does_not_hide_complete_current_merge_evidence():
    api = API()
    api.ready()
    partial = copy.deepcopy(api.analyses[:1])
    complete = copy.deepcopy(api.analyses)
    for record in complete:
        record.update(commit_sha=MERGE, ref="refs/pull/796/merge", id=record["id"] + 100)
    api.by_ref = {"refs/pull/796/head": partial, "refs/pull/796/merge": complete}
    assert observe(api).state == "success"
    assert len(api.calls) == 6


def test_trusted_recovery_has_read_permission_for_code_scanning():
    from pathlib import Path

    import yaml

    root = Path(__file__).resolve().parents[1]
    workflow = yaml.safe_load((root / ".github/workflows/hunter-governance-reconcile.yml").read_text())
    assert workflow["permissions"]["security-events"] == "read"
    readiness = yaml.safe_load((root / ".github/workflows/hunter-merge-readiness.yml").read_text())
    assert readiness["permissions"]["security-events"] == "read"
    assert "checks" not in workflow["permissions"] or workflow["permissions"]["checks"] != "write"


def test_missing_consumption_status_cannot_retry_an_executed_attempt():
    m = module()
    api = API()
    api.ready()
    assert m.recover(api, 796, repository=REPO, expected_head=HEAD) == "requested"
    api.run.update(status="completed", run_attempt=2)
    api.job["run_attempt"] = 2
    api.markers = []  # eventual-consistency read omits the already written marker
    assert m.recover(api, 796, repository=REPO, expected_head=HEAD) == "waiting"
    assert sum(c[1].endswith("/rerun") for c in api.calls) == 1


def test_stale_prior_proof_marker_cannot_repeat_newer_consumed_proof():
    m = module()
    api = API()
    api.ready()
    assert m.recover(api, 796, repository=REPO, expected_head=HEAD) == "requested"
    prior = copy.deepcopy(api.markers[-1])
    api.run.update(status="completed", run_attempt=2)
    api.job["run_attempt"] = 2
    api.native["id"] += 1
    assert m.recover(api, 796, repository=REPO, expected_head=HEAD) == "requested"
    api.run.update(status="completed", run_attempt=3)
    api.job["run_attempt"] = 3
    api.markers = [prior]
    assert m.recover(api, 796, repository=REPO, expected_head=HEAD) == "waiting"
    assert sum(c[1].endswith("/rerun") for c in api.calls) == 2


def test_interrupted_intent_accepts_refreshed_proof_on_original_unexecuted_attempt():
    m = module()
    api = API()
    api.ready()
    original = observe(api)
    api.markers = [
        {
            "context": "hunter-codeql-recovery/60",
            "state": "pending",
            "description": f"attempt=1;proof={original.digest}",
            "creator": {"login": "github-actions[bot]"},
        }
    ]
    api.native["id"] += 1
    assert m.recover(api, 796, repository=REPO, expected_head=HEAD) == "requested"
    api.run.update(status="completed", run_attempt=2)
    api.job["run_attempt"] = 2
    assert m.recover(api, 796, repository=REPO, expected_head=HEAD) == "unchanged"
    assert sum(c[1].endswith("/rerun") for c in api.calls) == 1


def test_workflow_token_uses_authenticated_generated_jobs_without_administration():
    api = API()
    api.ready()
    assert observe(api).state == "success"
    assert not any(c[1] == "code-scanning/default-setup" for c in api.calls)
    assert any(c[1] == "actions/runs/80/attempts/1/jobs?per_page=100" for c in api.calls)
    from pathlib import Path

    import yaml

    root = Path(__file__).resolve().parents[1]
    workflow = yaml.safe_load((root / module().WORKFLOW).read_text())
    assert workflow["permissions"]["actions"] == "read"
    assert workflow["permissions"]["checks"] == "read"
    assert "administration" not in workflow["permissions"]


@pytest.mark.parametrize("kind", ["path", "event", "repository", "head", "job-head", "job-attempt", "incomplete"])
def test_category_closure_rejects_foreign_or_incomplete_generated_job_metadata(kind):
    api = API()
    api.ready()
    if kind == "path":
        api.analysis_run["path"] = ".github/workflows/candidate.yml"
    elif kind == "event":
        api.analysis_run["event"] = "pull_request"
    elif kind == "repository":
        api.analysis_run["head_repository"]["full_name"] = "foreign/repo"
    elif kind == "head":
        api.analysis_run["head_sha"] = "c" * 40
    elif kind == "job-head":
        api.analysis_jobs[0]["head_sha"] = "c" * 40
    elif kind == "job-attempt":
        api.analysis_jobs[0]["run_attempt"] = 2
    else:
        api.incomplete_jobs = True
    assert observe(api).state == "pending"


def test_cli_cannot_choose_arbitrary_workflow_output_path(tmp_path, monkeypatch):
    m = module()
    victim = tmp_path / "outside-output"
    victim.write_text("unchanged")
    monkeypatch.setenv("GITHUB_TOKEN", "fixture-only")
    monkeypatch.setattr(m, "observe", lambda *_a, **_kw: m.Observation("success", "fixture proof"))
    with pytest.raises(SystemExit) as stopped:
        m.main(["--repository", REPO, "--pr", "796", "--github-output", str(victim)])
    assert stopped.value.code == 2
    assert victim.read_text() == "unchanged"


@pytest.mark.parametrize("kind", ["outside", "symlink", "missing-root"])
def test_output_environment_must_be_contained_in_trusted_runner_root(tmp_path, monkeypatch, kind):
    m = module()
    root = tmp_path / "runner-temp"
    root.mkdir()
    victim = tmp_path / "outside-output"
    victim.write_text("unchanged")
    target = victim
    if kind == "symlink":
        target = root / "output-link"
        target.symlink_to(victim)
    monkeypatch.setenv("GITHUB_TOKEN", "fixture-only")
    monkeypatch.setenv("GITHUB_OUTPUT", str(target))
    monkeypatch.setenv("RUNNER_TEMP", str(root))
    monkeypatch.delenv("GITHUB_WORKSPACE", raising=False)
    if kind == "missing-root":
        monkeypatch.delenv("RUNNER_TEMP")
    monkeypatch.setattr(m, "observe", lambda *_a, **_kw: m.Observation("success", "fixture proof"))
    with pytest.raises(SystemExit) as stopped:
        m.main(["--repository", REPO, "--pr", "796", "--github-output"])
    assert stopped.value.code == 2
    assert victim.read_text() == "unchanged"


@pytest.mark.parametrize(
    "kind", ["valid", "foreign-head", "foreign-attempt", "foreign-app", "foreign-pr", "missing-check", "unknown-job"]
)
def test_generated_category_closure_with_knowledge_receipt(kind):
    api = API()
    api.languages.append("javascript-typescript")
    api.analysis_jobs.append({**api.analysis_jobs[0], "id": 83, "name": "Analyze (javascript-typescript)"})
    api.ready()
    job = {**api.analysis_jobs[0], "id": 84, "name": "Hunter Knowledge Receipt / PR #796", "steps": []}
    check = {
        "id": 84,
        "name": job["name"],
        "head_sha": HEAD,
        "app": {"id": 15368},
        "external_id": f"knowledge-receipt:v1:796:{HEAD}",
        "details_url": f"https://github.com/{REPO}/runs/84",
    }
    api.analysis_jobs.append(job)
    if kind != "missing-check":
        api.checks.append(check)
    if kind == "foreign-head":
        job["head_sha"] = "c" * 40
    elif kind == "foreign-attempt":
        job["run_attempt"] = 2
    elif kind == "foreign-app":
        check["app"]["id"] = 1
    elif kind == "foreign-pr":
        check["external_id"] = f"knowledge-receipt:v1:999:{HEAD}"
    elif kind == "unknown-job":
        job["name"] = "Unknown"
    assert observe(api).state == ("success" if kind == "valid" else "pending")


def test_full_history_page_does_not_hide_current_category_closure():
    api = API()
    api.ready()
    api.analyses.extend(dict(api.analyses[0], id=1000 + i, commit_sha="c" * 40) for i in range(98))
    assert observe(api).state == "success"


def test_obsolete_head_error_does_not_veto_complete_merge():
    api = API()
    api.ready()
    complete = [dict(r, commit_sha=MERGE, id=r["id"] + 100) for r in api.analyses]
    api.analyses[0]["error"] = "obsolete failure"
    api.by_ref = {"refs/pull/796/head": api.analyses, "refs/pull/796/merge": complete}
    assert observe(api).state == "success"


def test_bridge_only_real_failure_is_not_pending(monkeypatch):
    import hunter_merge_readiness_v2 as readiness

    api = API()
    api.checks = [api.bridge]
    api.job["steps"] = [{"name": "Unexpected application failure", "conclusion": "failure"}]
    monkeypatch.setattr(readiness, "request_json", api)
    monkeypatch.setattr(readiness, "REPO", REPO)
    assert readiness.LiveReadinessObservation(796, api.pr, HEAD).codeql_evidence is None


def test_bridge_bounded_wait_converges_without_false_failure(monkeypatch):
    m = module()
    states = iter([m.Observation("pending", "processing"), m.Observation("success", "verified")])
    monkeypatch.setattr(m, "observe", lambda *a, **k: next(states))
    sleeps = []
    monkeypatch.setattr(m.time, "sleep", sleeps.append)
    result = m.observe_with_wait(None, 796, repository=REPO, expected_head=HEAD, attempts=3)
    assert result.state == "success"
    assert sleeps == [20]


def test_bridge_bounded_wait_never_masks_failure_or_exhaustion(monkeypatch):
    m = module()
    for state, expected_calls in [("failure", 1), ("pending", 3)]:
        calls = []
        monkeypatch.setattr(
            m, "observe", lambda *a, calls=calls, state=state, **k: calls.append(1) or m.Observation(state, state)
        )
        monkeypatch.setattr(m.time, "sleep", lambda _: None)
        assert m.observe_with_wait(None, 796, repository=REPO, expected_head=HEAD, attempts=3).state == state
        assert len(calls) == expected_calls


def test_recovery_core_reserve_applies_only_before_first_mutation(monkeypatch):
    m = module()
    monkeypatch.setenv("GITHUB_TOKEN", "synthetic-only")
    monkeypatch.setenv("GITHUB_REF", "refs/heads/main")
    calls = []

    def fetch(**kwargs):
        calls.append((kwargs["method"], kwargs.get("core_reserve", 0)))
        return {}

    def recover(api, number, *, repository, expected_head):
        api("GET", f"pulls/{number}")
        api("POST", f"statuses/{expected_head}", {})
        api("GET", f"pulls/{number}")
        api("POST", "actions/jobs/42/rerun", {})
        return "fixture"

    monkeypatch.setattr(m.transport, "request_rest_json", fetch)
    monkeypatch.setattr(m, "recover", recover)
    assert m.main(["--repository", REPO, "--pr", "796", "--head", HEAD, "--recover", "--core-reserve", "12"]) == 0
    assert calls == [("GET", 12), ("POST", 0), ("GET", 0), ("POST", 0)]


def test_scoped_codeql_dispatch_is_single_pr_and_cannot_fall_into_sweep(tmp_path):
    import os
    import subprocess
    from pathlib import Path

    import yaml

    root = Path(__file__).resolve().parents[1]
    workflow = yaml.safe_load((root / ".github/workflows/hunter-governance-reconcile.yml").read_text())
    events = workflow.get("on", workflow.get(True))
    inputs = events["workflow_dispatch"]["inputs"]
    assert inputs["codeql_pr"]["type"] == inputs["codeql_head"]["type"] == "string"
    steps = workflow["jobs"]["reconcile"]["steps"]
    recovery = next(s for s in steps if s.get("id") == "scoped_codeql")
    refresh = next(s for s in steps if s.get("id") == "reconcile")
    assert recovery["if"].endswith("(inputs.codeql_pr != '' || inputs.codeql_head != '')")
    assert refresh["if"] == "steps.scoped_codeql.outcome == 'skipped'"
    args = tmp_path / "args"
    fake = tmp_path / "python"
    fake.write_text('#!/bin/bash\nprintf "%s\\n" "$@" > "$ARGS"\n')
    fake.chmod(0o700)
    env = {**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}", "ARGS": str(args), "GITHUB_REPOSITORY": REPO}
    for pr, head in [("847", ""), ("", HEAD), ("847", "../../main"), ("08", HEAD)]:
        result = subprocess.run(["bash", "-c", recovery["run"]], env={**env, "CODEQL_PR": pr, "CODEQL_HEAD": head})
        assert result.returncode != 0 and not args.exists()
    subprocess.run(
        ["bash", "-c", recovery["run"]],
        env={**env, "CODEQL_PR": "847", "CODEQL_HEAD": HEAD},
        check=True,
    )
    assert args.read_text().splitlines() == [
        "scripts/hunter_codeql_bridge.py",
        "--recover",
        "--repository",
        REPO,
        "--pr",
        "847",
        "--head",
        HEAD,
    ]


def test_bridge_workflow_observes_once_and_pending_is_not_green():
    from pathlib import Path

    import yaml

    root = Path(__file__).resolve().parents[1]
    steps = yaml.safe_load((root / module().WORKFLOW).read_text())["jobs"]["codeql"]["steps"]
    observe_step = next(s for s in steps if s.get("id") == "evidence")
    assert "--wait" not in observe_step["run"]
    assert next(s for s in steps if s["name"] == module().PENDING_STEP)["run"] == "exit 75"


def test_native_finishes_while_bridge_job_is_still_running():
    m = module()
    api = API()
    api.ready()
    api.bridge.update(status="in_progress", conclusion=None)
    assert m.recover(api, 796, repository=REPO, expected_head=HEAD) == "waiting"
    assert not any(c[0] != "GET" for c in api.calls)
    api.bridge.update(status="completed", conclusion="failure")
    assert m.recover(api, 796, repository=REPO, expected_head=HEAD) == "requested"
    assert sum(c[1] == "actions/jobs/70/rerun" for c in api.calls) == 1
