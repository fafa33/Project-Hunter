from __future__ import annotations

import importlib
import json
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

candidate_controller = importlib.import_module("hunter_candidate_admission")
prevention = importlib.import_module("hunter_defect_prevention_preflight")
governance = importlib.import_module("hunter_governance_review_v2")
transport = importlib.import_module("hunter_github_transport")


HEAD_A = "a" * 40
HEAD_B = "b" * 40
TRUSTED_RUN_ID = 3760


def _trusted_status(pr_number: int) -> dict:
    return {
        "id": 11,
        "context": governance._upgrade_status_context(pr_number),
        "state": "success",
        "creator": {"login": governance.TRUSTED_STATUS_CREATOR, "type": "Bot"},
        "target_url": f"https://github.com/fafa33/Project-Hunter/actions/runs/{TRUSTED_RUN_ID}",
    }


def _trusted_run(pr_number: int) -> dict:
    return {
        "id": TRUSTED_RUN_ID,
        "name": governance.TRUSTED_UPGRADE_WORKFLOW_NAME,
        "path": governance.TRUSTED_UPGRADE_WORKFLOW_PATH,
        "event": "pull_request_target",
        "head_sha": HEAD_A,
        "status": "completed",
        "conclusion": "success",
        "pull_requests": [{"number": pr_number, "head": {"sha": HEAD_A}}],
    }


def _query_page(path: str) -> str:
    return parse_qs(urlparse(f"https://example.invalid/{path}").query).get("page", [""])[0]


def test_changed_path_detection_reads_later_pages(monkeypatch) -> None:
    seen: list[str] = []

    def fake_request(_repo, _token, _method, path, _payload=None):
        seen.append(path)
        page = _query_page(path)
        if page == "1":
            return [{"filename": f"docs/file-{index}.md"} for index in range(100)]
        if page == "2":
            return [{"filename": "scripts/hunter_pr_preflight.py"}]
        raise AssertionError(path)

    monkeypatch.setattr(governance, "request_json", fake_request)
    ok, paths, error = governance.read_pr_changed_paths("fafa33/Project-Hunter", "token", 376)

    assert ok is True
    assert error is None
    assert "scripts/hunter_pr_preflight.py" in paths
    assert any(_query_page(path) == "2" for path in seen)


def test_changed_path_detection_fails_closed_on_unreadable_later_page(monkeypatch) -> None:
    def fake_request(_repo, _token, _method, path, _payload=None):
        page = _query_page(path)
        if page == "1":
            return [{"filename": f"docs/file-{index}.md"} for index in range(100)]
        if page == "2":
            return {"message": "malformed"}
        raise AssertionError(path)

    monkeypatch.setattr(governance, "request_json", fake_request)
    ok, paths, error = governance.read_pr_changed_paths("fafa33/Project-Hunter", "token", 376)

    assert ok is False
    assert paths == ()
    assert "not a list" in str(error)


def test_trusted_upgrade_status_is_bound_to_exact_pr_context(monkeypatch) -> None:
    context = governance._upgrade_status_context(376)

    def fake_request(_repo, _token, _method, path, _payload=None):
        if f"commits/{HEAD_A}/statuses" in path:
            return [
                {"id": 10, "context": governance._upgrade_status_context(999), "state": "success"},
                {**_trusted_status(376), "context": context},
            ]
        if path == f"actions/runs/{TRUSTED_RUN_ID}":
            return _trusted_run(376)
        raise AssertionError(path)

    monkeypatch.setattr(governance, "request_json", fake_request)
    state, description = governance.read_trusted_upgrade_status("fafa33/Project-Hunter", "token", HEAD_A, 376)

    assert state == "success"
    assert "Exact-head trusted candidate preflight validation passed" in description


def test_wrong_pr_trusted_upgrade_status_cannot_authorize(monkeypatch) -> None:
    def fake_request(_repo, _token, _method, path, _payload=None):
        if path.startswith("actions/runs?"):
            # Issue #417 consults active runs once no status matches this PR.
            # There is none here, so the wrong-PR status remains the only
            # evidence and must still authorize nothing.
            return {"workflow_runs": []}
        return [
            {
                "id": 10,
                "context": governance._upgrade_status_context(999),
                "state": "success",
            }
        ]

    monkeypatch.setattr(governance, "request_json", fake_request)
    state, _description = governance.read_trusted_upgrade_status("fafa33/Project-Hunter", "token", HEAD_A, 376)

    assert state == "missing"


def test_protected_preflight_requires_exact_head_pr_bound_status(monkeypatch) -> None:
    requests: list[str] = []

    def fake_request(_repo, _token, _method, path, _payload=None):
        requests.append(path)
        if "pulls/376/files" in path:
            return [{"filename": "scripts/hunter_pr_preflight.py"}]
        if "contents/.hunter-preflight-mode" in path:
            return {"message": "Not Found"}
        if f"commits/{HEAD_A}/statuses" in path:
            return [{**_trusted_status(376), "id": 12}]
        if path == f"actions/runs/{TRUSTED_RUN_ID}":
            return _trusted_run(376)
        if "pulls/376/commits" in path:
            return [
                {
                    "sha": HEAD_A,
                    "committer": {"login": "fafa33"},
                    "commit": {"verification": {"verified": True, "reason": "valid"}},
                }
            ]
        # Trusted evidence the connector-ingress re-derivation reads: an ordinary
        # clone-capable candidate outside the connector namespace, carrying no
        # authorization receipt, so this case keeps testing exactly the
        # protected-preflight contract it was written for.
        if path.startswith("pulls/376"):
            return {"head": {"ref": "claude/clone-written", "sha": HEAD_A}, "base": {"ref": "main"}}
        if path.startswith("contents/.hunter/"):
            raise transport.GitHubRequestError("Not Found", category="permanent", status_code=404)
        raise AssertionError(path)

    monkeypatch.setattr(governance, "request_json", fake_request)
    # The Issue #412 pre-ready hostile review gate is a separate admission
    # prerequisite with its own regressions; stubbing it keeps this test on the
    # protected-preflight contract it was written for.
    monkeypatch.setattr(governance, "read_unresolved_review_threads", lambda *_args: ((), None))
    monkeypatch.setattr(governance, "verify_pre_ready_hostile_review", lambda *_args: ("success", "reviewed"))
    state, _description = governance.candidate_admission("fafa33/Project-Hunter", "token", HEAD_A, pr_number=376)

    assert state == "success"
    assert f"actions/runs/{TRUSTED_RUN_ID}" in requests


def test_unknown_code_write_path_is_rejected(monkeypatch, tmp_path) -> None:
    policy = {
        "version": 1,
        "code_write_paths": {
            "local_git_push": {
                "allowed": True,
                "required_boundary": ".githooks/pre-push",
            },
            "github_contents_api": {"allowed": False},
            "github_git_data_api": {"allowed": False},
            "api_only_agents": {"allowed_role": "read-review-metadata-only"},
            "github_graphql_api": {"allowed": True},
        },
        "review_progression": {
            "unadmitted_head_state": "draft",
            "ready_requires": "successful exact-head Hunter / Pre-PR Preflight",
            "auto_ready": False,
        },
    }
    path = tmp_path / "CODE_WRITE_POLICY.json"
    path.write_text(json.dumps(policy), encoding="utf-8")
    monkeypatch.setattr(prevention, "WRITE_POLICY_PATH", path)

    errors = prevention.validate_code_write_policy()

    assert any("unrecognized code-write paths" in error for error in errors)


def test_stale_candidate_admission_event_cannot_draft_newer_head(monkeypatch) -> None:
    initial = {
        "state": "open",
        "draft": False,
        "node_id": "PR_node",
        "base": {"ref": "main"},
        "head": {"sha": HEAD_A},
    }
    newer = {
        "state": "open",
        "draft": False,
        "node_id": "PR_node",
        "base": {"ref": "main"},
        "head": {"sha": HEAD_B},
    }
    reads = iter((initial, newer))
    converted: list[str] = []

    monkeypatch.setattr(candidate_controller.governance, "read_mergeability", lambda *_args: next(reads))
    monkeypatch.setattr(
        candidate_controller.governance,
        "candidate_admission",
        lambda *_args: ("failure", "blocked"),
    )
    monkeypatch.setattr(candidate_controller, "convert_to_draft", lambda _token, node_id: converted.append(node_id))

    assert (
        candidate_controller.enforce_candidate_admission(
            "fafa33/Project-Hunter", "token", 376, expected_head_sha=HEAD_A
        )
        == 0
    )
    assert converted == []


def test_trusted_candidate_runner_executes_immutable_gate_chain(monkeypatch, tmp_path) -> None:
    calls: list[tuple[str, ...]] = []

    def fake_run(command, *, cwd, env, check):
        assert cwd == tmp_path
        assert env["GITHUB_TOKEN"] == ""
        assert env["GH_TOKEN"] == ""
        assert check is False
        calls.append(tuple(command))
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(prevention.subprocess, "run", fake_run)

    assert prevention.run_candidate_quality_gates(tmp_path) == 0
    trusted_root = Path(prevention.__file__).resolve().parents[1]
    expected = [
        (
            (command[0], str(trusted_root / command[1]), *command[2:])
            if len(command) >= 2 and command[0] == "python" and command[1].startswith("scripts/")
            else command
        )
        for _name, command in prevention.TRUSTED_CANDIDATE_QUALITY_GATES
    ]
    assert calls == expected
    assert len(calls) == len(prevention.REQUIRED_PREFLIGHT_GATES)


def test_candidate_definition_rejects_dead_gate_tuple(tmp_path) -> None:
    workflow = tmp_path / ".github" / "workflows"
    scripts = tmp_path / "scripts"
    workflow.mkdir(parents=True)
    scripts.mkdir()
    (workflow / "hunter-pre-pr-preflight.yml").write_text(
        "run: python scripts/hunter_pr_preflight.py --mode normal\n",
        encoding="utf-8",
    )
    (scripts / "hunter_pr_preflight.py").write_text(
        "NORMAL_QUALITY_GATES = ()\n"
        'DEAD = (("Architecture Index Guard", ("python", "ignored.py")),)\n'
        "def run_preflight():\n"
        "    return 0\n",
        encoding="utf-8",
    )

    errors = prevention.validate_candidate_preflight_definition(tmp_path)

    assert any("NORMAL_QUALITY_GATES must match" in error for error in errors)
    assert any("does not execute NORMAL_QUALITY_GATES" in error for error in errors)


def test_candidate_workflow_ignores_conditional_or_documented_exit_zero(tmp_path) -> None:
    workflow = tmp_path / ".github" / "workflows"
    scripts = tmp_path / "scripts"
    workflow.mkdir(parents=True)
    scripts.mkdir()
    (workflow / "hunter-pre-pr-preflight.yml").write_text(
        "run: |\n"
        "  # example: exit 0\n"
        "  if false; then\n"
        "    exit 0\n"
        "  fi\n"
        "  python scripts/hunter_pr_preflight.py --mode normal\n",
        encoding="utf-8",
    )
    (scripts / "hunter_pr_preflight.py").write_text(
        "NORMAL_QUALITY_GATES = " + repr(prevention.TRUSTED_CANDIDATE_QUALITY_GATES) + "\n"
        "def run_quality_gates(gates):\n"
        "    return 0\n"
        "def run_preflight():\n"
        "    return run_quality_gates(NORMAL_QUALITY_GATES)\n",
        encoding="utf-8",
    )

    errors = prevention.validate_candidate_preflight_definition(tmp_path)

    assert not any("exit 0" in error for error in errors)


def test_governance_required_status_fails_when_candidate_is_unadmitted(monkeypatch) -> None:
    pr = {
        "state": "open",
        "base": {"ref": "main"},
        "head": {"sha": HEAD_A},
        "mergeable": True,
    }
    published: list[tuple[str, str]] = []
    monkeypatch.setattr(governance, "read_mergeability", lambda *_args: pr)
    monkeypatch.setattr(governance, "candidate_admission", lambda *_args: ("failure", "exact-head proof missing"))
    monkeypatch.setattr(
        governance,
        "publish",
        lambda _repo, _token, _sha, state, description: published.append((state, description)),
    )

    assert governance.review("fafa33/Project-Hunter", "token", 377) == 0
    assert published == [("failure", "exact-head proof missing")]


def test_governance_required_status_succeeds_only_after_admission(monkeypatch) -> None:
    pr = {
        "state": "open",
        "base": {"ref": "main"},
        "head": {"sha": HEAD_A},
        "mergeable": True,
    }
    published: list[tuple[str, str]] = []
    monkeypatch.setattr(governance, "read_mergeability", lambda *_args: pr)
    monkeypatch.setattr(governance, "candidate_admission", lambda *_args: ("success", "admitted"))
    monkeypatch.setattr(
        governance,
        "publish",
        lambda _repo, _token, _sha, state, description: published.append((state, description)),
    )

    assert governance.review("fafa33/Project-Hunter", "token", 377) == 0
    assert published == [
        ("success", "Exact-head candidate admission and current merge-state governance checks passed.")
    ]


def test_trusted_upgrade_separates_untrusted_execution_from_status_write() -> None:
    import yaml

    jobs = yaml.safe_load(
        (Path(__file__).parents[1] / ".github/workflows/hunter-trusted-preflight-upgrade.yml").read_text()
    )["jobs"]
    validator = jobs["validate-candidate"]
    assert all(value == "read" for value in validator["permissions"].values())
    candidate = next(step for step in validator["steps"] if step.get("with", {}).get("path") == "candidate")
    assert candidate["with"]["ref"] == "${{ needs.bind-inputs.outputs.merge_sha }}"
    assert candidate["with"]["persist-credentials"] is False
    gate = next(step for step in validator["steps"] if "--run-candidate-gates candidate" in step.get("run", ""))
    assert gate["env"]["GITHUB_TOKEN"] == gate["env"]["GH_TOKEN"] == ""
    assert any("--validate-candidate candidate" in step.get("run", "") for step in validator["steps"])
    publisher = jobs["publish-proof"]
    assert publisher["needs"] == ["bind-inputs", "validate-candidate"]
    assert publisher["permissions"]["statuses"] == "write"
    assert not any(step.get("with", {}).get("path") == "candidate" for step in publisher["steps"])
    assert not any("--run-candidate-gates" in step.get("run", "") for step in publisher["steps"])


def test_m3_trusted_receipt_binds_job_attempt_and_digest(monkeypatch) -> None:
    import hashlib

    run = {**_trusted_run(376), "run_attempt": 2}
    claims = {
        "schema": "hunter.trusted-candidate-outcome/1",
        "repository": "fafa33/Project-Hunter",
        "pr": 376,
        "head_sha": HEAD_A,
        "workflow": governance.TRUSTED_UPGRADE_WORKFLOW_PATH,
        "run_id": TRUSTED_RUN_ID,
        "run_attempt": 2,
        "validation_attempt": 1,
        "job_id": 9876,
        "conclusion": "success",
        "provenance": "github-actions-api",
    }
    digest = hashlib.sha256(json.dumps(claims, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    status = {
        **_trusted_status(376),
        "description": f"Trusted proof success; attempt=2; validation=1; job=9876; sha256={digest}",
    }
    job = {
        "id": 9876,
        "run_id": TRUSTED_RUN_ID,
        "run_attempt": 1,
        "name": "Trusted Candidate Preflight Validation",
        "status": "completed",
        "conclusion": "success",
    }

    def fake_request(_repo, _token, _method, path, _payload=None):
        if path.startswith("commits/"):
            return [status]
        if path == f"actions/runs/{TRUSTED_RUN_ID}":
            return run
        if path == f"actions/runs/{TRUSTED_RUN_ID}/jobs?per_page=100&filter=all":
            return {"total_count": 1, "jobs": [job]}
        raise AssertionError(path)

    monkeypatch.setattr(governance, "request_json", fake_request)
    assert governance.read_trusted_upgrade_status("fafa33/Project-Hunter", "token", HEAD_A, 376)[0] == "success"
    status["description"] = status["description"].replace("attempt=2", "attempt=1")
    assert governance.read_trusted_upgrade_status("fafa33/Project-Hunter", "token", HEAD_A, 376)[0] == "failure"
    status["description"] = status["description"].replace("attempt=1", "attempt=2").replace(digest, "0" * 64)
    assert governance.read_trusted_upgrade_status("fafa33/Project-Hunter", "token", HEAD_A, 376)[0] == "failure"
    status["description"] = status["description"].replace("0" * 64, digest)
    job["conclusion"] = "failure"
    assert governance.read_trusted_upgrade_status("fafa33/Project-Hunter", "token", HEAD_A, 376)[0] == "failure"


def test_m3_trusted_publisher_receipt_is_checkout_free_and_job_bound() -> None:
    """Publisher checks out only immutable trusted code, never candidate code."""
    import yaml

    publisher = yaml.safe_load(
        (Path(__file__).parents[1] / ".github/workflows/hunter-trusted-preflight-upgrade.yml").read_text()
    )["jobs"]["publish-proof"]
    assert publisher["permissions"]["actions"] == "read"
    assert publisher["permissions"]["statuses"] == "write"
    checkout = publisher["steps"][0]
    assert checkout["with"]["ref"] == "${{ github.workflow_sha }}"
    assert checkout["with"]["persist-credentials"] is False
    prepare = next(
        step for step in publisher["steps"] if step["name"] == "Prepare canonical bound outcome from GitHub facts"
    )
    assert "authority.prepare_bound_outcome(" in prepare["run"]
    assert 'int(os.environ["GITHUB_RUN_ID"])' in prepare["run"]
    assert 'int(os.environ["GITHUB_RUN_ATTEMPT"])' in prepare["run"]
    names = [step["name"] for step in publisher["steps"]]
    assert names.index("Persist immutable canonical bound outcome") < names.index("Publish exact-head PR-bound status")


def test_trusted_publisher_waits_for_exact_attempt_terminal_evidence(monkeypatch) -> None:
    import pytest

    binding = {
        "repository": "fafa33/Project-Hunter",
        "pr": 376,
        "head_sha": HEAD_A,
        "base_sha": "b" * 40,
        "merge_sha": "c" * 40,
        "merge_tree": "d" * 40,
        "merge_parents": ["b" * 40, HEAD_A],
        "control_sha": "e" * 40,
        "content_identity": "tree:" + "d" * 40,
    }
    for index, key in enumerate(
        (
            "definition_identity",
            "dependency_identity",
            "toolchain_identity",
            "environment_identity",
            "contract_identity",
            "tested_tree_digest",
            "workflow_definition_identity",
        ),
        1,
    ):
        binding[key] = str(index) * 64
    run = dict(_trusted_run(376), run_attempt=2)
    old = {
        "name": "Trusted Candidate Preflight Validation",
        "run_id": 3760,
        "run_attempt": 1,
        "id": 11,
        "status": "completed",
        "conclusion": "success",
    }
    current = dict(old, run_attempt=2, id=12, status="in_progress", conclusion=None)
    done = dict(
        current,
        status="completed",
        conclusion="success",
        steps=[{"name": "Execute immutable trusted gate chain against exact candidate", "conclusion": "success"}],
    )
    capture = dict(old, run_attempt=2, id=13, name="Capture Canonical Validation Inputs")
    publisher = dict(
        old,
        run_attempt=2,
        id=14,
        name="Publish Exact-Head Trusted Upgrade Proof",
        status="in_progress",
        conclusion=None,
    )
    cases = [
        ([[old], [old, current], [old, done]], True),
        ([[old]] * 5, False),
        ([[old, current]] * 5, False),
        ([[dict(done, conclusion="failure")]], False),
        ([[done, done]], False),
        ([[dict(done, steps=[])]], False),
    ]
    cases = [([[capture, publisher] + snapshot for snapshot in snapshots], expected) for snapshots, expected in cases]
    cases.extend(
        [
            ([[publisher, done], [capture, publisher, done]], True),
            ([[capture, done], [capture, publisher, done]], True),
            ([[publisher, done]] * 5, False),
            ([[capture, done]] * 5, False),
            ([[capture, capture, publisher, done]], False),
            ([[capture, publisher, publisher, done]], False),
        ]
    )
    for snapshots, expected in cases:
        reads = iter(snapshots)
        sleeps = []

        def request(_repo, _token, method, path, _payload=None, reads=reads, **_kwargs):
            assert method == "GET", "preparation must never publish before evidence is complete"
            if path == "actions/runs/3760":
                return run
            assert path == "actions/runs/3760/jobs?per_page=100&filter=all"
            jobs = next(reads)
            return {"total_count": len(jobs), "jobs": jobs}

        monkeypatch.setattr(governance, "request_json", request)
        monkeypatch.setattr(governance.time, "sleep", sleeps.append)
        if expected:
            record = governance.prepare_bound_outcome(
                binding, "fixture", run_id=3760, attempt=2, validation_result="success"
            )
            assert record["job_id"] == 12 and record["run_attempt"] == 2
            assert record["binding_job_id"] == 13 and record["publisher_job_id"] == 14
            assert record["conclusion"] == "success" and sleeps == [5] * (len(snapshots) - 1)
        else:
            with pytest.raises(ValueError):
                governance.prepare_bound_outcome(
                    binding, "fixture", run_id=3760, attempt=2, validation_result="success"
                )
            assert len(sleeps) <= 4
