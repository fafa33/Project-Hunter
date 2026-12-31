"""Adversarial security test suite for HMA-1 Phase 2 Remediation.

Verifies:
1. Candidate modifications to candidate scripts/hygiene checks CANNOT grant candidate admission.
2. Workflow and test changes require PR-bound trusted admission; actual proof-definition changes force fresh execution.
3. Ordinary tests or unrelated workflows may reuse only a valid exact-HEAD full proof inside the trusted lane.
4. Stale PR HEAD SHA is rejected during initial check and revalidation.
5. GitHub API errors and malformed payloads fail closed with 'failure'.
6. Forged candidate artifacts / status outputs cannot satisfy trusted admission.
7. Unprivileged candidate CI jobs carry no write permissions or secret injection.
8. Trusted validation definitions originate from default branch checkout.
9. Existing canonical readiness authority (hunter_merge_readiness_v2.py) remains unchanged.
"""

from pathlib import Path

import hunter_governance_review_v2 as governance
import hunter_merge_readiness_v2 as readiness
import hunter_preflight_reuse_decision as reuse_decision
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_hma1_unprivileged_ci_permissions_and_no_secret_injection():
    """Verify ci.yml enforces unprivileged execution (permissions: {}, no secrets/statuses: write)."""
    ci_path = REPO_ROOT / ".github" / "workflows" / "ci.yml"
    assert ci_path.exists(), "ci.yml must exist"

    with open(ci_path, encoding="utf-8") as f:
        ci_data = yaml.safe_load(f)

    assert ci_data.get("permissions") == {}, "Top-level permissions in ci.yml must be empty {}"

    quality_job = ci_data.get("jobs", {}).get("quality", {})
    assert quality_job, "quality job must exist in ci.yml"

    job_perms = quality_job.get("permissions", {})
    assert job_perms == {"actions": "read", "contents": "read"}, "Candidate quality job must have only read permissions"
    assert "secrets" not in str(quality_job), "Quality job must not receive secrets"


def test_hma1_trusted_validation_originates_from_default_branch():
    """Pin the trusted controller to the protected main event Base, not a mutable or candidate ref."""
    upgrade_path = REPO_ROOT / ".github" / "workflows" / "hunter-trusted-preflight-upgrade.yml"
    assert upgrade_path.exists(), "hunter-trusted-preflight-upgrade.yml must exist"

    with open(upgrade_path, encoding="utf-8") as f:
        upgrade_data = yaml.safe_load(f)

    validate_job = upgrade_data.get("jobs", {}).get("validate-candidate", {})
    steps = validate_job.get("steps", [])

    checkout_trusted = steps[0]
    assert upgrade_data[True]["pull_request_target"]["branches"] == ["main"]
    assert checkout_trusted.get("with", {}).get("ref") == "${{ github.event.pull_request.base.sha }}"
    assert checkout_trusted.get("with", {}).get("persist-credentials") is False
    assert "path" not in checkout_trusted["with"]
    checkout_candidate = steps[1]
    assert checkout_candidate["with"]["ref"] == "${{ github.event.pull_request.head.sha }}"
    assert checkout_candidate["with"]["path"] == "candidate"
    assert checkout_candidate["with"]["persist-credentials"] is False
    structure = next(step for step in steps if "--validate-candidate" in step.get("run", ""))
    assert structure["env"] == {
        "BASE_REF": "${{ github.event.pull_request.base.ref }}",
        "BASE_SHA": "${{ github.event.pull_request.base.sha }}",
        "HEAD_SHA": "${{ github.event.pull_request.head.sha }}",
    }


def test_hma1_candidate_script_tampering_cannot_grant_admission(monkeypatch):
    """Verify candidate modifications to candidate scripts (e.g. hunter_pr_preflight.py) do not bypass admission."""
    head_sha = "a" * 40
    pr_number = 999

    def mock_request_json(repository, token, method, path, payload=None):
        if f"pulls/{pr_number}/files" in path:
            if "page=1" in path or "page=" not in path:
                return [{"filename": "scripts/hunter_pr_preflight.py", "status": "modified", "blob_url": "url"}]
            return []
        if f"pulls/{pr_number}/commits" in path:
            return []
        if f"pulls/{pr_number}" in path:
            return {
                "number": pr_number,
                "state": "open",
                "head": {"sha": head_sha, "ref": "feature"},
                "base": {"ref": "main"},
            }
        if f"commits/{head_sha}/statuses" in path:
            return []  # No trusted upgrade status check
        if f"actions/runs?head_sha={head_sha}" in path:
            return {
                "workflow_runs": [
                    {
                        "id": 123,
                        "head_sha": head_sha,
                        "name": "Hunter / Pre-PR Preflight",
                        "path": ".github/workflows/hunter-pre-pr-preflight.yml",
                        "event": "push",
                        "status": "completed",
                        "conclusion": "success",
                    }
                ]
            }
        return {}

    monkeypatch.setattr(governance, "request_json", mock_request_json)

    status, message = governance.candidate_admission("fafa33/Project-Hunter", "token", head_sha, pr_number)
    assert status == "failure", "Must reject candidate editing preflight script without trusted upgrade proof"
    assert (
        "trusted preflight upgrade status is missing" in message
        or "protected preflight" in message
        or "admission blocked" in message
    )


def test_hma1_candidate_workflow_and_test_tampering_prevents_reuse():
    """Different contracts: protected admission is never narrowed by reuse eligibility."""
    for path in (
        ".github/workflows/ci.yml",
        ".github/workflows/hunter-pre-pr-preflight.yml",
        "scripts/hunter_github_contract.py",
        "tests/conftest.py",
        "tests/nested/conftest.py",
    ):
        assert reuse_decision.is_trusted_definition_path(path)
        assert governance.requires_trusted_preflight_admission(path)
    for path in (
        "tests/test_hma1_trusted_gate.py",
        ".github/workflows/hunter-governance-reconcile.yml",
        ".githooks/pre-push",
        "scripts/hunter_pre_push.py",
    ):
        assert not reuse_decision.is_trusted_definition_path(path)
        assert governance.requires_trusted_preflight_admission(path)


def test_hma1_stale_pr_head_sha_rejected(monkeypatch):
    """Verify candidate_admission rejects PR when current PR head SHA differs from requested evaluation HEAD."""
    head_sha = "a" * 40
    stale_sha = "b" * 40
    pr_number = 999

    def mock_request_json(repository, token, method, path, payload=None):
        if f"pulls/{pr_number}" in path:
            return {
                "number": pr_number,
                "state": "open",
                "head": {"sha": stale_sha, "ref": "feature"},
                "base": {"ref": "main"},
            }
        return {}

    monkeypatch.setattr(governance, "request_json", mock_request_json)

    status, message = governance.candidate_admission("fafa33/Project-Hunter", "token", head_sha, pr_number)
    assert status == "failure"
    assert "differs from evaluation HEAD" in message


def test_hma1_api_errors_and_malformed_payloads_fail_closed(monkeypatch):
    """Verify candidate_admission fails closed when GitHub API raises an exception or returns malformed payload."""
    head_sha = "a" * 40
    pr_number = 999

    def mock_request_json(repository, token, method, path, payload=None):
        raise RuntimeError("GitHub API connection timeout")

    monkeypatch.setattr(governance, "request_json", mock_request_json)

    status, message = governance.candidate_admission("fafa33/Project-Hunter", "token", head_sha, pr_number)
    assert status == "failure"
    assert "PR head SHA verification failed" in message


def test_hma1_forged_candidate_status_without_backed_run_rejected(monkeypatch):
    """Verify forged status checks without a backing GitHub Actions run are rejected."""
    head_sha = "a" * 40
    pr_number = 999

    def mock_request_json(repository, token, method, path, payload=None):
        if f"pulls/{pr_number}" in path:
            return {
                "number": pr_number,
                "state": "open",
                "head": {"sha": head_sha, "ref": "feature"},
                "base": {"ref": "main"},
            }
        if f"pulls/{pr_number}/files" in path:
            if "page=1" in path or "page=" not in path:
                return [{"filename": "scripts/hunter_pr_preflight.py", "status": "modified"}]
            return []
        if f"commits/{head_sha}/statuses" in path:
            return [
                {
                    "id": 1,
                    "context": f"Hunter Trusted Preflight Upgrade / PR #{pr_number}",
                    "state": "success",
                    "creator": {"login": "github-actions[bot]", "type": "Bot"},
                    "target_url": "https://github.com/fafa33/Project-Hunter/actions/runs/99999",
                }
            ]
        if "actions/runs/99999" in path:
            # Backing workflow run belongs to wrong head SHA or wrong path
            return {
                "id": 99999,
                "head_sha": "wrong_sha",
                "path": ".github/workflows/hunter-trusted-preflight-upgrade.yml",
                "event": "pull_request_target",
                "status": "completed",
                "conclusion": "success",
            }
        return {}

    monkeypatch.setattr(governance, "request_json", mock_request_json)

    status, message = governance.read_verified_upgrade_status("fafa33/Project-Hunter", "token", head_sha, pr_number)
    assert status == "failure"
    assert "trusted preflight status head SHA mismatch" in message or "mismatch" in message or "blocked" in message


def test_hma1_head_sha_recheck_detects_concurrent_push(monkeypatch):
    """Verify candidate_admission detects if PR head changes during validation recheck."""
    head_sha = "a" * 40
    new_sha = "c" * 40
    pr_number = 999
    call_count = 0
    base_sha = "b" * 40
    proof_reads = []

    monkeypatch.setattr(governance, "read_unresolved_review_threads", lambda *args, **kwargs: ([], None))
    monkeypatch.setattr(governance, "verify_code_write_ingress_provenance", lambda *args, **kwargs: ("success", "ok"))
    monkeypatch.setattr(governance, "verify_pre_ready_hostile_review", lambda *args, **kwargs: ("success", "ok"))
    monkeypatch.setattr(governance, "read_head_preflight_mode", lambda *_a: ("absent", None))
    monkeypatch.setattr(governance, "_governance_policy_admission", lambda *_a, **_kw: ("success", "ok"))
    monkeypatch.setattr(
        governance, "read_verified_upgrade_status", lambda *_a: proof_reads.append(_a) or ("success", "trusted")
    )

    def mock_request_json(repository, token, method, path, payload=None):
        nonlocal call_count
        if f"pulls/{pr_number}" in path and "files" not in path and "commits" not in path:
            call_count += 1
            if call_count == 1:
                return {
                    "number": pr_number,
                    "state": "open",
                    "head": {"sha": head_sha, "ref": "feature-branch"},
                    "base": {"ref": "main", "sha": base_sha},
                }
            return {
                "number": pr_number,
                "state": "open",
                "head": {"sha": new_sha, "ref": "feature-branch"},
                "base": {"ref": "main", "sha": base_sha},
            }
        if f"pulls/{pr_number}/files" in path:
            if "page=1" in path or "page=" not in path:
                return [{"filename": "src/app.py", "status": "modified"}]
            return []
        if f"actions/runs?head_sha={head_sha}" in path:
            return {
                "workflow_runs": [
                    {
                        "id": 123,
                        "head_sha": head_sha,
                        "head_branch": "feature-branch",
                        "name": "Hunter / Pre-PR Preflight",
                        "path": ".github/workflows/hunter-pre-pr-preflight.yml",
                        "event": "push",
                        "status": "completed",
                        "conclusion": "success",
                        "actor": {"login": "dev"},
                    }
                ]
            }
        return {}

    monkeypatch.setattr(governance, "request_json", mock_request_json)

    status, message = governance.candidate_admission("fafa33/Project-Hunter", "token", head_sha, pr_number)
    assert status == "failure"
    assert "head changed during validation" in message
    assert call_count == 2 and not proof_reads


def test_hma1_canonical_readiness_evaluate_smoke():
    """Verify hunter_merge_readiness_v2.py remains the canonical readiness authority."""
    readiness_script = REPO_ROOT / "scripts" / "hunter_merge_readiness_v2.py"
    assert readiness_script.exists()

    from dataclasses import replace

    observation = readiness.StaticReadinessObservation(
        knowledge_receipt=("success", "no verified applicable receipt obligation"),
        review_authority=("VALID_AGENT_REVIEW", "approved"),
        candidate_admission=("success", "preflight passed"),
        issue_acceptance=("success", "ACCEPTANCE_NOT_GOVERNED: no Issue is registered."),
        codeql_evidence=("success", "verified fixture security evidence"),
        check_runs=(
            {"name": "Quality Gates", "status": "completed", "conclusion": "success"},
            {"name": "dependency-review", "status": "completed", "conclusion": "success"},
            {"name": "CodeQL", "status": "completed", "conclusion": "success"},
        ),
    )
    result = readiness.evaluate(observation)
    assert result.state == "success"
    assert "Required PR checks pass; main SonarCloud not assessed;" in result.description
    assert readiness.evaluate(replace(observation, codeql_evidence=("pending", "processing"))).state == "pending"
    assert readiness.evaluate(replace(observation, codeql_evidence=("failure", "security finding"))).state == "failure"


def test_trusted_gate_runner_does_not_execute_candidate_script_paths(monkeypatch, tmp_path):
    import hunter_defect_prevention_preflight as prevention

    candidate = tmp_path / "candidate"
    candidate.mkdir()
    seen = []

    class Completed:
        returncode = 0

    def capture(command, **kwargs):
        seen.append((command, kwargs))
        return Completed()

    monkeypatch.setattr(prevention, "trusted_lane_problem", lambda _opts: None)
    monkeypatch.setattr(prevention.subprocess, "run", capture)
    assert prevention.run_candidate_quality_gates(candidate) == 0
    trusted_root = Path(prevention.__file__).resolve().parents[1]
    for command, options in seen:
        assert options["cwd"] == candidate
        assert options["env"]["GITHUB_TOKEN"] == ""
        if command[0] == "python" and len(command) > 1:
            assert Path(command[1]).is_absolute()
            assert Path(command[1]).is_relative_to(trusted_root / "scripts")


def test_protected_changed_path_forces_fresh_decision(monkeypatch, tmp_path):
    sha = "a" * 40
    monkeypatch.setattr(
        governance,
        "request_json",
        lambda *_args, **_kwargs: {"head": {"sha": sha}, "base": {"sha": "b" * 40}},
    )
    monkeypatch.setattr(
        governance,
        "read_pr_changed_paths",
        lambda *_args: (True, ("tests/nested/conftest.py",), None),
    )

    def no_reuse(*_args, **_kwargs):
        raise AssertionError("protected definitions must not invoke proof reuse")

    monkeypatch.setattr(reuse_decision.reuse, "resolve", no_reuse)
    reusable, reason = reuse_decision.decide(
        tmp_path, head_sha=sha, repository="fafa33/Project-Hunter", pr_number=602, token="token"
    )
    assert reusable is False
    assert "trusted validation definition" in reason


def test_malformed_pr_payloads_fail_closed(monkeypatch):
    for payload in (None, {}, {"head": {}}, {"head": "invalid"}):
        monkeypatch.setattr(governance, "request_json", lambda *_args, _payload=payload, **_kwargs: _payload)
        status, message = governance.candidate_admission("fafa33/Project-Hunter", "token", "a" * 40, 602)
        assert status == "failure"
        assert "malformed" in message or "verification failed" in message or "differs" in message


def test_candidate_reachable_workflow_permission_boundary():
    """Every pull_request workflow must have explicit, non-privileged permissions."""
    for path in sorted((REPO_ROOT / ".github/workflows").glob("*.yml")):
        source = path.read_text(encoding="utf-8")
        if "  pull_request:" not in source:
            continue
        data = yaml.safe_load(source)
        inherited = data.get("permissions")
        for job_name, job in data.get("jobs", {}).items():
            effective = job.get("permissions", inherited)
            assert isinstance(effective, dict), f"{path.name}/{job_name}: missing permissions"
            forbidden = {
                key
                for key, value in effective.items()
                if value == "write" and not (path.name == "dependency-review.yml" and key == "pull-requests")
            }
            assert not forbidden, f"{path.name}/{job_name}: candidate-reachable privileged permissions {forbidden}"


def test_hma1_trusted_proof_rechecks_pr_head_after_proof(monkeypatch):
    head_sha = "a" * 40
    calls = {"pr": 0}
    base_sha = "c" * 40
    proof_reads = []

    def request(_repository, _token, method, path, payload=None):
        if method == "GET" and path == "pulls/999":
            calls["pr"] += 1
            return {
                "head": {"sha": "b" * 40 if calls["pr"] >= 3 else head_sha, "ref": "feature"},
                "base": {"ref": "main", "sha": base_sha},
            }
        return {}

    monkeypatch.setattr(governance, "request_json", request)
    monkeypatch.setattr(governance, "verify_code_write_ingress_provenance", lambda *_a, **_k: ("success", "ok"))
    monkeypatch.setattr(
        governance, "read_pr_changed_paths", lambda *_a, **_k: (True, ["scripts/hunter_github_contract.py"], None)
    )
    monkeypatch.setattr(governance, "read_unresolved_review_threads", lambda *_a, **_k: ((), None))
    monkeypatch.setattr(governance, "verify_pre_ready_hostile_review", lambda *_a, **_k: ("success", "ok"))
    monkeypatch.setattr(governance, "read_head_preflight_mode", lambda *_a: ("absent", None))
    monkeypatch.setattr(governance, "_governance_policy_admission", lambda *_a, **_kw: ("success", "ok"))

    def proof(repository, token, head, pr, base):
        proof_reads.append((head, pr, base))
        return "success", "trusted"

    monkeypatch.setattr(governance, "read_verified_upgrade_status", proof)
    state, message = governance.candidate_admission("fafa33/Project-Hunter", "token", head_sha, 999)
    assert state == "failure"
    assert "head changed" in message
    assert calls["pr"] == 3
    assert proof_reads == [(head_sha, 999, base_sha)]


def test_issue_606_conflicting_exact_run_attempt_snapshots_fail_closed():
    import hunter_validation_reuse as reuse

    sha = "a" * 40
    run = {
        "id": 101,
        "run_attempt": 2,
        "head_sha": sha,
        "name": reuse.PRE_PR_WORKFLOW_NAME,
        "path": reuse.PRE_PR_WORKFLOW_PATH,
        "event": "push",
        "status": "completed",
        "conclusion": "success",
    }
    conflicting = dict(run, conclusion="failure")
    selected, reason = reuse.trusted_branch_preflight_run([run, conflicting], sha)
    assert selected is None
    assert "conflicting" in reason


def test_issue_606_aba_never_accepts_different_exact_head():
    import hunter_validation_reuse as reuse

    sha_a, sha_b = "a" * 40, "b" * 40
    run = {
        "id": 101,
        "run_attempt": 1,
        "head_sha": sha_a,
        "name": reuse.PRE_PR_WORKFLOW_NAME,
        "path": reuse.PRE_PR_WORKFLOW_PATH,
        "event": "push",
        "status": "completed",
        "conclusion": "success",
    }
    assert reuse.trusted_branch_preflight_run([run], sha_b)[0] is None
    assert reuse.trusted_branch_preflight_run([run], sha_a)[0] == run


def test_issue_606_new_attempt_supersedes_old_success():
    import hunter_validation_reuse as reuse

    sha = "a" * 40
    base = {
        "id": 111,
        "head_sha": sha,
        "name": reuse.PRE_PR_WORKFLOW_NAME,
        "path": reuse.PRE_PR_WORKFLOW_PATH,
        "event": "push",
        "status": "completed",
        "conclusion": "success",
    }
    old = dict(base, run_attempt=1)
    new = dict(base, run_attempt=2, status="in_progress", conclusion=None)
    selected, reason = reuse.trusted_branch_preflight_run([old, new], sha)
    assert selected == new
    assert "in_progress" in reason


def test_issue_606_same_attempt_duplicate_identical_record_is_safe():
    import hunter_validation_reuse as reuse

    sha = "a" * 40
    run = {
        "id": 111,
        "run_attempt": 2,
        "head_sha": sha,
        "name": reuse.PRE_PR_WORKFLOW_NAME,
        "path": reuse.PRE_PR_WORKFLOW_PATH,
        "event": "push",
        "status": "completed",
        "conclusion": "success",
    }
    selected, reason = reuse.trusted_branch_preflight_run([run, dict(run)], sha)
    assert selected == run
    assert reason == ""


def test_852_structural_step_binds_actual_protected_base_and_candidate_head(tmp_path, monkeypatch):
    import os
    import subprocess

    root = tmp_path / "trusted"
    candidate = root / "candidate"
    root.mkdir()
    candidate.mkdir()

    def commit(root, message):
        subprocess.run(["git", "init", "-q"], cwd=root, check=True)
        subprocess.run(
            [
                "git",
                "-c",
                "user.name=Fixture",
                "-c",
                "user.email=fixture@example.invalid",
                "-c",
                "commit.gpgsign=false",
                "-c",
                "core.hooksPath=/dev/null",
                "commit",
                "-q",
                "--allow-empty",
                "-m",
                message,
            ],
            cwd=root,
            check=True,
        )
        return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip()

    base_sha = commit(root, "protected base")
    head_sha = commit(candidate, "candidate head")
    workflow = yaml.safe_load((REPO_ROOT / ".github/workflows/hunter-trusted-preflight-upgrade.yml").read_text())
    step = next(
        s for s in workflow["jobs"]["validate-candidate"]["steps"] if "--validate-candidate" in s.get("run", "")
    )
    # Execute only the binding prelude, before the existing trusted validator.
    # This never executes a candidate file, and fixture commits cannot publish.
    prelude = step["run"].split("python scripts/hunter_defect_prevention_preflight.py", 1)[0]
    for base_ref, base, head, expected in (
        ("main", base_sha, head_sha, True),
        ("feature", base_sha, head_sha, False),
        ("main", "f" * 40, head_sha, False),
        ("main", base_sha, "f" * 40, False),
        ("main", head_sha, base_sha, False),
    ):
        env = dict(os.environ, BASE_REF=base_ref, BASE_SHA=base, HEAD_SHA=head)
        result = subprocess.run(["bash", "-c", prelude], cwd=root, env=env, check=False)
        assert (result.returncode == 0) is expected


def test_852_ordinary_tests_reuse_requires_valid_same_head_proof(monkeypatch, tmp_path):
    import hunter_validation_reuse as reuse

    sha = "a" * 40
    base = "b" * 40
    path = "tests/test_hma1_trusted_gate.py"
    assert governance.requires_trusted_preflight_admission(path)
    monkeypatch.setattr(governance, "request_json", lambda *_a, **_kw: {"head": {"sha": sha}, "base": {"sha": base}})
    monkeypatch.setattr(governance, "read_pr_changed_paths", lambda *_a: (True, (path,), None))
    for evidence in (False, True):

        def resolve(_root, evidence=evidence, **kwargs):
            assert kwargs["head_sha"] == sha
            return reuse.ReuseDecision(evidence, "verified exact-head full proof" if evidence else "missing proof")

        monkeypatch.setattr(reuse_decision.reuse, "resolve", resolve)
        outcome, _ = reuse_decision.decide(
            tmp_path, head_sha=sha, repository="fafa33/Project-Hunter", pr_number=602, token="fixture"
        )
        assert outcome is evidence
