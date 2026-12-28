"""Shared, inert test support for independent Canonicalization contracts."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import hunter_canonicalization_candidate_pr as candidate_pr

REGISTRY = Path("docs/DEFECT_REGISTRY.json")
DISPOSITIONS = Path("docs/REVIEWER_FINDING_DISPOSITIONS.json")
HEAD = "a" * 40
BASE = "b" * 40


def _observation(
    pr: int,
    classification: str = "confirmed",
    regression_test: str = "test_compute_plan_is_pure_and_deterministic",
) -> dict[str, object]:
    if classification == "false_positive":
        classification = "false-positive"
    family = next(f for f in json.loads(REGISTRY.read_text())["families"] if f["id"] == "DFF-008")
    return {
        "source": "sonar",
        "provider": "sonar",
        "event_id": f"issue-{pr}",
        "source_pr": pr,
        "reviewed_head_sha": HEAD,
        "reviewed_base_sha": BASE,
        "reviewer": "deterministic-fixture",
        "path": "scripts/hunter_knowledge_extraction.py",
        "line": 1,
        "message": "validated recurrence",
        "availability": "available",
        "classification": classification,
        "invariant": family["invariant"] if classification == "confirmed" else "",
        "affected_paths": ["scripts/hunter_knowledge_extraction.py"] if classification == "confirmed" else [],
        "fix_reference": f"PR #{pr} focused remediation" if classification == "confirmed" else "",
        "regression_evidence": (
            # Must resolve to a real pytest target (AST-checked by
            # CanonicalIntegrationAuthority); reuse a real test in this file,
            # matching the same self-referential pattern
            # tests/test_canonicalize_learning_cli.py already uses.
            [f"tests/test_hunter_canonicalization_candidate_pr.py::{regression_test}"]
            if classification == "confirmed"
            else []
        ),
        "claimed_family_id": "DFF-008" if classification == "confirmed" else None,
    }


def _git(args: list[str], cwd: Path) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)


class RecordingRun:
    """Passes real `git` commands through; fakes `gh` so tests need no network/auth."""

    def __init__(
        self, *, existing_pr: int | None = None, fail_pr_create: bool = False, source_merged: bool = True
    ) -> None:
        self.calls: list[list[str]] = []
        self.existing_pr = existing_pr
        self.fail_pr_create = fail_pr_create
        self.pr_create_calls = 0
        self.source_merged = source_merged

    def __call__(self, command: list[str]) -> subprocess.CompletedProcess[str]:
        self.calls.append(list(command))
        if command[0] == "gh":
            return self._fake_gh(command)
        return subprocess.run(list(command), check=True, capture_output=True, text=True)

    def _fake_gh(self, command: list[str]) -> subprocess.CompletedProcess[str]:
        if command[1:3] == ["issue", "view"]:
            return subprocess.CompletedProcess(
                command,
                0,
                stdout=(
                    "## Acceptance Criteria\n- Automatic finding-to-canonical-knowledge lifecycle: "
                    "a resolved finding is turned into a canonicalization candidate branch and Draft PR.\n"
                ),
                stderr="",
            )
        if command[1:3] == ["pr", "view"]:
            stdout = "MERGED 2026-10-07T00:00:00Z" if self.source_merged else "OPEN "
            return subprocess.CompletedProcess(command, 0, stdout=stdout, stderr="")
        if command[1:3] == ["pr", "list"]:
            if "headRefName" in command:
                stdout = getattr(self, "active_branch", "")
            else:
                stdout = str(self.existing_pr) if self.existing_pr is not None else ""
            return subprocess.CompletedProcess(command, 0, stdout=stdout, stderr="")
        if command[1:3] == ["pr", "create"]:
            if self.fail_pr_create:
                raise subprocess.CalledProcessError(1, command, output="", stderr="simulated transient gh failure")
            self.pr_create_calls += 1
            return subprocess.CompletedProcess(command, 0, stdout="https://example.invalid/pull/1\n", stderr="")
        raise AssertionError(f"unexpected gh command: {command}")


class ReadOnlyRun(RecordingRun):
    def _fake_gh(self, command):
        if command[1:3] == ["pr", "view"] and "state,mergedAt,headRefOid,baseRefOid" in command:
            return subprocess.CompletedProcess(
                command,
                0,
                stdout=json.dumps(
                    {
                        "state": "MERGED" if self.source_merged else "OPEN",
                        "mergedAt": "2026-10-07T00:00:00Z",
                        "headRefOid": HEAD,
                        "baseRefOid": BASE,
                    }
                ),
                stderr="",
            )
        if (
            command[1:3] == ["pr", "view"]
            and "state,headRefOid,headRefName,baseRefName,isCrossRepository,headRepositoryOwner" in command
        ):
            return subprocess.CompletedProcess(
                command,
                0,
                stdout=json.dumps(
                    {
                        "state": "OPEN",
                        "headRefOid": self.candidate_head,
                        "headRefName": self.candidate_branch,
                        "baseRefName": "main",
                        "isCrossRepository": False,
                        "headRepositoryOwner": {"login": "fafa33"},
                    }
                ),
                stderr="",
            )
        return super()._fake_gh(command)


def _handoff_fixture(plan, raw, reader_sha):
    import hashlib
    import io
    import zipfile

    manifest = candidate_pr.make_handoff(
        plan,
        raw,
        repository="fafa33/Project-Hunter",
        run_id=7001,
        attempt=1,
        reader_sha=reader_sha,
        workflow_sha=reader_sha,
    )
    buf = io.BytesIO()
    name = f"hunter-finding-lifecycle-{plan['source_pr']}-{plan['head']}"
    with zipfile.ZipFile(buf, "w") as archive:
        archive.writestr("hunter-finding-lifecycle.json", raw)
        archive.writestr("hunter-canonicalization-handoff.json", json.dumps(manifest))
    payload = buf.getvalue()
    meta = {
        "id": 8001,
        "name": name,
        "expired": False,
        "size_in_bytes": len(payload),
        "digest": "sha256:" + hashlib.sha256(payload).hexdigest(),
        "workflow_run": {
            "id": 7001,
            "repository_id": 1292945327,
            "head_repository_id": 1292945327,
            "head_sha": plan["head"],
        },
    }
    run = {
        "id": 7001,
        "workflow_id": 368226325,
        "path": ".github/workflows/hunter-canonicalization-auto.yml",
        "status": "completed",
        "conclusion": "success",
        "event": "pull_request",
        "head_sha": plan["head"],
        "run_attempt": 1,
        "repository": {"id": 1292945327, "full_name": "fafa33/Project-Hunter"},
        "head_repository": {"id": 1292945327},
    }

    def api(endpoint):
        if endpoint == "user":
            return b'{"login":"fafa33"}'
        if endpoint.endswith("/artifacts/8001/zip"):
            return payload
        if endpoint.endswith("/artifacts/8001"):
            return json.dumps(meta).encode()
        if endpoint.endswith("/runs/7001"):
            return json.dumps(run).encode()
        raise AssertionError(endpoint)

    return manifest, payload, meta, run, api
