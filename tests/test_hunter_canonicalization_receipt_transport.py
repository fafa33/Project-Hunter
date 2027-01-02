"""Canonicalization Reader/Writer receipt, recovery and transport contracts.

No full tracked-tree origin_repo fixture belongs to this functional package.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

import canonicalization_test_support as support
import hunter_canonicalization_candidate_pr as candidate_pr
import pytest
from canonicalization_test_support import (
    BASE,
    HEAD,
    ReadOnlyRun,
    _assert_reader_only,
    _git,
    _handoff_fixture,
    _observation,
    _read_plan,
)
from test_hunter_canonicalization_candidate_pr import origin_repo as origin_repo


def test_reader_import_does_not_initialize_writer_workspace():
    """The read-only entry never loads the actual Writer workspace backend."""
    import os

    root = Path(__file__).resolve().parents[1]
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; import hunter_canonicalization_reader; "
            "assert 'hunter_canonicalization_candidate_pr' not in sys.modules; "
            "assert 'hunter_pre_ready_review' not in sys.modules; "
            "import hunter_canonicalization_candidate_pr; "
            "assert 'hunter.automation.workspace_sqlite_backend' not in sys.modules; "
            "assert 'hunter.automation.workspace_authority' not in sys.modules",
        ],
        cwd=root,
        env={**os.environ, "PYTHONPATH": f"{root / 'src'}:{root / 'scripts'}", "PYTHONDONTWRITEBYTECODE": "1"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_reader_orphan_and_fetch_failure_without_writer(tmp_path, monkeypatch):
    # Minimal actual Git history, no credentials and no full test-fixture clone.
    origin = tmp_path / "origin.git"
    seed = tmp_path / "seed"
    seed.mkdir()
    origin.mkdir()
    _git(["init", "-q", "--bare", "-b", "main"], cwd=origin)
    _git(["init", "-q", "-b", "main"], cwd=seed)
    _git(["config", "user.email", "fixture@example.invalid"], cwd=seed)
    _git(["config", "user.name", "Fixture"], cwd=seed)
    for rel in (candidate_pr.REGISTRY_RELATIVE_PATH, candidate_pr.DISPOSITIONS_RELATIVE_PATH):
        path = seed / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(rel, path)
    _git(["add", "."], cwd=seed)
    _git(["commit", "-q", "-m", "seed"], cwd=seed)
    _git(["remote", "add", "origin", str(origin)], cwd=seed)
    _git(["push", "-q", "origin", "main"], cwd=seed)
    base_tip = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=seed, text=True).strip()
    branch = candidate_pr.ACTIVE_BRANCH_PREFIX + base_tip[:16]
    _git(["checkout", "-b", branch], cwd=seed)
    path = seed / candidate_pr.REGISTRY_RELATIVE_PATH
    path.write_text(path.read_text() + "\n")
    _git(["add", str(path)], cwd=seed)
    _git(["commit", "-q", "-m", "knowledge delta"], cwd=seed)
    _git(["push", "-q", "origin", branch], cwd=seed)
    recorder = ReadOnlyRun()
    kwargs = dict(pr=201, head=HEAD, base=BASE, observations=[], repo=str(origin), repo_root=seed, read_only=True)
    plan = json.loads(candidate_pr.propose(**kwargs, run=recorder))
    assert plan["state"] == "PENDING_ORPHAN" and plan["branch"] == branch
    assert not any("push" in c or c[:3] == ["gh", "pr", "create"] for c in recorder.calls)
    assert json.loads(candidate_pr.propose(**kwargs, run=ReadOnlyRun(source_merged=False)))["state"] == "DEFERRED"

    class FailedFetch(ReadOnlyRun):
        def __call__(self, command):
            if "fetch" in command and branch == command[-1]:
                raise subprocess.CalledProcessError(1, command, output="", stderr="Permission denied")
            return super().__call__(command)

    with pytest.raises(candidate_pr.CanonicalizationCandidatePrError, match="fetch dedicated branch"):
        candidate_pr.propose(**kwargs, run=FailedFetch())
    # No legacy writer entry through the hosted CLI or by omitting the flag.
    obs = tmp_path / "observations.json"
    obs.write_text("[]")
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    # The hosted Reader path boundary is itself a separate fail-closed guard.
    assert candidate_pr.main(["--pr", "201", "--head", HEAD, "--base", BASE, "--observations", str(obs)]) == 2
    monkeypatch.chdir(tmp_path)
    assert candidate_pr.main(["--pr", "201", "--head", HEAD, "--base", BASE, "--observations", obs.name]) == 1


def test_handoff_receives_verified_archive_and_rejects_tamper(tmp_path):
    raw = json.dumps([_observation(201)]).encode()
    plan = {
        "state": "PENDING_DELTA",
        "source_pr": 201,
        "head": HEAD,
        "base": BASE,
        "main": "c" * 40,
        "branch": "fix/hunter-canonicalization-" + "c" * 16,
        "previous_sha": None,
        "existing_pr": None,
        "planning_base": "c" * 40,
        "observations_sha256": candidate_pr._canonical_digest(json.loads(raw)),
        "registry_sha256": "a" * 64,
        "dispositions_sha256": "b" * 64,
        "planned_registry_sha256": "c" * 64,
        "planned_dispositions_sha256": "b" * 64,
        "raw_disposition_delta": False,
        "integrated_proposal_ids": ["proposal"],
    }
    manifest, payload, meta, run, api = _handoff_fixture(plan, raw, "c" * 40)
    received, observations, archive = candidate_pr.receive_handoff(8001, api=api)
    assert received == manifest and observations == json.loads(raw) and archive == payload
    meta["digest"] = "sha256:" + "0" * 64
    with pytest.raises(candidate_pr.CanonicalizationCandidatePrError, match="digest"):
        candidate_pr.receive_handoff(8001, api=api)
    import hashlib

    meta["digest"] = "sha256:" + hashlib.sha256(payload).hexdigest()
    run["conclusion"] = "failure"
    with pytest.raises(candidate_pr.CanonicalizationCandidatePrError, match="run"):
        candidate_pr.receive_handoff(8001, api=api)
    run["conclusion"] = "success"
    run["event"] = "workflow_dispatch"
    run["head_branch"] = "untrusted-candidate"
    with pytest.raises(candidate_pr.CanonicalizationCandidatePrError, match="run"):
        candidate_pr.receive_handoff(8001, api=api)


def test_handoff_prepare_restart_and_duplicate_bytes(tmp_path, monkeypatch):
    # Real stable content snapshots: independent prepare is re-derived; interruption
    # after one file is recovered only if remaining bytes are exactly old/new.
    old = {
        "docs/DEFECT_REGISTRY.json": b"old registry\n",
        "docs/REVIEWER_FINDING_DISPOSITIONS.json": b"old dispositions\n",
    }
    new = {
        "docs/DEFECT_REGISTRY.json": b"new registry bytes\n",
        "docs/REVIEWER_FINDING_DISPOSITIONS.json": b"new dispositions bytes\n",
    }
    for rel, data in old.items():
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
    original = candidate_pr._atomic_evidence_write
    calls = []

    def interrupt(path, data):
        calls.append(path)
        if len(calls) == 2:
            raise OSError("simulated termination")
        original(path, data)

    monkeypatch.setattr(candidate_pr, "_atomic_evidence_write", interrupt)
    with pytest.raises(OSError, match="termination"):
        candidate_pr.prepare_knowledge_bytes(tmp_path, old, new)
    monkeypatch.setattr(candidate_pr, "_atomic_evidence_write", original)
    assert candidate_pr.prepare_knowledge_bytes(tmp_path, old, new) == "PREPARED"
    assert candidate_pr.prepare_knowledge_bytes(tmp_path, old, new) == "ALREADY_PREPARED"
    assert all((tmp_path / rel).read_bytes() == data for rel, data in new.items())
    (tmp_path / next(iter(old))).write_bytes(b"foreign modification")
    with pytest.raises(candidate_pr.CanonicalizationCandidatePrError, match="different"):
        candidate_pr.prepare_knowledge_bytes(tmp_path, old, new)


def test_handoff_receipt_to_writer_resume_and_reconcile(tmp_path, monkeypatch):
    # Real Git branch/ref and file operations; only authenticated GitHub API
    # responses, PR existence, and fixture persistent-path classification are mocked.
    import hunter_pre_push

    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.setattr(hunter_pre_push, "_require_persistent_worktree", lambda path: None)
    origin = tmp_path / "origin.git"
    seed = tmp_path / "seed"
    seed.mkdir()
    origin.mkdir()
    _git(["init", "-q", "--bare", "-b", "main"], cwd=origin)
    _git(["init", "-q", "-b", "main"], cwd=seed)
    _git(["config", "user.email", "fixture@example.invalid"], cwd=seed)
    _git(["config", "user.name", "Fixture"], cwd=seed)
    for rel in (
        candidate_pr.REGISTRY_RELATIVE_PATH,
        candidate_pr.DISPOSITIONS_RELATIVE_PATH,
        candidate_pr._HANDOFF_WORKFLOW_PATH,
    ):
        path = seed / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(rel, path)
    _git(["add", "."], cwd=seed)
    _git(["commit", "-q", "-m", "trusted seed"], cwd=seed)
    _git(["remote", "add", "origin", str(origin)], cwd=seed)
    _git(["push", "-q", "origin", "main"], cwd=seed)
    main = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=seed, text=True).strip()
    branch = candidate_pr.ACTIVE_BRANCH_PREFIX + main[:16]
    obs = [_observation(201)]
    kwargs = dict(pr=201, head=HEAD, base=BASE, repo=str(origin), repo_root=seed, read_only=True)
    plan = json.loads(candidate_pr.propose(observations=obs, run=ReadOnlyRun(), **kwargs))
    assert plan["state"] == "PENDING_DELTA"
    _, _, metadata, official_run, api = _handoff_fixture(plan, json.dumps(obs).encode(), main)
    _git(["checkout", "-b", branch], cwd=seed)
    scope = {
        "base_ref": "main",
        "base_sha": main,
        "branch_pattern": branch,
        "allowed_paths": [
            candidate_pr.REGISTRY_RELATIVE_PATH,
            candidate_pr.DISPOSITIONS_RELATIVE_PATH,
            candidate_pr.pre_ready.REVIEW_RELATIVE_PATH,
        ],
        "prohibited_paths": ["config", "configs"],
    }
    downloads = []
    source_deleted = False
    unauthorized = False

    def authenticated_api(endpoint):
        if endpoint == "user" and unauthorized:
            return b'{"login":"untrusted"}'
        if source_deleted and "/actions/" in endpoint:
            raise candidate_pr.HandoffSourceUnavailable("explicit missing source")
        if endpoint.endswith("/issues/532"):
            return json.dumps(
                {"number": 532, "body": "<!-- hunter-task-scope-v1\n" + json.dumps(scope) + "\n-->"}
            ).encode()
        if endpoint.endswith("/zip"):
            downloads.append(endpoint)
        return api(endpoint)

    # Missing approved scope fails closed before touching either knowledge path.
    previous_scope_base = scope["base_sha"]
    scope["base_sha"] = "0" * 40
    baseline = (seed / candidate_pr.REGISTRY_RELATIVE_PATH).read_bytes()
    with pytest.raises(candidate_pr.CanonicalizationCandidatePrError, match="scope/admission"):
        candidate_pr.consume_handoff(
            8001, root=seed, repo=str(origin), prepare=True, api=authenticated_api, run=ReadOnlyRun()
        )
    assert (seed / candidate_pr.REGISTRY_RELATIVE_PATH).read_bytes() == baseline
    scope["base_sha"] = previous_scope_base
    recorder = ReadOnlyRun()
    first = candidate_pr.consume_handoff(
        8001, root=seed, repo=str(origin), prepare=True, api=authenticated_api, run=recorder
    )
    assert first["action"] == "PREPARE_DELTA" and first["preparation"] == "PREPARED"
    assert first["publication_authorized"] is False
    # A fresh process after official expiration must recover authenticated
    # intake without downloading again; an actual contradictory run must fail.
    metadata["expired"] = True
    official_run["conclusion"] = "failure"
    with pytest.raises(candidate_pr.CanonicalizationCandidatePrError, match="run"):
        candidate_pr.consume_handoff(8001, root=seed, repo=str(origin), api=authenticated_api, run=ReadOnlyRun())
    official_run["conclusion"] = "success"
    second = candidate_pr.consume_handoff(
        8001, root=seed, repo=str(origin), prepare=True, api=authenticated_api, run=ReadOnlyRun()
    )
    assert second["preparation"] == "ALREADY_PREPARED" and len(downloads) == 1
    # A missing source is not equivalent to a revoked Writer or a contradiction.
    unauthorized = True
    with pytest.raises(candidate_pr.CanonicalizationCandidatePrError, match="owner Writer"):
        candidate_pr.consume_handoff(8001, root=seed, repo=str(origin), api=authenticated_api, run=ReadOnlyRun())
    unauthorized = False
    source_deleted = True
    with candidate_pr._handoff_lock(seed, ReadOnlyRun()) as evidence:
        assert candidate_pr.handoff_artifact_for_run(7001, api=authenticated_api, evidence=evidence) == 8001
        archive_path = evidence / "8001.zip"
        original_archive = archive_path.read_bytes()
        archive_path.write_bytes(original_archive + b"tampered")
        with pytest.raises(candidate_pr.CanonicalizationCandidatePrError, match="digest"):
            candidate_pr._consume_locked(
                8001,
                evidence=evidence,
                root=seed,
                repo=str(origin),
                prepare=False,
                api=authenticated_api,
                run=ReadOnlyRun(),
            )
        archive_path.write_bytes(original_archive)

    assert not any("push" in c or c[:3] == ["gh", "pr", "create"] for c in recorder.calls)
    # Simulate the separately authorized existing Writer sink with a local-only
    # fixture commit/push. A crash after push must not repeat the push.
    _git(["add", candidate_pr.REGISTRY_RELATIVE_PATH, candidate_pr.DISPOSITIONS_RELATIVE_PATH], cwd=seed)
    _git(["commit", "-qm", "fixture writer candidate"], cwd=seed)
    _git(["push", "-q", "origin", branch], cwd=seed)
    orphan = candidate_pr.consume_handoff(8001, root=seed, repo=str(origin), api=authenticated_api, run=ReadOnlyRun())
    assert orphan["action"] == "RECOVER_EXISTING_PR" and orphan["plan"]["previous_sha"]
    existing = ReadOnlyRun(existing_pr=900)
    existing.candidate_head = orphan["plan"]["previous_sha"]
    existing.candidate_branch = branch
    represented = candidate_pr.consume_handoff(8001, root=seed, repo=str(origin), api=authenticated_api, run=existing)
    assert represented["action"] == "ALREADY_REPRESENTED"
    assert represented["plan"]["existing_pr"] == 900
    assert len(downloads) == 1
    # Integration of the exact bytes into local fixture main proves terminal
    # content; a no-op alone is insufficient to say canonicalized.
    _git(["checkout", "main"], cwd=seed)
    _git(["merge", "--ff-only", branch], cwd=seed)
    _git(["push", "-q", "origin", "main"], cwd=seed)
    completed = candidate_pr.consume_handoff(
        8001, root=seed, repo=str(origin), api=authenticated_api, run=ReadOnlyRun()
    )
    assert completed["action"] == "CANONICALIZED"
    assert completed["plan"]["registry_sha256"] == plan["planned_registry_sha256"]
    assert len(downloads) == 1


def test_handoff_adjudication_retains_raw_without_receipt(tmp_path, monkeypatch):
    import hashlib

    import hunter_pre_push

    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.setattr(hunter_pre_push, "_require_persistent_worktree", lambda path: None)

    # Use real captured #861 row shape, with the local source fixture identity.
    from test_incremental_knowledge_learning import ACTUAL_861

    row = {**ACTUAL_861, "source_pr": 201, "reviewed_head_sha": HEAD, "reviewed_base_sha": BASE}
    raw = json.dumps([row]).encode()
    origin = tmp_path / "origin.git"
    seed = tmp_path / "seed"
    seed.mkdir()
    origin.mkdir()
    _git(["init", "-q", "--bare", "-b", "main"], cwd=origin)
    _git(["init", "-q", "-b", "main"], cwd=seed)
    _git(["config", "user.email", "fixture@example.invalid"], cwd=seed)
    _git(["config", "user.name", "Fixture"], cwd=seed)
    for rel in (
        candidate_pr.REGISTRY_RELATIVE_PATH,
        candidate_pr.DISPOSITIONS_RELATIVE_PATH,
        candidate_pr._HANDOFF_WORKFLOW_PATH,
    ):
        target = seed / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(rel, target)
    _git(["add", "."], cwd=seed)
    _git(["commit", "-qm", "trusted seed"], cwd=seed)
    _git(["remote", "add", "origin", str(origin)], cwd=seed)
    _git(["push", "-q", "origin", "main"], cwd=seed)
    main = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=seed, text=True).strip()
    plan = json.loads(
        candidate_pr.propose(
            pr=201,
            head=HEAD,
            base=BASE,
            observations=[row],
            repo=str(origin),
            repo_root=seed,
            read_only=True,
            run=ReadOnlyRun(),
        )
    )
    assert plan["state"] == "PENDING_ADJUDICATION"
    _, archive, metadata, _, api = _handoff_fixture(plan, raw, main)
    metadata["expired"] = True
    with pytest.raises(candidate_pr.CanonicalizationCandidatePrError):
        candidate_pr.consume_handoff(8001, root=seed, repo=str(origin), api=api, run=ReadOnlyRun())
    metadata["expired"] = False
    result = candidate_pr.consume_handoff(8001, root=seed, repo=str(origin), api=api, run=ReadOnlyRun())
    metadata["expired"] = True
    assert result["action"] == "AWAITING_ADJUDICATION" and result["publication_authorized"] is False
    assert result["archive_sha256"] == hashlib.sha256(archive).hexdigest()
    assert (seed / ".git/hunter-canonicalization-handoffs/8001.zip").read_bytes() == archive
    assert result["plan"]["integrated_proposal_ids"] == []
    # Existing Writer's authorized registry scope can durably prepare the
    # raw unvalidated disposition, never a new family or signed receipt.
    import hunter_pre_push

    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.setattr(hunter_pre_push, "_require_persistent_worktree", lambda path: None)
    _git(["checkout", "-b", plan["branch"]], cwd=seed)
    scope = {
        "base_ref": "main",
        "base_sha": main,
        "branch_pattern": plan["branch"],
        "allowed_paths": [
            candidate_pr.REGISTRY_RELATIVE_PATH,
            candidate_pr.DISPOSITIONS_RELATIVE_PATH,
            candidate_pr.pre_ready.REVIEW_RELATIVE_PATH,
        ],
        "prohibited_paths": ["config", "configs"],
    }

    def writer_api(endpoint):
        if endpoint.endswith("/issues/532"):
            return json.dumps(
                {"number": 532, "body": "<!-- hunter-task-scope-v1\n" + json.dumps(scope) + "\n-->"}
            ).encode()
        return api(endpoint)

    registry_before = (seed / candidate_pr.REGISTRY_RELATIVE_PATH).read_bytes()
    prepared = candidate_pr.consume_handoff(
        8001, root=seed, repo=str(origin), prepare=True, api=writer_api, run=ReadOnlyRun()
    )
    assert prepared["action"] == "AWAITING_ADJUDICATION" and prepared["preparation"] == "PREPARED"
    dispositions = json.loads((seed / candidate_pr.DISPOSITIONS_RELATIVE_PATH).read_text())
    row_matches = [r for r in dispositions["findings"] if r["id"] == "RFD-AUTO-201-review-comment-5057007273"]
    assert len(row_matches) == 1 and row_matches[0]["validation_state"] == "unvalidated"
    assert (seed / candidate_pr.REGISTRY_RELATIVE_PATH).read_bytes() == registry_before
    duplicate = candidate_pr.consume_handoff(
        8001, root=seed, repo=str(origin), prepare=True, api=writer_api, run=ReadOnlyRun()
    )
    assert duplicate["preparation"] == "ALREADY_PREPARED"


def test_approved_writer_completion_never_repeats_push_or_draft(monkeypatch, tmp_path):
    """External publication boundary mocked; crash after push recovers exact orphan."""
    from contextlib import nullcontext

    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    signed = "c" * 40
    plan = {
        "source_pr": 201,
        "head": HEAD,
        "base": BASE,
        "main": "d" * 40,
        "branch": "fix/hunter-canonicalization-" + "d" * 16,
        "previous_sha": None,
        "planning_base": "d" * 40,
        "planned_registry_sha256": "a" * 64,
        "planned_dispositions_sha256": "b" * 64,
        "existing_pr": None,
    }
    actions = iter(
        [
            {"action": "PREPARE_DELTA", "plan": dict(plan)},
            {"action": "RECOVER_EXISTING_PR", "plan": {**plan, "previous_sha": signed}},
            {"action": "ALREADY_REPRESENTED", "plan": {**plan, "previous_sha": signed, "existing_pr": 901}},
        ]
    )
    monkeypatch.setattr(candidate_pr, "_consume_locked", lambda *a, **k: next(actions))
    monkeypatch.setattr(candidate_pr, "_handoff_lock", lambda *a, **k: nullcontext(tmp_path))
    calls = []

    def verify(root, current, expected, **kwargs):
        assert expected == signed
        calls.append("exact-authorized-head")

    monkeypatch.setattr(candidate_pr, "_verify_signed_writer", verify)
    remote = {"sha": None, "pr": None}
    monkeypatch.setattr(candidate_pr, "_verify_live_writer_refs", lambda *a, **k: None)

    def run(command):
        if "hunter_push.py" in " ".join(command):
            calls.append("canonical-push")
            remote["sha"] = signed
        if command[:3] == ["gh", "api", "user"]:
            return subprocess.CompletedProcess(command, 0, stdout='{"login":"fafa33"}', stderr="")
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    monkeypatch.setattr(candidate_pr, "_existing_open_pr_number", lambda *a: remote["pr"])

    def create(*a, **k):
        calls.append("create-draft")
        if calls.count("create-draft") == 1:
            raise candidate_pr.CanonicalizationCandidatePrError("simulated interruption after push")
        remote["pr"] = 901
        return "https://example.invalid/pull/901"

    monkeypatch.setattr(candidate_pr, "_open_candidate_pr", create)
    monkeypatch.setattr(candidate_pr, "_remote_generation_sha", lambda *a: remote["sha"])
    monkeypatch.setattr(candidate_pr, "_verify_exact_candidate_pr", lambda *a, **k: None)
    with pytest.raises(candidate_pr.CanonicalizationCandidatePrError, match="interruption"):
        candidate_pr.complete_approved_handoff(8001, root=tmp_path, expected_head=signed, run=run)
    result = candidate_pr.complete_approved_handoff(8001, root=tmp_path, expected_head=signed, run=run)
    assert result["pr_number"] == 901 and result["publication"] == "RECOVERED_DRAFT"
    result = candidate_pr.complete_approved_handoff(8001, root=tmp_path, expected_head=signed, run=run)
    assert result["publication"] == "ALREADY_REPRESENTED"
    assert calls.count("canonical-push") == 1 and calls.count("create-draft") == 2


def test_handoff_run_ingress_selects_one_exact_existing_artifact():
    record = {"id": 8001, "expired": False, "name": "hunter-finding-lifecycle-201-" + HEAD}
    response = {"total_count": 1, "artifacts": [record]}
    calls = []

    def api(endpoint):
        calls.append(endpoint)
        return json.dumps(response).encode()

    assert candidate_pr.handoff_artifact_for_run(7001, api=api) == 8001
    assert calls == ["repos/fafa33/Project-Hunter/actions/runs/7001/artifacts"]
    response["total_count"] = 2
    with pytest.raises(candidate_pr.CanonicalizationCandidatePrError, match="incomplete"):
        candidate_pr.handoff_artifact_for_run(7001, api=api)
    response["artifacts"].append({**record, "id": 8002})
    with pytest.raises(candidate_pr.CanonicalizationCandidatePrError, match="unique"):
        candidate_pr.handoff_artifact_for_run(7001, api=api)


def test_handoff_unaccepted_run_index_does_not_authorize_recovery(tmp_path):
    evidence = tmp_path / "intake"
    evidence.mkdir(mode=0o700)
    candidate_pr._atomic_evidence_write(evidence / "run-7001.json", b'{"artifact_id":8001,"run_id":7001}')

    def missing(endpoint):
        raise candidate_pr.HandoffSourceUnavailable("source disappeared before acceptance")

    with pytest.raises(candidate_pr.HandoffSourceUnavailable, match="before durable intake"):
        candidate_pr.handoff_artifact_for_run(7001, api=missing, evidence=evidence)


def test_handoff_private_file_and_hosted_intake_rejected(tmp_path, monkeypatch):
    path = tmp_path / "proof"
    path.write_bytes(b"not trusted")
    path.chmod(0o644)
    with pytest.raises(candidate_pr.CanonicalizationCandidatePrError, match="private Writer"):
        candidate_pr._private_read(path)
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    with pytest.raises(candidate_pr.CanonicalizationCandidatePrError, match="isolated Actions"):
        with candidate_pr._handoff_lock(tmp_path, ReadOnlyRun()):
            pytest.fail("Reader entered the Writer cache")


def test_preserved_handoff_rejects_changed_live_event():
    plan = {"state": "DEFERRED", "source_pr": 201, "head": HEAD, "base": BASE}
    _, archive, metadata, live_run, api = _handoff_fixture(plan, b"[]", HEAD)
    saved_run = json.loads(json.dumps(live_run))
    live_run["event"] = "workflow_dispatch"
    live_run["head_branch"] = "main"
    # Both events independently satisfy the closed schema, but they are not
    # interchangeable source authority for the already accepted artifact.
    with pytest.raises(candidate_pr.CanonicalizationCandidatePrError, match="provenance changed"):
        candidate_pr._check_preserved_source(8001, metadata, saved_run, archive, api=api)


def test_scoped_canonicalization_plan_is_pending_without_signed_receipt():
    import hunter_canonicalization_candidate_pr as candidate
    from test_incremental_knowledge_learning import scoped_dff099_observation

    raw = scoped_dff099_observation()
    result = candidate.compute_plan(
        pr=861,
        head=raw["reviewed_head_sha"],
        base=raw["reviewed_base_sha"],
        observations=[raw],
        origin_registry_bytes=Path("docs/DEFECT_REGISTRY.json").read_bytes(),
    )
    assert not result.changed and result.pending_adjudication == 1


def test_b4_wake_native_job_must_bind_reader_and_attempt():
    repo_id = candidate_pr._HANDOFF_REPO_ID
    run = {
        "id": 8002,
        "workflow_id": 375744405,
        "path": ".github/workflows/hunter-issue-agent-knowledge.yml",
        "event": "workflow_run",
        "head_branch": "main",
        "head_sha": HEAD,
        "run_attempt": 1,
        "repository": {"id": repo_id},
        "head_repository": {"id": repo_id},
    }
    ingest = {
        "name": "knowledge-ingest",
        "run_id": 8002,
        "run_attempt": 1,
        "status": "completed",
        "conclusion": "success",
    }
    wake = {"name": "canonicalization-wake-7001", "run_id": 8002, "run_attempt": 1}
    jobs = {"total_count": 2, "jobs": [ingest, wake]}

    def api(endpoint):
        return json.dumps(jobs if endpoint.endswith("/jobs?per_page=100") else run).encode()

    assert candidate_pr.verify_knowledge_wake((7001, 8002, 1), api=api) == HEAD
    with pytest.raises(candidate_pr.CanonicalizationCandidatePrError):
        candidate_pr.verify_knowledge_wake((7002, 8002, 1), api=api)
    ingest["conclusion"] = "failure"
    with pytest.raises(candidate_pr.CanonicalizationCandidatePrError):
        candidate_pr.verify_knowledge_wake((7001, 8002, 1), api=api)


def test_b4_signed_replan_after_reader_intake_on_exact_snapshot(tmp_path, monkeypatch):
    from test_hunter_knowledge_learning_workflow import _fixture_registry_commit
    from test_incremental_knowledge_learning import scoped_dff099_observation
    from test_issue_agent_knowledge import KEY, REVIEWERS, TRUST, recorded_by, trusted

    from hunter.automation import issue_agent_knowledge as knowledge
    from hunter.automation import issue_agent_state as state

    raw = scoped_dff099_observation()
    registry, writer_head = _fixture_registry_commit(tmp_path)
    remote = tmp_path / "knowledge.git"
    _git(["init", "-q", "--bare", str(remote)], cwd=tmp_path)
    store = state.GitLedgerStore(str(remote), workdir=tmp_path / "signed-reader")
    empty = knowledge.KnowledgeView(repository_id=1)

    def applies(family, path):
        return family == "DFF-099" and path == raw["path"]

    ingest, refused = knowledge.ingestion_writes(
        empty, [raw], repository_id=1, trusted_reviewers=REVIEWERS, applicability=applies
    )
    assert not refused
    receipts, refused = knowledge.receipt_writes(
        empty,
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
    knowledge.append(
        store,
        [*ingest, *receipts],
        trust=TRUST,
        provenance=trusted,
        signing_key=KEY,
        recorded_by={**recorded_by(), "head_sha": writer_head, "role": "knowledge-ingest"},
        recorded_at="2026-10-04T12:00:00Z",
        v2_registry=registry,
        repository="fafa33/Project-Hunter",
        owner_login="fafa33",
    )
    _, view = knowledge.read(store, trust=TRUST, provenance=trusted)

    root = registry.parent.parent
    origin = tmp_path / "source.git"
    _git(["init", "-q", "--bare", "-b", "main", str(origin)], cwd=tmp_path)
    _git(["branch", "-M", "main"], cwd=root)
    for rel in (candidate_pr.DISPOSITIONS_RELATIVE_PATH, candidate_pr._HANDOFF_WORKFLOW_PATH):
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(rel, path)
    _git(["add", "."], cwd=root)
    _git(
        [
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
            "source fixture",
        ],
        cwd=root,
    )
    _git(["remote", "add", "origin", str(origin)], cwd=root)
    _git(["push", "-q", "origin", "main"], cwd=root)
    main = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip()
    monkeypatch.setattr(support, "HEAD", raw["reviewed_head_sha"])
    monkeypatch.setattr(support, "BASE", raw["reviewed_base_sha"])
    recorder = ReadOnlyRun()
    args = dict(
        pr=861,
        head=raw["reviewed_head_sha"],
        base=raw["reviewed_base_sha"],
        observations=[raw],
        repo=str(origin),
        repo_root=root,
        run=recorder,
        read_only=True,
    )
    plan = json.loads(candidate_pr.propose(**args))
    assert plan["state"] == "PENDING_ADJUDICATION"
    manifest, _, _, _, _ = _handoff_fixture(plan, json.dumps([raw]).encode(), main)
    stages = []

    def read_signed():
        assert stages == ["accepted-reader"]
        stages.append("signed-reader")
        return view

    result = json.loads(
        candidate_pr.propose(
            **args,
            handoff=manifest,
            accept_intake=lambda: stages.append("accepted-reader"),
            verified_knowledge_loader=read_signed,
        )
    )
    assert stages == ["accepted-reader", "signed-reader"]
    assert result["same_snapshot"] and result["action"] == "PREPARE_DELTA"
    assert result["plan"]["planned_registry_sha256"] != plan["planned_registry_sha256"]
    assert not result["publication_authorized"]
    manifest = json.loads(json.dumps(manifest))
    manifest["plan"]["planned_registry_sha256"] = "0" * 64
    stages.clear()
    with pytest.raises(candidate_pr.CanonicalizationCandidatePrError, match="disagrees"):
        candidate_pr.propose(
            **args,
            handoff=manifest,
            accept_intake=lambda: stages.append("accepted-reader"),
            verified_knowledge_loader=read_signed,
        )
    assert stages == []
    assert not any("push" in call or call[:3] == ["gh", "pr", "create"] for call in recorder.calls)

    # Real queue → owner entry → verified archive → B1 intake → signed replan.
    # Only network observations and fixture-local remote identity are injected;
    # all git object, SQLite, signature, archive and byte validation is real.
    import hunter_pre_push
    import hunter_workspace_authority_server as owner_server

    from hunter.automation.workspace_sqlite_backend import WorkspaceSQLiteBackend

    _, _, metadata, _, source_api = _handoff_fixture(plan, json.dumps([raw]).encode(), main)
    run_id = 8002
    repo_id = candidate_pr._HANDOFF_REPO_ID
    native_run = {
        "id": run_id,
        "workflow_id": 375744405,
        "path": candidate_pr._KNOWLEDGE_PATH,
        "event": "workflow_run",
        "head_branch": "main",
        "head_sha": main,
        "run_attempt": 1,
        "repository": {"id": repo_id},
        "head_repository": {"id": repo_id},
    }
    native_jobs = {
        "total_count": 2,
        "jobs": [
            {
                "run_id": run_id,
                "run_attempt": 1,
                "name": "knowledge-ingest",
                "status": "completed",
                "conclusion": "success",
            },
            {"run_id": run_id, "run_attempt": 1, "name": "canonicalization-wake-7001"},
        ],
    }
    missing = False
    downloads = []

    def native_api(endpoint):
        if "/runs/8002/" in endpoint:
            if missing:
                raise candidate_pr.HandoffSourceUnavailable("fixture expired Knowledge run")
            return json.dumps(native_jobs if "/jobs?" in endpoint else native_run).encode()
        if endpoint.endswith("/runs/7001/artifacts"):
            return (
                json.dumps({"total_count": 1, "artifacts": [metadata] if not missing else []}).encode()
                if not missing
                else b'{"total_count":0,"artifacts":[]}'
            )
        if missing and "/actions/" in endpoint:
            raise candidate_pr.HandoffSourceUnavailable("fixture expired canonicalization source")
        if endpoint.endswith("/zip"):
            downloads.append(endpoint)
        return source_api(endpoint)

    original_run = subprocess.run

    def fixture_run(command, *args, **kwargs):
        if kwargs.get("cwd") == root and command[0] == "gh":
            return recorder._fake_gh(list(command))
        if kwargs.get("cwd") == root and list(command)[-3:] == ["remote", "get-url", "origin"]:
            return subprocess.CompletedProcess(
                command, 0, stdout="https://github.com/fafa33/Project-Hunter.git\n", stderr=""
            )
        return original_run(command, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", fixture_run)
    monkeypatch.setattr(hunter_pre_push, "_require_persistent_worktree", lambda path: None)
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.setattr(candidate_pr, "_owner_knowledge_view", lambda path: view)
    authority = WorkspaceSQLiteBackend(tmp_path / "authority.sqlite", authority_key=b"k" * 32)
    queue = owner_server.CanonicalizationWakeQueue(authority)
    hint = (7001, 8002, 1)
    queue.record(hint)

    def process(event):
        try:
            return candidate_pr.process_knowledge_wake(event, root=root, backend=authority, api=native_api)
        except Exception as exc:
            pytest.fail(str(exc))

    queue.drain(process)
    assert queue.outcome(hint) == "PENDING_DELTA" and queue.pending() == [hint]
    assert (root / ".git/hunter-canonicalization-handoffs/8001.intake.json").is_file()
    missing = True
    restarted = owner_server.CanonicalizationWakeQueue(authority)
    restarted.drain(
        lambda event: candidate_pr.process_knowledge_wake(event, root=root, backend=authority, api=native_api)
    )
    assert restarted.outcome(hint) == "PENDING_DELTA"
    assert len(downloads) == 1
    assert registry.read_bytes() == Path("docs/DEFECT_REGISTRY.json").read_bytes()


def test_b4_startup_discovers_missed_wake_but_never_skips_inflight():
    run_id = 8002
    repo_id = candidate_pr._HANDOFF_REPO_ID
    run = {
        "id": run_id,
        "workflow_id": 375744405,
        "path": ".github/workflows/hunter-issue-agent-knowledge.yml",
        "event": "workflow_run",
        "head_branch": "main",
        "head_sha": HEAD,
        "run_attempt": 1,
        "repository": {"id": repo_id},
        "head_repository": {"id": repo_id},
        "status": "in_progress",
    }
    common = {"run_id": run_id, "run_attempt": 1}
    jobs = {
        "total_count": 2,
        "jobs": [
            {**common, "name": "knowledge-ingest", "status": "completed", "conclusion": "success"},
            {**common, "name": "canonicalization-wake-7001", "status": "completed", "conclusion": "failure"},
        ],
    }
    inventory = {"total_count": 1, "workflow_runs": [run]}

    def api(endpoint):
        return json.dumps(jobs if "/jobs?" in endpoint else inventory).encode()

    checkpoint = "2026-01-01T00:00:00+00:00"
    hints, after = candidate_pr.discover_knowledge_wakes(checkpoint, api=api)
    assert hints == [(7001, 8002, 1)] and after == checkpoint
    run["status"] = "completed"
    assert candidate_pr.discover_knowledge_wakes(checkpoint, api=api)[1] > checkpoint
    inventory["total_count"] = 2
    with pytest.raises(candidate_pr.CanonicalizationCandidatePrError, match="incomplete"):
        candidate_pr.discover_knowledge_wakes(checkpoint, api=api)


def test_b4_writer_prepare_requires_exact_live_existing_lease(tmp_path, monkeypatch):
    from datetime import UTC, datetime, timedelta
    from hashlib import sha256

    from hunter.automation.workspace_authority import WorkspaceAuthorityMismatch, WorkspaceGrant
    from hunter.automation.workspace_sqlite_backend import WorkspaceSQLiteBackend

    backend = WorkspaceSQLiteBackend(tmp_path / "authority.sqlite", authority_key=b"k" * 32)
    workspace = tmp_path / "writer"
    workspace.mkdir()
    token = "fixture-existing-lease"
    current = datetime.now(UTC)
    grant = WorkspaceGrant(
        repository="fafa33/Project-Hunter",
        issue=532,
        task_scope_digest="a" * 64,
        workspace=str(workspace),
        branch="fix/hunter-canonicalization-fixture",
        base_sha=BASE,
        head_sha=HEAD,
        checkpoint="c" * 64,
        lease_owner="existing-writer",
        lease_token_digest=sha256(token.encode()).hexdigest(),
        lease_expiry=(current + timedelta(minutes=1)).isoformat(),
        fencing=1,
        next_action="dispatch",
    )
    backend.issue_exclusive(grant)
    plan = {"branch": grant.branch, "planning_base": HEAD, "main": BASE}
    monkeypatch.delenv("HUNTER_WORKSPACE_LEASE_TOKEN", raising=False)
    monkeypatch.setenv("HUNTER_WORKSPACE_CHECKPOINT", grant.checkpoint)
    with pytest.raises(WorkspaceAuthorityMismatch):
        with candidate_pr._wake_prepare_guard(backend, workspace, plan):
            pytest.fail("missing lease must not grant write")
    monkeypatch.setenv("HUNTER_WORKSPACE_LEASE_TOKEN", token)
    with candidate_pr._wake_prepare_guard(backend, workspace, plan):
        assert backend.read_grant(532) == grant
    with pytest.raises(WorkspaceAuthorityMismatch):
        with candidate_pr._wake_prepare_guard(backend, workspace, {**plan, "main": "d" * 40}):
            pytest.fail("stale main must not grant write")
    assert backend.read_grant(532) == grant


def test_b4_preserves_existing_canonicalization_cli_boundary():
    with pytest.raises(SystemExit) as failure:
        candidate_pr.main([])
    assert failure.value.code == 2


@pytest.mark.parametrize("plan_state", ["PENDING_DELTA", "PENDING_ORPHAN", "PENDING_ADJUDICATION", "NO-OP"])
def test_a2_canonical_reader_completed_artifact_drives_exact_closed_target(plan_state):
    from types import SimpleNamespace

    import hunter_issue_agent_lifecycle as lifecycle

    from hunter.automation import issue_agent_control as control

    raw = b"[]"
    plan = {
        "state": plan_state,
        "source_pr": 201,
        "head": HEAD,
        "base": BASE,
        "main": "c" * 40,
        "branch": "fix/hunter-canonicalization-" + "c" * 16,
        "previous_sha": None,
        "existing_pr": None,
        "planning_base": "c" * 40,
        "observations_sha256": candidate_pr._canonical_digest([]),
        "registry_sha256": "a" * 64,
        "dispositions_sha256": "b" * 64,
        "planned_registry_sha256": "c" * 64,
        "planned_dispositions_sha256": "b" * 64,
        "raw_disposition_delta": False,
        "integrated_proposal_ids": [],
    }
    _, payload, meta, run, _ = _handoff_fixture(plan, raw, "c" * 40)
    repo = {**run["repository"], "default_branch": "main", "owner": {"id": 34549283, "login": "fafa33"}}
    pr = {
        "number": 201,
        "state": "closed",
        "merged": True,
        "head": {"sha": HEAD, "repo": repo},
        "base": {"sha": BASE, "repo": repo, "ref": "main"},
    }
    run.update(name="Hunter Automatic Canonicalization", head_branch="issue-fixture", pull_requests=[pr])
    job = {"name": "canonicalize", "run_id": 7001, "run_attempt": 1, "status": "completed", "conclusion": "success"}
    paths = {
        "/repos/fafa33/Project-Hunter/actions/runs/7001/attempts/1": run,
        "/repos/fafa33/Project-Hunter/actions/runs/7001/attempts/1/jobs?per_page=100": {
            "total_count": 1,
            "jobs": [job],
        },
        "/repos/fafa33/Project-Hunter/actions/runs/7001/artifacts": {"total_count": 1, "artifacts": [meta]},
        "/repos/fafa33/Project-Hunter/pulls/201": pr,
    }
    cfg = SimpleNamespace(repository=repo["full_name"], repository_id=repo["id"], owner_login="fafa33")
    gh = SimpleNamespace(get=lambda p: control.Read("ok", paths[p]))
    event = {"workflow_run": dict(run), "repository": repo}
    target = lifecycle.native_learning_target(cfg, gh, event, purpose="reader", archive_reader=lambda _: payload)
    assert (
        target.closed and target.source_run == 7001 and target.pr == 201 and target.head == HEAD and target.base == BASE
    )
    pr["merged"] = False
    with pytest.raises(lifecycle.LifecycleRefused):
        lifecycle.native_learning_target(cfg, gh, event, purpose="reader", archive_reader=lambda _: payload)


def _signed_writer_review_fixture(tmp_path, monkeypatch, document):
    import hashlib
    from types import SimpleNamespace

    plan = {"main": "d" * 40}
    for path, key in (
        (candidate_pr.REGISTRY_RELATIVE_PATH, "planned_registry_sha256"),
        (candidate_pr.DISPOSITIONS_RELATIVE_PATH, "planned_dispositions_sha256"),
    ):
        target = tmp_path / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"{}")
        plan[key] = hashlib.sha256(target.read_bytes()).hexdigest()
    request = tmp_path / candidate_pr.pre_ready.REVIEW_RELATIVE_PATH
    request.parent.mkdir(parents=True, exist_ok=True)
    request.write_text(json.dumps(document))
    monkeypatch.setattr(
        candidate_pr.pre_ready,
        "local_changes",
        lambda *a, **k: [SimpleNamespace(affected_paths=lambda: [candidate_pr.REGISTRY_RELATIVE_PATH])],
    )
    monkeypatch.setattr(candidate_pr.pre_ready, "load_families", lambda *a: ((), ""))

    def run(command):
        assert "verify-commit" in command
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    return plan, "e" * 40, run


def test_propose_opens_draft_pr_for_confirmed_finding(origin_repo: Path, tmp_path: Path, monkeypatch) -> None:
    """Historical selector: the only publication path is the approved handoff."""
    from contextlib import nullcontext

    recorder = ReadOnlyRun()
    plan = _read_plan(origin_repo, tmp_path / "seed", 301, [_observation(301)], recorder)
    assert plan["state"] == "PENDING_DELTA"
    _assert_reader_only(recorder)
    signed = "c" * 40
    state = {"pr": None, "ref": None}
    calls = []
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.setattr(candidate_pr, "_handoff_lock", lambda *a, **k: nullcontext(tmp_path))
    monkeypatch.setattr(candidate_pr, "_consume_locked", lambda *a, **k: {"action": "PREPARE_DELTA", "plan": plan})

    def verify(root, actual, expected, **kwargs):
        assert actual == plan and expected == signed and not kwargs["orphan"]
        calls.append(["verified-signed-head"])

    monkeypatch.setattr(candidate_pr, "_verify_signed_writer", verify)

    def refs(root_runner, root, actual, *, expected_branch):
        assert actual == plan and expected_branch == state["ref"]

    monkeypatch.setattr(candidate_pr, "_verify_live_writer_refs", refs)
    monkeypatch.setattr(candidate_pr, "_existing_open_pr_number", lambda *a: state["pr"])

    def run(command):
        command = list(command)
        calls.append(command)
        if "hunter_push.py" in " ".join(command):
            assert command[-2:] == ["origin", f"HEAD:refs/heads/{plan['branch']}"]
            state["ref"] = signed
        if command[:3] == ["gh", "api", "user"]:
            return subprocess.CompletedProcess(command, 0, stdout='{"login":"fafa33"}', stderr="")
        if command[:3] == ["gh", "pr", "create"]:
            state["pr"] = 901
        if command[:3] == ["gh", "pr", "view"]:
            return subprocess.CompletedProcess(
                command,
                0,
                stdout=json.dumps(
                    {
                        "state": "OPEN",
                        "headRefOid": signed,
                        "headRefName": plan["branch"],
                        "baseRefName": "main",
                        "isCrossRepository": False,
                        "headRepositoryOwner": {"login": "fafa33"},
                    }
                ),
                stderr="",
            )
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    result = candidate_pr.complete_approved_handoff(8001, root=tmp_path, expected_head=signed, run=run)
    assert result["publication"] == "PUBLISHED_DRAFT" and result["pr_number"] == 901
    pushes = [c for c in calls if "hunter_push.py" in " ".join(c)]
    assert len(pushes) == 1 and calls[0] == ["verified-signed-head"]
    create = next(c for c in calls if c[:3] == ["gh", "pr", "create"])
    assert create[create.index("--head") + 1] == plan["branch"]
    assert create[create.index("--base") + 1] == "main" and "--draft" in create
    assert all(
        c[:2] != ["git", "push"] and "merge" not in c and not any(a.startswith("--force") for a in c) for c in calls
    )


def test_propose_never_targets_main_for_write_operations(origin_repo: Path, tmp_path: Path) -> None:
    # Former direct Writer entry must fail before even reading or touching Git.
    for mode in ({}, {"read_only": False}):
        recorder = ReadOnlyRun()
        with pytest.raises(candidate_pr.CanonicalizationCandidatePrError, match="authenticated owner handoff"):
            candidate_pr.propose(
                pr=401,
                head=HEAD,
                base=BASE,
                observations=[_observation(401)],
                repo=str(origin_repo),
                repo_root=tmp_path / "seed",
                run=recorder,
                **mode,
            )
        assert not recorder.calls


def test_propose_records_canonicalized_commits_under_the_bound_writer_identity(
    origin_repo: Path, tmp_path: Path, monkeypatch
) -> None:
    """The canonical Writer now refuses hostile provenance rather than minting a second commit."""
    import hunter_writer_provenance as provenance

    seed = tmp_path / "seed"
    binding, error = provenance.load_binding(seed / "docs/CODE_WRITE_POLICY.json")
    assert binding is not None, error
    writer = binding.identity_for("fafa33")
    assert writer is not None
    good = provenance.CommitProvenance(
        HEAD, writer.canonical_name, writer.canonical_email, writer.canonical_name, writer.canonical_email
    )
    assert provenance.evaluate_commit(binding, good).ok
    for corrupted in (
        provenance.CommitProvenance(
            HEAD,
            "GIT Hostile Author",
            "git-hostile-author@example.invalid",
            writer.canonical_name,
            writer.canonical_email,
        ),
        provenance.CommitProvenance(
            HEAD,
            writer.canonical_name,
            writer.canonical_email,
            "GIT Hostile Committer",
            "git-hostile-committer@example.invalid",
        ),
    ):
        verdict = provenance.evaluate_commit(binding, corrupted)
        assert not verdict.ok and "authorization-bound writer identity" in verdict.reason
    for name in ("GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL", "EMAIL"):
        monkeypatch.setenv(name, "hostile@example.invalid")
    recorder = ReadOnlyRun()
    with pytest.raises(candidate_pr.CanonicalizationCandidatePrError, match="authenticated owner handoff"):
        candidate_pr.propose(
            pr=811,
            head=HEAD,
            base=BASE,
            observations=[_observation(811)],
            repo=str(origin_repo),
            repo_root=seed,
            run=recorder,
        )
    assert not recorder.calls


def test_governed_review_request_rejects_missing_issue_criteria(tmp_path: Path, monkeypatch) -> None:
    plan, expected, run = _signed_writer_review_fixture(tmp_path, monkeypatch, {"claims": {"issue": "532"}})
    monkeypatch.setattr(candidate_pr, "_verify_writer_workspace", lambda *a, **k: "## Acceptance Criteria\n")
    with pytest.raises(candidate_pr.CanonicalizationCandidatePrError, match="no verifiable acceptance criteria"):
        candidate_pr._verify_signed_writer(tmp_path, plan, expected, orphan=False, run=run, api=lambda _: b"{}")


def test_candidate_review_request_binds_real_issue_and_never_reuses_603(tmp_path: Path, monkeypatch) -> None:
    plan, expected, run = _signed_writer_review_fixture(tmp_path, monkeypatch, {"claims": {"issue": "603"}})
    monkeypatch.setattr(
        candidate_pr, "_verify_writer_workspace", lambda *a, **k: "## Acceptance Criteria\n- real required criterion\n"
    )
    with pytest.raises(candidate_pr.CanonicalizationCandidatePrError, match="mismatched claim"):
        candidate_pr._verify_signed_writer(tmp_path, plan, expected, orphan=False, run=run, api=lambda _: b"{}")


def test_pr_creation_does_not_inherit_read_only_workflow_token(monkeypatch) -> None:
    monkeypatch.setenv("GH_TOKEN", "read-only-workflow-token")
    monkeypatch.setenv("GITHUB_TOKEN", "read-only-workflow-token")
    monkeypatch.setenv("GH_HOST", "github.com")
    calls = []

    def fake_run(command, **kwargs):
        calls.append((command, kwargs["env"]))
        return subprocess.CompletedProcess(command, 0, stdout="ok")

    monkeypatch.setattr(candidate_pr.subprocess, "run", fake_run)
    candidate_pr._default_run(["gh", "pr", "view", "615"])
    candidate_pr._default_run(["gh", "pr", "create", "--draft"])
    assert calls[0][1]["GH_TOKEN"] == "read-only-workflow-token"
    assert "GH_TOKEN" not in calls[1][1]
    assert "GITHUB_TOKEN" not in calls[1][1]
    assert calls[1][1]["GH_HOST"] == "github.com"


def test_unified_writer_refuses_mismatched_execution_receipt(tmp_path, monkeypatch):
    """Neither stale signed-unit evidence nor a canonical pre-push refusal can publish a Draft."""
    from contextlib import nullcontext
    from datetime import UTC, datetime

    import hunter_validation_receipt as receipts
    import hunter_validation_reuse as reuse

    moment = datetime.now(UTC)
    manifest = {
        "qualified": True,
        "definition": "d" * 64,
        "environment": "e" * 64,
        "inputs": [["tests/test_unit.py", "1" * 40]],
        "argv": ["tests/test_unit.py::test_case"],
        "collection": ["tests/test_unit.py::test_case"],
    }
    prior = {
        "result": "passed",
        "source_head": HEAD,
        "base": BASE,
        "source_created_at": moment.isoformat(),
        "manifest": manifest,
        "unit_digest": receipts.preventive_unit_digest(manifest),
        "cases": [["tests.test_unit", "test_case"]],
    }
    assert reuse.reusable_preventive_unit(manifest, prior, base=BASE, source_verified=True, now=moment)
    assert (
        reuse.reusable_preventive_unit(
            manifest, {**prior, "unit_digest": "0" * 64}, base=BASE, source_verified=True, now=moment
        )
        is None
    )
    plan = {"source_pr": 201, "branch": "fix/hunter-canonicalization-" + "d" * 16, "previous_sha": None}
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.setattr(candidate_pr, "_handoff_lock", lambda *a, **k: nullcontext(tmp_path))
    monkeypatch.setattr(candidate_pr, "_consume_locked", lambda *a, **k: {"action": "PREPARE_DELTA", "plan": plan})
    monkeypatch.setattr(candidate_pr, "_verify_signed_writer", lambda *a, **k: None)
    monkeypatch.setattr(candidate_pr, "_verify_live_writer_refs", lambda *a, **k: None)
    calls = []

    def run(command):
        calls.append(list(command))
        assert "hunter_push.py" in " ".join(command)
        raise subprocess.CalledProcessError(2, command, output="", stderr="preventive evidence identity refused")

    with pytest.raises(candidate_pr.CanonicalizationCandidatePrError, match="preventive evidence identity refused"):
        candidate_pr.complete_approved_handoff(8001, root=tmp_path, expected_head=HEAD, run=run)
    assert len(calls) == 1 and not any(c[:3] == ["gh", "pr", "create"] for c in calls)


def test_canonicalization_python_setup_is_portable_across_runner_accounts():
    """The self-hosted macOS canonicalization job must not assume `/Users/runner`.

    `actions/setup-python` with `cache: pip` resolves its *pip* cache directory from
    the runner account's home -- fixed below via `PIP_CACHE_DIR`. That is a separate
    mechanism from the action's own tool-cache installer, which downloads and installs
    the Python interpreter itself (before pip ever runs) into whatever `RUNNER_TOOL_CACHE`
    names, asserting that variable is defined (confirmed directly from the action's own
    vendored source) and otherwise falling back to a runner-agent default that is not
    guaranteed writable by this runner's actual account. The quoted production failure --
    `Creating Python hostedtoolcache folder... mkdir: /Users/runner: Permission denied` --
    is exactly that tool-cache path, not the pip cache; a prior fix that pinned only
    `PIP_CACHE_DIR` left this one, real failure mode unguarded. Both are now pinned to
    `runner.temp`, which every runner supplies, so no user-specific home is assumed.
    """

    import yaml

    root = Path(__file__).resolve().parents[1]
    path = root / ".github" / "workflows" / "hunter-canonicalization-auto.yml"
    workflow = yaml.safe_load(path.read_text())
    source = path.read_text()

    setup = next(
        step
        for job in workflow["jobs"].values()
        for step in job.get("steps", [])
        if step.get("name") == "Set up Python"
    )

    assert (setup.get("with") or {}).get("cache") == "pip"
    env = setup.get("env") or {}
    pip_cache = env.get("PIP_CACHE_DIR")
    assert pip_cache, "the pip-caching step must pin a portable cache directory"
    assert "${{ runner.temp }}" in pip_cache

    tool_cache = env.get("RUNNER_TOOL_CACHE")
    assert tool_cache, "the Python interpreter tool-cache installer must pin a portable directory too"
    assert "${{ runner.temp }}" in tool_cache
    assert tool_cache != pip_cache, "the tool cache and the pip cache must not collide on one directory"

    # No absolute user-home path is assumed by any executable statement. Comments
    # are excluded deliberately: this test guards the runner configuration, and the
    # step's own comment names the failure it prevents.
    executable = "\n".join(line for line in source.splitlines() if not line.lstrip().startswith("#"))
    assert "/Users/" not in executable
    assert "farhadafshari" not in executable


def test_canonicalization_provisions_pre_push_toolchain_from_setup_python():
    """Canonicalization must not inherit broken tool shims from a self-hosted runner."""
    import yaml

    path = Path(__file__).resolve().parents[1] / ".github" / "workflows" / "hunter-canonicalization-auto.yml"
    workflow = yaml.safe_load(path.read_text())
    install = next(
        step
        for job in workflow["jobs"].values()
        for step in job.get("steps", [])
        if step.get("name") == "Install trusted canonicalization engine"
    )
    command = install.get("run") or ""
    assert "'.[dev]'" in command
    assert 'sysconfig.get_path("scripts")' in command
    assert '>> "$GITHUB_PATH"' in command


def _reader_step():
    import yaml

    workflow = yaml.safe_load(Path(".github/workflows/hunter-canonicalization-auto.yml").read_text())
    job = workflow["jobs"]["canonicalize"]
    step = next(s for s in job["steps"] if s["name"] == "Plan canonical knowledge with read-only authority")
    return workflow, job, step


def test_canonicalization_provisions_github_ssh_host_key_before_push():
    # Historical selector retained: hosted reader must not use a writer SSH key.
    workflow, job, step = _reader_step()
    assert job["runs-on"] == ["self-hosted", "macOS", "hunter-reviewer"]
    assert workflow["permissions"] == {"contents": "read", "pull-requests": "read"}
    assert "git@github.com" not in step["run"]
    assert "--read-only" in step["run"]
    assert "git remote get-url origin" in step["run"]


def test_canonicalization_binds_the_push_to_the_exact_known_hosts_file_it_just_verified():
    _, _, step = _reader_step()
    assert step["env"]["GIT_CONFIG_KEY_2"] == "http.followRedirects"
    assert step["env"]["GIT_CONFIG_VALUE_2"] == "false"
    assert step["env"]["GIT_CONFIG_KEY_3"] == "protocol.allow"
    assert step["env"]["GIT_CONFIG_VALUE_3"] == "never"
    assert "protocol.https.allow" in step["run"]


def test_canonicalization_binds_identity_files_under_home_without_removing_defaults():
    _, _, step = _reader_step()
    assert step["env"]["GIT_CONFIG_KEY_0"] == "credential.helper"
    assert step["env"]["GIT_CONFIG_VALUE_0"] == ""
    assert step["env"]["GIT_CONFIG_KEY_1"] == "credential.https://github.com.helper"
    assert step["env"]["GIT_CONFIG_VALUE_1"] == "!gh auth git-credential"
    assert step["env"]["GIT_TERMINAL_PROMPT"] == "0"


def test_automatic_canonicalization_proposal_has_read_only_graphql_auth() -> None:
    """The trusted proposal step must authenticate gh GraphQL without granting write scope."""
    import yaml

    path = Path(__file__).resolve().parents[1] / ".github/workflows/hunter-canonicalization-auto.yml"
    workflow = yaml.safe_load(path.read_text())
    job = workflow["jobs"]["canonicalize"]
    assert workflow["permissions"] == {"contents": "read", "pull-requests": "read"}
    assert "permissions" not in job
    steps = {step["name"]: step for step in job["steps"]}
    proposal = steps["Plan canonical knowledge with read-only authority"]
    assert proposal["env"]["GH_TOKEN"] == "${{ github.token }}"
    assert "GITHUB_TOKEN" not in proposal["env"]
    assert "hunter_canonicalization_candidate_pr.py" in proposal["run"]
    assert "--read-only" in proposal["run"]
    assert "git@github.com" not in proposal["run"]


def test_trusted_completion_wakes_live_knowledge_only_for_exact_open_pr():
    from types import SimpleNamespace

    import hunter_issue_agent_lifecycle as lifecycle

    from hunter.automation import issue_agent_control as control

    repo = {
        "id": 1292945327,
        "full_name": "fafa33/Project-Hunter",
        "default_branch": "main",
        "owner": {"id": 34549283, "login": "fafa33"},
    }
    pr = {
        "number": 863,
        "state": "open",
        "merged": False,
        "head": {"sha": HEAD, "repo": repo, "ref": "issue-fixture"},
        "base": {"sha": BASE, "repo": repo, "ref": "main"},
    }
    run = {
        "id": 53203919900,
        "workflow_id": 344557204,
        "name": "Hunter / Trusted Preflight Upgrade",
        "path": ".github/workflows/hunter-trusted-preflight-upgrade.yml",
        "event": "pull_request_target",
        "head_sha": HEAD,
        "head_branch": "issue-fixture",
        "run_attempt": 1,
        "status": "completed",
        "conclusion": "success",
        "repository": repo,
        "head_repository": repo,
        "pull_requests": [pr],
    }
    job = {
        "name": "Publish Exact-Head Trusted Upgrade Proof",
        "run_id": run["id"],
        "run_attempt": 1,
        "status": "completed",
        "conclusion": "success",
    }
    paths = {
        "/repos/fafa33/Project-Hunter/actions/runs/53203919900/attempts/1": run,
        "/repos/fafa33/Project-Hunter/actions/runs/53203919900/attempts/1/jobs?per_page=100": {
            "total_count": 1,
            "jobs": [job],
        },
        "/repos/fafa33/Project-Hunter/pulls/863": pr,
    }
    cfg = SimpleNamespace(repository=repo["full_name"], repository_id=repo["id"], owner_login="fafa33")
    gh = SimpleNamespace(get=lambda p: control.Read("ok", paths[p]))
    event = {"workflow_run": dict(run), "repository": repo}
    target = lifecycle.native_learning_target(cfg, gh, event, purpose="reader")
    assert target.live_only and not target.closed and target.head == HEAD and target.base == BASE
    job["conclusion"] = "failure"
    with pytest.raises(lifecycle.LifecycleRefused):
        lifecycle.native_learning_target(cfg, gh, event, purpose="reader")
