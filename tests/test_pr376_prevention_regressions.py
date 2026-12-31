from __future__ import annotations

import importlib
import json
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

import pytest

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
    state, description = governance.read_verified_upgrade_status("fafa33/Project-Hunter", "token", HEAD_A, 376)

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
    state, _description = governance.read_verified_upgrade_status("fafa33/Project-Hunter", "token", HEAD_A, 376)

    assert state == "missing"


@pytest.mark.parametrize(
    ("case", "expected"),
    [
        ("active_exception", "trusted workflow run evidence is unavailable (GitHubRequestError)."),
        ("run_exception", "trusted workflow run is unavailable (GitHubRequestError)."),
        ("unknown_state", "trusted candidate preflight validation=unknown."),
        ("unknown_conclusion", "trusted workflow conclusion=unknown."),
        ("known_state", "trusted candidate preflight validation=failure."),
        ("known_conclusion", "trusted workflow conclusion=timed_out."),
    ],
)
def test_trusted_proof_public_diagnostics_exclude_raw_data(monkeypatch, case: str, expected: str) -> None:
    marker = "PRIVATE_DIAGNOSTIC_MARKER"

    def fake_request(_repo, _token, _method, path, _payload=None):
        if path.startswith("commits/"):
            if case == "active_exception":
                return []
            state = marker if case == "unknown_state" else "failure" if case == "known_state" else "success"
            return [{**_trusted_status(376), "state": state}]
        if case in {"active_exception", "run_exception"}:
            raise transport.GitHubRequestError(marker, category="permanent", status_code=403)
        if path == f"actions/runs/{TRUSTED_RUN_ID}":
            conclusion = marker if case == "unknown_conclusion" else "timed_out"
            return {**_trusted_run(376), "conclusion": conclusion}
        raise AssertionError(path)

    monkeypatch.setattr(governance, "request_json", fake_request)
    state, description = governance.read_verified_upgrade_status("fafa33/Project-Hunter", "token", HEAD_A, 376)
    assert state == "failure"
    assert expected in description
    assert marker not in description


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
    assert published == [("success", "Exact-head governance admission passed.")]


def test_trusted_upgrade_separates_untrusted_execution_from_status_write() -> None:
    workflow = (
        Path(__file__).resolve().parents[1] / ".github" / "workflows" / "hunter-trusted-preflight-upgrade.yml"
    ).read_text(encoding="utf-8")

    assert "ref: ${{ github.event.pull_request.head.sha }}" in workflow
    assert "path: candidate" in workflow
    assert "validate-candidate candidate" in workflow
    assert "--run-candidate-gates candidate" in workflow
    assert "python scripts/hunter_pr_preflight.py --mode normal" not in workflow
    assert "cd candidate" not in workflow
    assert 'GITHUB_TOKEN: ""' in workflow
    assert "needs: validate-candidate" in workflow
    assert "statuses: write" in workflow
    assert "Hunter Trusted Preflight Upgrade / PR #" in workflow


@pytest.mark.parametrize("validation_attempt", [1, 2])
def test_m3_trusted_receipt_binds_job_attempt_and_digest(monkeypatch, validation_attempt) -> None:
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
        "validation_attempt": validation_attempt,
        "job_id": 9876,
        "conclusion": "success",
        "provenance": "github-actions-api",
    }
    digest = hashlib.sha256(json.dumps(claims, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    status = {
        **_trusted_status(376),
        "description": f"Trusted proof success; attempt=2; validation={validation_attempt}; job=9876; sha256={digest}",
    }
    job = {
        "id": 9876,
        "run_id": TRUSTED_RUN_ID,
        "run_attempt": validation_attempt,
        "name": "Trusted Candidate Preflight Validation",
        "status": "completed",
        "conclusion": "success",
    }

    total_count = 1
    jobs_path = (
        f"actions/runs/{TRUSTED_RUN_ID}/attempts/2/jobs?per_page=100"
        if validation_attempt == 2
        else f"actions/runs/{TRUSTED_RUN_ID}/jobs?per_page=100&filter=all"
    )

    def fake_request(_repo, _token, _method, path, _payload=None):
        if path.startswith("commits/"):
            return [status]
        if path == f"actions/runs/{TRUSTED_RUN_ID}":
            return run
        if path == jobs_path:
            return {"total_count": total_count, "jobs": [job]}
        raise AssertionError(path)

    monkeypatch.setattr(governance, "request_json", fake_request)
    assert governance.read_verified_upgrade_status("fafa33/Project-Hunter", "token", HEAD_A, 376)[0] == "success"
    base = "c" * 40
    run["head_repository"] = {"full_name": "fafa33/Project-Hunter"}
    run["pull_requests"][0]["base"] = {"ref": "main", "sha": base}
    assert governance.read_verified_upgrade_status("fafa33/Project-Hunter", "token", HEAD_A, 376, base)[0] == "success"
    assert (
        governance.read_verified_upgrade_status("fafa33/Project-Hunter", "token", HEAD_A, 376, "d" * 40)[0] == "failure"
    )
    status["description"] = status["description"].replace("attempt=2", "attempt=1")
    assert governance.read_verified_upgrade_status("fafa33/Project-Hunter", "token", HEAD_A, 376)[0] == "failure"
    status["description"] = status["description"].replace("attempt=1", "attempt=2").replace(digest, "0" * 64)
    assert governance.read_verified_upgrade_status("fafa33/Project-Hunter", "token", HEAD_A, 376)[0] == "failure"
    status["description"] = status["description"].replace("0" * 64, digest)
    total_count = 2
    assert governance.read_verified_upgrade_status("fafa33/Project-Hunter", "token", HEAD_A, 376)[0] == "failure"
    total_count = 1
    job["conclusion"] = "failure"
    assert governance.read_verified_upgrade_status("fafa33/Project-Hunter", "token", HEAD_A, 376)[0] == "failure"


def test_m3_trusted_publisher_receipt_is_checkout_free_and_job_bound() -> None:
    import yaml

    workflow = yaml.safe_load(
        (Path(__file__).parents[1] / ".github/workflows/hunter-trusted-preflight-upgrade.yml").read_text()
    )
    publisher = workflow["jobs"]["publish-proof"]
    assert publisher["permissions"]["actions"] == "read"
    assert publisher["permissions"]["statuses"] == "write"
    step = publisher["steps"][0]
    assert "actions/checkout" not in step.get("uses", "")
    assert "/attempts/{attempt}/jobs?per_page=100" in step["run"]
    assert "sha256=" in step["run"]
    assert "run_attempt" in step["run"]
    assert 'job.get("run_attempt") == attempt' in step["run"]


def test_trusted_publisher_waits_for_exact_attempt_terminal_evidence(monkeypatch) -> None:
    import io
    import time
    import urllib.request

    import pytest
    import yaml

    workflow = yaml.safe_load(
        (Path(__file__).parents[1] / ".github/workflows/hunter-trusted-preflight-upgrade.yml").read_text()
    )
    script = workflow["jobs"]["publish-proof"]["steps"][0]["run"].split("python - <<'PY'\n", 1)[1].rsplit("\nPY", 1)[0]
    for key, value in {
        "VALIDATION_RESULT": "success",
        "RUN_ID": "3760",
        "RUN_ATTEMPT": "2",
        "GH_REPO": "fafa33/Project-Hunter",
        "GITHUB_TOKEN": "test",
        "HEAD_SHA": HEAD_A,
        "PR_NUMBER": "376",
        "RUN_URL": "https://github.com/fafa33/Project-Hunter/actions/runs/3760",
    }.items():
        monkeypatch.setenv(key, value)
    old = {
        "name": "Trusted Candidate Preflight Validation",
        "run_id": 3760,
        "run_attempt": 1,
        "id": 11,
        "status": "completed",
        "conclusion": "success",
    }
    current = dict(old, run_attempt=2, id=12, status="in_progress", conclusion=None)
    done = dict(current, status="completed", conclusion="success")
    for snapshots, expected in [
        ([[old], [old, current], [old, done]], True),
        ([[old]] * 5, False),
        ([[old, current]] * 5, False),
        ([[old, dict(done, conclusion="failure")]], False),
        ([[done, done]], False),
    ]:
        reads = iter(snapshots)
        posts = []
        sleeps = []

        def fake_open(request, timeout, posts=posts, reads=reads):
            if request.get_method() == "POST":
                posts.append(json.loads(request.data))
                response = io.BytesIO(b"{}")
                response.status = 201
                return response
            assert request.full_url == (
                "https://api.github.com/repos/fafa33/Project-Hunter/actions/runs/3760/attempts/2/jobs?per_page=100"
            )
            jobs = next(reads)
            return io.BytesIO(json.dumps({"jobs": jobs, "total_count": len(jobs)}).encode())

        monkeypatch.setattr(urllib.request, "urlopen", fake_open)
        monkeypatch.setattr(time, "sleep", sleeps.append)
        if expected:
            exec(compile(script, "trusted-publisher", "exec"), {})
            assert len(posts) == 1
            assert "attempt=2; validation=2; job=12;" in posts[0]["description"]
            assert sleeps == [5, 5]
        else:
            with pytest.raises(RuntimeError):
                exec(compile(script, "trusted-publisher", "exec"), {})
            assert not posts
            assert len(sleeps) <= 4


@pytest.mark.parametrize("conclusion", ["success", "failure", "cancelled"])
def test_terminal_exact_head_run_without_published_proof_stays_blocked(monkeypatch, conclusion):
    seen = []

    def request(_repo, _token, method, path, _payload=None):
        seen.append((method, path))
        if path.startswith("commits/"):
            return []
        if path.startswith("actions/runs?"):
            return {"workflow_runs": [{**_trusted_run(376), "run_attempt": 2, "conclusion": conclusion}]}
        raise AssertionError(path)

    monkeypatch.setattr(governance, "request_json", request)
    state, reason = governance.read_verified_upgrade_status("fafa33/Project-Hunter", "token", HEAD_A, 376)
    assert state == "missing"
    assert "completed without a verified publication" in reason
    assert len(seen) == 2
    assert all(method == "GET" for method, _ in seen)


@pytest.mark.parametrize(
    "outcome",
    [
        "lost_response",
        "server_error_without_cooldown",
        "foreign_receipt",
        "stale_attempt",
        "foreign_head",
        "forbidden",
        "retry_after",
        "invalid_retry_after",
        "exhausted_core",
    ],
)
def test_trusted_publisher_fails_closed_without_a_confirmed_publication(monkeypatch, outcome):
    import io
    import urllib.error
    import urllib.request

    import yaml

    workflow = yaml.safe_load(
        (Path(__file__).parents[1] / ".github/workflows/hunter-trusted-preflight-upgrade.yml").read_text()
    )
    script = workflow["jobs"]["publish-proof"]["steps"][0]["run"].split("python - <<'PY'\n", 1)[1].rsplit("\nPY", 1)[0]
    for key, value in {
        "VALIDATION_RESULT": "success",
        "RUN_ID": "3760",
        "RUN_ATTEMPT": "2",
        "GH_REPO": "fafa33/Project-Hunter",
        "GITHUB_TOKEN": "fixture",
        "HEAD_SHA": HEAD_A,
        "PR_NUMBER": "376",
        "RUN_URL": "https://github.com/fafa33/Project-Hunter/actions/runs/3760",
    }.items():
        monkeypatch.setenv(key, value)
    verbs = []
    sent = {}

    def open_fixture(request, *, timeout):
        method = request.get_method()
        verbs.append(method)
        if method == "POST":
            sent.update(json.loads(request.data))
            if outcome == "forbidden":
                raise urllib.error.HTTPError(request.full_url, 403, "Forbidden", {}, None)
            http_headers = {
                "retry_after": {"Retry-After": "45"},
                "invalid_retry_after": {"retry-after": "invalid"},
                "exhausted_core": {"X-RateLimit-Resource": "core", "X-RateLimit-Remaining": "0"},
                "server_error_without_cooldown": {},
            }
            if outcome in http_headers:
                raise urllib.error.HTTPError(request.full_url, 503, "Unavailable", http_headers[outcome], None)
            raise TimeoutError("response was lost")
        if "/attempts/2/jobs?" in request.full_url:
            job = {
                "name": "Trusted Candidate Preflight Validation",
                "run_id": 3760,
                "run_attempt": 2,
                "id": 12,
                "status": "completed",
                "conclusion": "success",
            }
            return io.BytesIO(json.dumps({"jobs": [job], "total_count": 1}).encode())
        assert request.full_url == f"https://api.github.com/repos/fafa33/Project-Hunter/commits/{HEAD_A}/status"
        creator = (
            {"type": "Bot", "login": "foreign[bot]"}
            if outcome == "foreign_receipt"
            else {"type": "Bot", "login": "github-actions[bot]"}
        )
        row = {**sent, "creator": creator}
        if outcome == "stale_attempt":
            row["description"] = row["description"].replace("attempt=2", "attempt=1")
        sha = HEAD_B if outcome == "foreign_head" else HEAD_A
        return io.BytesIO(json.dumps({"sha": sha, "statuses": [row]}).encode())

    monkeypatch.setattr(urllib.request, "urlopen", open_fixture)
    # No status GET or second POST can upgrade an indeterminate response to proof.
    expected = (
        TimeoutError if outcome in {"lost_response", "foreign_receipt", "stale_attempt", "foreign_head"} else SystemExit
    )
    with pytest.raises(expected):
        exec(compile(script, "trusted-publisher", "exec"), {})
    assert verbs == ["GET", "POST"]


def test_trusted_publisher_composition_reports_redacted_403_and_does_not_post(monkeypatch, capsys):
    import io
    import urllib.error
    import urllib.request
    from email.message import Message

    import yaml

    path = Path(__file__).parents[1] / ".github/workflows/hunter-trusted-preflight-upgrade.yml"
    workflow = yaml.safe_load(path.read_text())
    publisher = workflow["jobs"]["publish-proof"]
    assert publisher["needs"] == "validate-candidate"
    assert len(publisher["steps"]) == 1
    script = publisher["steps"][0]["run"].split("python - <<'PY'\n", 1)[1].rsplit("\nPY", 1)[0]
    for key, value in {
        "VALIDATION_RESULT": "success",
        "RUN_ID": "3760",
        "RUN_ATTEMPT": "2",
        "GH_REPO": "fafa33/Project-Hunter",
        "GITHUB_TOKEN": "fixture-no-log",
    }.items():
        monkeypatch.setenv(key, value)
    verbs = []
    headers = Message()
    headers["X-RateLimit-Limit"] = "5000"
    headers["X-RateLimit-Remaining"] = "0"
    headers["X-RateLimit-Resource"] = "core"
    headers["X-Untrusted"] = "private-fixture"

    def deny(request, *, timeout):
        verbs.append(request.get_method())
        assert "/attempts/2/jobs?" in request.full_url
        raise urllib.error.HTTPError(
            request.full_url, 403, "Forbidden", headers, io.BytesIO(b'{"message":"private-fixture"}')
        )

    monkeypatch.setattr(urllib.request, "urlopen", deny)
    with pytest.raises(SystemExit) as error:
        exec(compile(script, "trusted-publisher", "exec"), {})
    assert error.value.code == 1
    assert verbs == ["GET"]
    output = capsys.readouterr().out
    assert "private-fixture" not in output and "fixture-no-log" not in output
    assert json.loads(output) == {
        "operation": "list_validation_jobs",
        "http_status": 403,
        "reason": "primary_rate_limit",
        "x-ratelimit-limit": 5000,
        "x-ratelimit-remaining": 0,
        "x-ratelimit-resource": "core",
    }


@pytest.mark.parametrize("first_failure", ["GET", "POST"])
def test_532_publisher_only_rerun_reuses_authenticated_validation(monkeypatch, first_failure):
    import io
    import urllib.error
    import urllib.request

    import yaml

    workflow = yaml.safe_load(
        (Path(__file__).parents[1] / ".github/workflows/hunter-trusted-preflight-upgrade.yml").read_text()
    )
    script = workflow["jobs"]["publish-proof"]["steps"][0]["run"].split("python - <<'PY'\n", 1)[1].rsplit("\nPY", 1)[0]
    for key, value in {
        "VALIDATION_RESULT": "success",
        "RUN_ID": "3760",
        "RUN_ATTEMPT": "1",
        "GH_REPO": "fafa33/Project-Hunter",
        "GITHUB_TOKEN": "fixture",
        "HEAD_SHA": HEAD_A,
        "PR_NUMBER": "376",
        "RUN_URL": "https://github.com/fafa33/Project-Hunter/actions/runs/3760",
    }.items():
        monkeypatch.setenv(key, value)
    old = {
        "name": "Trusted Candidate Preflight Validation",
        "run_id": 3760,
        "run_attempt": 1,
        "id": 11,
        "status": "completed",
        "conclusion": "success",
    }
    publisher = {
        "name": "Publish Exact-Head Trusted Upgrade Proof",
        "run_id": 3760,
        "run_attempt": 2,
        "id": 22,
        "status": "in_progress",
        "conclusion": None,
    }
    posts = []
    first = True

    def open_fixture(request, *, timeout):
        verb = request.get_method()
        if first and verb == first_failure:
            raise urllib.error.HTTPError(request.full_url, 403, "Forbidden", {}, None)
        if verb == "POST":
            posts.append(json.loads(request.data))
            response = io.BytesIO(b"{}")
            response.status = 201
            return response
        records = [old] if first else ([old, publisher] if "filter=all" in request.full_url else [publisher])
        return io.BytesIO(json.dumps({"jobs": records, "total_count": len(records)}).encode())

    monkeypatch.setattr(urllib.request, "urlopen", open_fixture)
    with pytest.raises(SystemExit):
        exec(compile(script, "trusted-publisher", "exec"), {})
    assert not posts
    first = False
    monkeypatch.setenv("RUN_ATTEMPT", "2")
    exec(compile(script, "trusted-publisher", "exec"), {})
    assert len(posts) == 1
    assert "attempt=2; validation=1; job=11;" in posts[0]["description"]
