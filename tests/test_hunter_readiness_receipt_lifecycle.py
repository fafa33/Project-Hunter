"""Focused #532/#844 tests for the existing receipt publication boundary."""

import hashlib
import io
import json
import zipfile
from datetime import UTC, datetime, timedelta
from pathlib import Path

import hunter_merge_readiness_v2 as core
import hunter_readiness_handoff as handoff
import pytest

HEAD = "a" * 40
BASE = "b" * 40
REPO = "fafa33/Project-Hunter"
RUN_URL = f"https://github.com/{REPO}/actions/runs/50"


def hosted(monkeypatch, tmp_path):
    out = tmp_path / "output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(out))
    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path))
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_EVENT_NAME", "workflow_run")
    monkeypatch.setattr(core, "RUN_URL", RUN_URL)
    monkeypatch.setattr(core, "request_json", lambda *_args, **_kwargs: {"state": "closed"})
    monkeypatch.setattr(core, "REPO", REPO)
    monkeypatch.setattr(
        core,
        "_owner_receipt_run",
        lambda: {
            "schema": handoff.OWNER_SCHEMA,
            "repository": REPO,
            "run_id": 50,
            "run_attempt": 1,
            "controller_sha": BASE,
            "receipts": [],
        },
    )
    return out


def test_receipt_renewal_uses_normal_run_only_when_due(monkeypatch):
    prior = {}
    calls = []

    def rest(method, path, body=None):
        calls.append((method, path))
        if path == f"commits/{HEAD}/status":
            return {"statuses": [prior] if prior else []}
        if path == "pulls/848":
            return {"state": "open", "draft": False, "head": {"sha": HEAD}, "base": {"ref": "main", "sha": BASE}}
        return dict(body, id=1)

    monkeypatch.setattr(core, "request_json", rest)
    decision = core.Decision("success", "ready")
    status = core.publish(HEAD, decision, expected_pr=(848, BASE))
    assert status
    prior.update(status, created_at=(datetime.now(UTC) - timedelta(days=2)).isoformat())
    calls.clear()
    assert core.publish(HEAD, decision, expected_pr=(848, BASE)) is None
    assert calls == [("GET", f"commits/{HEAD}/status")]
    prior["created_at"] = (datetime.now(UTC) - timedelta(days=6, hours=2)).isoformat()
    calls.clear()
    assert core.publish(HEAD, decision, expected_pr=(848, BASE))
    assert calls == [("GET", f"commits/{HEAD}/status"), ("GET", "pulls/848"), ("POST", f"statuses/{HEAD}")]
    prior.update(created_at=datetime.now(UTC).isoformat(), description="ready")
    assert core.publish(HEAD, decision, expected_pr=(848, BASE))  # legacy green carried no attributable receipt


def test_multi_pr_keeps_only_successful_receipt_and_reports_partial_failure(monkeypatch, tmp_path):
    output = hosted(monkeypatch, tmp_path)
    monkeypatch.setattr(core, "candidate_prs", lambda: (848, 847))

    def decide(pr, **_kwargs):
        if pr == 847:
            raise RuntimeError("fixture")
        return HEAD, core.Decision("success", "ready")

    monkeypatch.setattr(core, "decide", decide)
    monkeypatch.setattr(
        core,
        "publish",
        lambda *_args, **_kwargs: {
            "id": 620,
            "context": core.CONTEXT,
            "state": "success",
            "description": "ready",
            "target_url": RUN_URL,
        },
    )
    assert core.main() == 0  # Workflow's last reporting step records the partial failure after upload.
    data = json.loads((tmp_path / handoff.OWNER_FILE).read_text())
    assert [row["pr"] for row in data["receipts"]] == [848]
    assert set(output.read_text().splitlines()) == {"receipt_required=true", "partial_failure=true"}


def test_mandatory_receipt_missing_is_not_a_silent_success(monkeypatch, tmp_path):
    output = hosted(monkeypatch, tmp_path)
    monkeypatch.setattr(core, "candidate_prs", lambda: (848,))
    monkeypatch.setattr(core, "decide", lambda *_args, **_kwargs: (HEAD, core.Decision("success", "ready")))
    monkeypatch.setattr(
        core,
        "publish",
        lambda *_args, **_kwargs: {
            "id": 620,
            "context": core.CONTEXT,
            "state": "success",
            "description": "ready",
            "target_url": RUN_URL,
        },
    )
    monkeypatch.setattr(core, "_write_owner_receipt", lambda *_: None)
    assert core.main() == 1
    assert "receipt_required=true" in output.read_text()
    assert not (tmp_path / handoff.OWNER_FILE).exists()


@pytest.mark.parametrize(
    ("run_conclusion", "publish", "upload", "report", "present", "accepted"),
    [
        ("success", "success", "success", "skipped", True, True),
        ("failure", "success", "success", "failure", True, True),
        ("failure", "failure", "success", "failure", True, False),
        ("failure", "success", "failure", "failure", True, False),
        ("failure", "success", "success", "skipped", True, False),
        ("cancelled", "success", "success", "failure", True, False),
        ("failure", "success", "success", "failure", False, False),
    ],
)
def test_partial_run_provenance_requires_exact_successful_publication_steps(
    run_conclusion, publish, upload, report, present, accepted
):
    repository = {"id": 8, "full_name": REPO}
    status = {
        "id": 620,
        "context": core.CONTEXT,
        "state": "success",
        "description": "verified",
        "target_url": RUN_URL,
        "url": f"https://api.github.com/repos/{REPO}/statuses/{HEAD}",
        "creator": {"login": "github-actions[bot]"},
    }
    doc = {
        "schema": handoff.OWNER_SCHEMA,
        "repository": REPO,
        "run_id": 50,
        "run_attempt": 1,
        "controller_sha": BASE,
        "receipts": [{"pr": 848, "head_sha": HEAD, "status_id": 620, "description": "verified"}],
    }
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as archive:
        archive.writestr(handoff.OWNER_FILE, json.dumps(doc))
    blob = stream.getvalue()
    steps = [
        {"name": name, "status": "completed", "conclusion": outcome}
        for name, outcome in (
            (handoff.OWNER_PUBLISH_STEP, publish),
            (handoff.OWNER_UPLOAD_STEP, upload),
            (handoff.OWNER_PARTIAL_STEP, report),
        )
    ]
    completed = {"status": "completed", "conclusion": run_conclusion, "head_sha": BASE}
    artifact = {
        "id": 52,
        "name": handoff.owner_receipt_name(50, 1),
        "expired": False,
        "size_in_bytes": len(blob),
        "digest": "sha256:" + hashlib.sha256(blob).hexdigest(),
        "workflow_run": {
            "id": 50,
            "repository_id": 8,
            "head_repository_id": 8,
            "head_branch": "main",
            "head_sha": BASE,
        },
    }
    responses = {
        "actions/runs/50": completed
        | {
            "id": 50,
            "run_attempt": 1,
            "path": handoff.OWNER_WORKFLOW_PATH,
            "event": "workflow_run",
            "head_branch": "main",
            "repository": repository,
            "head_repository": repository,
        },
        "actions/runs/50/attempts/1/jobs?per_page=100": {
            "total_count": 1,
            "jobs": [
                completed
                | {
                    "name": handoff.OWNER_JOB,
                    "run_id": 50,
                    "run_attempt": 1,
                    "steps": steps,
                    "check_run_url": f"https://api.github.com/repos/{REPO}/check-runs/51",
                }
            ],
        },
        "check-runs/51": completed | {"id": 51, "name": handoff.OWNER_JOB, "app": {"id": 15368}},
        "actions/runs/50/artifacts?per_page=100": {
            "total_count": int(present),
            "artifacts": [artifact] if present else [],
        },
    }

    def check(pr=848, base=BASE):
        return handoff.verify_owner_status_receipt(
            status,
            15368,
            repository=REPO,
            pr_number=pr,
            head_sha=HEAD,
            controller_sha=base,
            get=responses.__getitem__,
            get_bytes=lambda _path: blob,
        )

    assert check() is accepted
    assert not check(pr=847)  # a successful sibling does not confer any proof on the failed PR
    assert not check(base="c" * 40)


def test_scoped_scope_and_base_switch_remain_fail_closed(monkeypatch, tmp_path):
    hosted(monkeypatch, tmp_path)
    monkeypatch.setenv("GITHUB_EVENT_NAME", "workflow_dispatch")
    monkeypatch.setattr(core, "event_payload", lambda: {"inputs": {"pr_number": "848"}})
    monkeypatch.setattr(core, "open_pull_requests", lambda: pytest.fail("manual recovery must not sweep"))
    assert core.candidate_prs() == (848,)
    snapshots = iter(
        {"state": "open", "draft": False, "head": {"sha": HEAD}, "base": {"sha": base, "ref": "main"}}
        for base in (BASE, "c" * 40)
    )
    monkeypatch.setattr(core, "request_json", lambda *args, **kwargs: next(snapshots))
    monkeypatch.setattr(
        core, "_merge_completion", lambda *_args, **_kwargs: core.CompletionVerdict(True, "OWNER_READY", "fixture")
    )
    assert core.decide_completion(848).state == "HEAD_DIVERGENCE"


def test_workflow_requires_receipt_and_reports_partial_last():
    import yaml

    root = Path(__file__).resolve().parents[1]
    workflow = yaml.safe_load((root / handoff.OWNER_WORKFLOW_PATH).read_text())
    steps = workflow["jobs"]["controller"]["steps"]
    by_name = {step["name"]: step for step in steps}
    upload = by_name[handoff.OWNER_UPLOAD_STEP]
    assert steps[-1]["name"] == handoff.OWNER_PARTIAL_STEP
    assert upload["with"]["if-no-files-found"] == "error"
    assert upload["with"]["retention-days"] * 86400 > handoff.OWNER_RENEWAL_SECONDS
    assert "steps.publish.outputs.receipt_required" in upload["if"]
    assert by_name[handoff.OWNER_PARTIAL_STEP]["run"] == "exit 1"
