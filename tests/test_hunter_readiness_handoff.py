"""Focused proofs for the scoped default-branch producer -> merge-readiness handoff.

Issue #794 / DFF-063 (Codex Finding C, PR #795): an Issue
Agent Knowledge completion is a default-branch run without a ``pull_requests``
association. The affected PR identities must be carried through an authenticated,
digest-bound handoff so merge readiness refreshes them event-driven, without a
global sweep and without waiting for scheduled recovery. These tests prove the
verifier accepts only a uniquely named, digest-bound, default-branch-lineage
artifact and fails closed on missing, stale, forged or ambiguous evidence.
"""

from __future__ import annotations

import hashlib
import io
import json
import zipfile

import hunter_readiness_handoff as handoff
import pytest

REPOSITORY = "acme/hunter"
HEAD = "a" * 40
RUN_ID = 42
ATTEMPT = 1
KNOWLEDGE_WORKFLOW = "Hunter / Issue Agent Knowledge"
KNOWLEDGE_PATH = ".github/workflows/hunter-issue-agent-knowledge.yml"
WORKFLOW = KNOWLEDGE_WORKFLOW
PATH = KNOWLEDGE_PATH
RETIRED_WORKFLOW = "Hunter Governance Review Reconcile"
RETIRED_PATH = ".github/workflows/hunter-governance-reconcile.yml"


def _archive(pr_numbers: list[int], *, schema: str = handoff.HANDOFF_SCHEMA, workflow: str = WORKFLOW) -> bytes:
    document = {
        "schema": schema,
        "repository": REPOSITORY,
        "workflow": workflow,
        "run_id": RUN_ID,
        "run_attempt": ATTEMPT,
        "head_sha": HEAD,
        "pr_numbers": pr_numbers,
    }
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as bundle:
        bundle.writestr(handoff.HANDOFF_FILE, json.dumps(document))
    return buffer.getvalue()


def _event(*, name: str = WORKFLOW, path: str = PATH, conclusion: str = "success", head_branch: str = "main") -> dict:
    return {
        "name": "workflow_run",
        "repository": {"full_name": REPOSITORY, "id": 7, "default_branch": "main"},
        "workflow_run": {
            "name": name,
            "path": path,
            "head_branch": head_branch,
            "conclusion": conclusion,
            "status": "completed",
            "id": RUN_ID,
            "run_attempt": ATTEMPT,
            "head_sha": HEAD,
        },
    }


def _artifacts(archive: bytes, *, expired: bool = False, digest: str | None = None) -> dict:
    resolved = digest if digest is not None else "sha256:" + hashlib.sha256(archive).hexdigest()
    return {
        "artifacts": [
            {
                "name": handoff.handoff_artifact_name(RUN_ID, ATTEMPT),
                "expired": expired,
                "id": 9,
                "digest": resolved,
                "workflow_run": {
                    "id": RUN_ID,
                    "repository_id": 7,
                    "head_repository_id": 7,
                    "head_branch": "main",
                    "head_sha": HEAD,
                },
            }
        ]
    }


@pytest.mark.parametrize(("workflow", "path"), sorted(handoff.PRODUCER_WORKFLOWS.items()))
def test_valid_handoff_returns_scoped_prs(workflow: str, path: str) -> None:
    """The current trusted default-branch producer is authenticated (DFF-063, Issue #794)."""
    archive = _archive([102, 101], workflow=workflow)
    numbers = handoff.select_handoff_pull_requests(
        _event(name=workflow, path=path), _artifacts(archive), archive, repository=REPOSITORY, event_name="workflow_run"
    )
    assert numbers == (101, 102)


def test_knowledge_producer_name_with_a_different_workflow_path_fails_closed() -> None:
    """The producer identity is the exact (name, path) pair, never the name alone."""
    archive = _archive([101], workflow=KNOWLEDGE_WORKFLOW)
    assert (
        handoff.select_handoff_pull_requests(
            _event(name=KNOWLEDGE_WORKFLOW, path=RETIRED_PATH), _artifacts(archive), archive, repository=REPOSITORY
        )
        == ()
    )


def test_knowledge_workflow_builds_an_artifact_the_verifier_accepts(tmp_path) -> None:
    """The real producer shell step and the real consumer verifier agree (Issue #794, DFF-063).

    Executes the workflow's ``Build authenticated readiness handoff`` step with a
    synthetic GitHub context, then feeds the produced bytes through the canonical
    verifier exactly as merge readiness does. This binds the Knowledge producer's
    identity output to the existing canonical handoff artifact contract.
    """
    import os
    import subprocess
    from pathlib import Path

    import yaml

    root = Path(__file__).resolve().parents[1]
    document = yaml.safe_load((root / ".github/workflows/hunter-issue-agent-knowledge.yml").read_text(encoding="utf-8"))
    step = next(item for item in document["jobs"]["knowledge-ingest"]["steps"] if item.get("id") == "handoff")

    runner_temp = tmp_path / "runner-temp"
    runner_temp.mkdir()
    output = tmp_path / "github-output"
    output.touch()
    completed = subprocess.run(
        ["bash", "-e", "-c", step["run"]],
        cwd=root,
        capture_output=True,
        text=True,
        env={
            **os.environ,
            "RUNNER_TEMP": str(runner_temp),
            "GITHUB_REPOSITORY": REPOSITORY,
            "GITHUB_RUN_ID": str(RUN_ID),
            "GITHUB_RUN_ATTEMPT": str(ATTEMPT),
            "GITHUB_SHA": HEAD,
            "GITHUB_OUTPUT": str(output),
            "AFFECTED_PR_NUMBERS": "102\n101",
        },
    )
    assert completed.returncode == 0, completed.stderr
    assert "handoff_ready=true" in output.read_text(encoding="utf-8").splitlines()

    evidence = (runner_temp / "hunter-readiness-handoff" / handoff.HANDOFF_FILE).read_bytes()
    assert json.loads(evidence) == {
        "schema": handoff.HANDOFF_SCHEMA,
        "repository": REPOSITORY,
        "workflow": KNOWLEDGE_WORKFLOW,
        "run_id": RUN_ID,
        "run_attempt": ATTEMPT,
        "head_sha": HEAD,
        "pr_numbers": [101, 102],
    }
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as bundle:
        bundle.writestr(handoff.HANDOFF_FILE, evidence)
    archive = buffer.getvalue()
    assert handoff.select_handoff_pull_requests(
        _event(name=KNOWLEDGE_WORKFLOW, path=KNOWLEDGE_PATH),
        _artifacts(archive),
        archive,
        repository=REPOSITORY,
        event_name="workflow_run",
    ) == (101, 102)


def test_digest_mismatch_fails_closed() -> None:
    archive = _archive([101])
    forged = _artifacts(archive, digest="sha256:" + "0" * 64)
    assert handoff.select_handoff_pull_requests(_event(), forged, archive, repository=REPOSITORY) == ()


def test_expired_artifact_fails_closed() -> None:
    archive = _archive([101])
    assert (
        handoff.select_handoff_pull_requests(
            _event(), _artifacts(archive, expired=True), archive, repository=REPOSITORY
        )
        == ()
    )


def test_missing_artifact_fails_closed() -> None:
    archive = _archive([101])
    assert handoff.select_handoff_pull_requests(_event(), {"artifacts": []}, archive, repository=REPOSITORY) == ()


def test_ambiguous_artifact_fails_closed() -> None:
    archive = _archive([101])
    artifacts = _artifacts(archive)
    artifacts["artifacts"].append(dict(artifacts["artifacts"][0]))
    assert handoff.select_handoff_pull_requests(_event(), artifacts, archive, repository=REPOSITORY) == ()


def test_non_default_branch_run_fails_closed() -> None:
    archive = _archive([101])
    event = _event(head_branch="feature")
    assert handoff.select_handoff_pull_requests(event, _artifacts(archive), archive, repository=REPOSITORY) == ()


def test_failed_producer_run_fails_closed() -> None:
    archive = _archive([101])
    event = _event(conclusion="failure")
    assert handoff.select_handoff_pull_requests(event, _artifacts(archive), archive, repository=REPOSITORY) == ()


def test_unknown_producer_workflow_fails_closed() -> None:
    archive = _archive([101])
    event = _event(name="Some Other Workflow")
    assert handoff.select_handoff_pull_requests(event, _artifacts(archive), archive, repository=REPOSITORY) == ()


def test_wrong_repository_fails_closed() -> None:
    archive = _archive([101])
    assert handoff.select_handoff_pull_requests(_event(), _artifacts(archive), archive, repository="other/repo") == ()


def test_non_workflow_run_event_fails_closed() -> None:
    archive = _archive([101])
    assert (
        handoff.select_handoff_pull_requests(
            _event(), _artifacts(archive), archive, repository=REPOSITORY, event_name="schedule"
        )
        == ()
    )


def test_evidence_run_mismatch_fails_closed() -> None:
    document = {
        "schema": handoff.HANDOFF_SCHEMA,
        "repository": REPOSITORY,
        "workflow": WORKFLOW,
        "run_id": RUN_ID + 1,
        "run_attempt": ATTEMPT,
        "head_sha": HEAD,
        "pr_numbers": [101],
    }
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as bundle:
        bundle.writestr(handoff.HANDOFF_FILE, json.dumps(document))
    tampered = buffer.getvalue()
    artifacts = _artifacts(tampered)
    assert handoff.select_handoff_pull_requests(_event(), artifacts, tampered, repository=REPOSITORY) == ()


def test_invalid_pr_number_fails_closed() -> None:
    archive = _archive([0])
    assert handoff.select_handoff_pull_requests(_event(), _artifacts(archive), archive, repository=REPOSITORY) == ()


@pytest.mark.parametrize(("workflow", "path"), sorted(handoff.PRODUCER_WORKFLOWS.items()))
def test_every_trusted_producer_publishes_real_handoff(workflow, path, tmp_path):
    """DFF-063: every consumer-authorized producer must build and upload real evidence."""
    import os
    import subprocess
    from pathlib import Path

    import yaml

    root = Path(__file__).resolve().parents[1]
    document = yaml.safe_load((root / path).read_text())
    assert document["name"] == workflow
    consumer = yaml.safe_load((root / ".github/workflows/hunter-merge-readiness.yml").read_text())
    assert workflow in consumer[True]["workflow_run"]["workflows"]
    uploads = [
        (job["steps"], step)
        for job in document["jobs"].values()
        for step in job.get("steps", [])
        if step.get("uses", "").startswith("actions/upload-artifact@")
        and step.get("with", {}).get("name")
        == "hunter-readiness-handoff-${{ github.run_id }}-${{ github.run_attempt }}"
    ]
    assert len(uploads) == 1
    steps, upload = uploads[0]
    assert upload["with"]["path"] == "${{ runner.temp }}/hunter-readiness-handoff/readiness-handoff.json"
    assert upload["with"]["if-no-files-found"] == "error"
    builders = [
        step
        for step in steps[: steps.index(upload)]
        if "hunter-readiness-handoff-v1" in step.get("run", "") and "handoff_ready=" in step["run"]
    ]
    assert len(builders) == 1
    builder = builders[0]
    assert upload["if"] == f"steps.{builder['id']}.outputs.handoff_ready == 'true'"
    shell = builder["run"]
    runner_temp = tmp_path / "runner"
    runner_temp.mkdir()
    output = tmp_path / "output"
    output.touch()
    result = subprocess.run(
        ["bash", "-e", "-o", "pipefail", "-c", shell],
        cwd=root,
        capture_output=True,
        text=True,
        env={
            **os.environ,
            "RUNNER_TEMP": str(runner_temp),
            "GITHUB_OUTPUT": str(output),
            "GITHUB_REPOSITORY": REPOSITORY,
            "GITHUB_RUN_ID": str(RUN_ID),
            "GITHUB_RUN_ATTEMPT": str(ATTEMPT),
            "GITHUB_SHA": HEAD,
            "AFFECTED_PR_NUMBERS": "102\n101",
        },
    )
    assert result.returncode == 0, result.stderr
    assert "handoff_ready=true" in output.read_text().splitlines()
    evidence = (runner_temp / "hunter-readiness-handoff" / handoff.HANDOFF_FILE).read_bytes()
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as bundle:
        bundle.writestr(handoff.HANDOFF_FILE, evidence)
    archive = buffer.getvalue()
    assert handoff.select_handoff_pull_requests(
        _event(name=workflow, path=path), _artifacts(archive), archive, repository=REPOSITORY
    ) == (101, 102)


def test_532_retired_governance_handoff_is_not_current_authority() -> None:
    """Historical signed-format evidence is retained, never an active wake-up."""
    archive = _archive([101], workflow=RETIRED_WORKFLOW)
    event = _event(name=RETIRED_WORKFLOW, path=RETIRED_PATH)
    assert handoff.handoff_source(event, repository=REPOSITORY) is None
    assert handoff.select_handoff_pull_requests(event, _artifacts(archive), archive, repository=REPOSITORY) == ()


def test_review_artifact_identifier_has_one_shared_origin():
    import hunter_pre_ready_review as review
    import hunter_readiness_handoff as handoff

    assert review.REVIEW_RELATIVE_PATH == ".hunter/pre-ready-hostile-review.json"
    assert review.REVIEW_RELATIVE_PATH == handoff.REVIEW_RELATIVE_PATH
    # Canonicalization reader also consumes this identifier; retain the
    # existing shared origin instead of re-exporting a compatibility alias.
    import hunter_canonicalization_reader as reader

    assert reader.REVIEW_RELATIVE_PATH == handoff.REVIEW_RELATIVE_PATH
