"""Focused proofs for the scoped default-branch producer -> merge-readiness handoff.

Issue #794 / DFF-063 (Codex Finding C, PR #795): a Governance Reconcile / Issue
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

REPOSITORY = "acme/hunter"
HEAD = "a" * 40
RUN_ID = 42
ATTEMPT = 1
WORKFLOW = "Hunter Governance Review Reconcile"
PATH = ".github/workflows/hunter-governance-reconcile.yml"


def _archive(pr_numbers: list[int], *, schema: str = handoff.HANDOFF_SCHEMA) -> bytes:
    document = {
        "schema": schema,
        "repository": REPOSITORY,
        "workflow": WORKFLOW,
        "run_id": RUN_ID,
        "run_attempt": ATTEMPT,
        "head_sha": HEAD,
        "pr_numbers": pr_numbers,
    }
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as bundle:
        bundle.writestr(handoff.HANDOFF_FILE, json.dumps(document))
    return buffer.getvalue()


def _event(*, name: str = WORKFLOW, conclusion: str = "success", head_branch: str = "main") -> dict:
    return {
        "name": "workflow_run",
        "repository": {"full_name": REPOSITORY, "id": 7, "default_branch": "main"},
        "workflow_run": {
            "name": name,
            "path": PATH,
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


def test_valid_handoff_returns_scoped_prs() -> None:
    archive = _archive([102, 101])
    numbers = handoff.select_handoff_pull_requests(
        _event(), _artifacts(archive), archive, repository=REPOSITORY, event_name="workflow_run"
    )
    assert numbers == (101, 102)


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
