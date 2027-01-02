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
ATTEMPT_URL = f"{RUN_URL}/attempts/1"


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
    monkeypatch.setattr(core, "TOKEN", "")
    prior = {}
    calls = []
    items = [{"name": handoff.owner_receipt_name(50, 1), "expired": False}]
    snapshot = {
        "id": 50,
        "run_attempt": 1,
        "path": handoff.OWNER_WORKFLOW_PATH,
        "head_branch": "main",
        "status": "in_progress",
    }

    def rest(method, path, body=None):
        calls.append((method, path))
        if path == f"commits/{HEAD}/status":
            return {"statuses": [prior] if prior else []}
        if path == "actions/runs/50/artifacts?per_page=100":
            return {"total_count": len(items), "artifacts": items}
        if path == "actions/runs/50/attempts/1":
            return snapshot
        if path.startswith("pulls/"):
            return {"state": "open", "draft": False, "head": {"sha": HEAD}, "base": {"ref": "main", "sha": BASE}}
        return dict(body, id=1)

    monkeypatch.setattr(core, "request_json", rest)
    monkeypatch.setattr(core, "REPO", REPO)
    decision = core.Decision("success", "ready")
    run = {"run_id": 50, "run_attempt": 1}

    def publish(pr=848):
        return core.publish(HEAD, decision, expected_pr=(pr, BASE), receipt_run=run)

    status = publish()
    assert status and status["target_url"] == ATTEMPT_URL
    prior.update(status, created_at=(datetime.now(UTC) - timedelta(days=2)).isoformat())
    calls.clear()
    assert publish() is None
    assert calls == [
        ("GET", f"commits/{HEAD}/status"),
        ("GET", "pulls/848"),
        ("GET", "actions/runs/50/artifacts?per_page=100"),
    ]
    items.clear()
    calls.clear()
    assert publish() is None
    assert all(method != "POST" for method, _ in calls)
    snapshot["status"] = "completed"
    calls.clear()
    assert publish()
    assert calls[-1] == ("POST", f"statuses/{HEAD}")
    items.append({"name": handoff.owner_receipt_name(50, 1), "expired": False})
    assert publish(pr=847)  # a new PR sharing the old HEAD/Base needs its own receipt
    prior["created_at"] = (datetime.now(UTC) - timedelta(days=6, hours=2)).isoformat()
    calls.clear()
    assert publish()
    assert calls == [("GET", f"commits/{HEAD}/status"), ("GET", "pulls/848"), ("POST", f"statuses/{HEAD}")]
    prior.update(created_at=datetime.now(UTC).isoformat(), description="ready")
    assert publish()  # legacy green carried no attributable receipt


def test_hosted_codeql_observation_uses_existing_canonical_publisher(monkeypatch):
    def check(app, identifier, *, head=HEAD, conclusion="success"):
        return {
            "id": identifier,
            "name": "CodeQL",
            "head_sha": head,
            "app": {"id": app},
            "status": "completed",
            "conclusion": conclusion,
        }

    native = check(core.codeql_bridge.NATIVE_APP, 1)
    bridge = check(core.codeql_bridge.ACTIONS_APP, 2)
    wrong_head = check(core.codeql_bridge.NATIVE_APP, 3, head=BASE)
    foreign = check(99999, 4)
    runs = [native, bridge, wrong_head, foreign]
    monkeypatch.setattr(core, "all_check_runs", lambda *_args, **_kwargs: runs)
    live = core.LiveReadinessObservation(849, {}, HEAD)
    assert live.codeql_publisher_id is None
    assert live.required_codeql_runs() == (native,)
    assert live.codeql_evidence == ("success", "Native CodeQL security policy succeeded")

    # An explicitly pinned native protection cannot fall back to the bridge.
    runs = [bridge, wrong_head, foreign]
    pinned = core.LiveReadinessObservation(849, {}, HEAD)
    pinned.codeql_publisher_id = core.codeql_bridge.NATIVE_APP
    assert pinned.required_codeql_runs() == ()

    # A native failure must veto even a successful transitional bridge.
    runs = [check(core.codeql_bridge.NATIVE_APP, 5, conclusion="failure"), bridge]
    failed = core.LiveReadinessObservation(849, {}, HEAD)
    failed.codeql_publisher_id = core.codeql_bridge.ACTIONS_APP
    assert failed.codeql_evidence == ("failure", "Native CodeQL security policy failed")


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
            "state": "pending",
            "description": core._stage_description(848, BASE),
            "target_url": ATTEMPT_URL,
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
            "state": "pending",
            "description": core._stage_description(848, BASE),
            "target_url": ATTEMPT_URL,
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
        "state": "pending",
        "description": "verified",
        "target_url": ATTEMPT_URL,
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
        "actions/runs/50/attempts/1": completed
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

    responses["actions/runs/50"] = {"run_attempt": 2, "status": "in_progress"}
    assert check() is accepted  # later attempt must not replace the status-producing attempt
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


def test_same_required_name_needs_a_successful_check_and_status():
    import hunter_github_contract as hgcc

    context = "Quality Gates"
    contract = {
        "rulesets": [
            {
                "rules": [
                    {
                        "type": "required_status_checks",
                        "parameters": {"required_status_checks": [{"context": context, "integration_id": 15368}]},
                    }
                ],
            }
        ],
    }
    run = {"name": context, "id": 20, "app": {"id": 15368}, "status": "completed", "conclusion": "success"}
    passing = {"context": context, "id": 51, "state": "success"}
    assert hgcc.verify_required_checks(contract, [run], statuses=[passing])[0]
    assert not hgcc.verify_required_checks(contract, [run], statuses=[{**passing, "state": "failure"}])[0]


def test_ambiguous_receipt_inventory_never_triggers_republication():
    paths = []

    def rest(path):
        paths.append(path)
        return {"total_count": 101, "artifacts": []}

    assert not handoff.owner_receipt_is_missing({"target_url": ATTEMPT_URL}, REPO, rest)
    assert paths == ["actions/runs/50/artifacts?per_page=100"]
    paths.clear()
    assert not handoff.owner_receipt_is_missing({"target_url": RUN_URL}, REPO, rest)
    assert not paths


def test_receipt_uploaded_before_attempt_finishes_prevents_republication():
    artifact = {"name": handoff.owner_receipt_name(50, 1), "expired": False}
    listings = iter(({"total_count": 0, "artifacts": []}, {"total_count": 1, "artifacts": [artifact]}))
    calls = []

    def rest(path):
        calls.append(path)
        if path.endswith("artifacts?per_page=100"):
            return next(listings)
        return {
            "id": 50,
            "run_attempt": 1,
            "path": handoff.OWNER_WORKFLOW_PATH,
            "head_branch": "main",
            "status": "completed",
        }

    assert not handoff.owner_receipt_is_missing({"target_url": ATTEMPT_URL}, REPO, rest)
    assert calls == [
        "actions/runs/50/artifacts?per_page=100",
        "actions/runs/50/attempts/1",
        "actions/runs/50/artifacts?per_page=100",
    ]


def test_no_green_before_verified_receipt(monkeypatch, tmp_path):
    hosted(monkeypatch, tmp_path)
    writes = []
    pr = {"state": "open", "draft": False, "head": {"sha": HEAD}, "base": {"ref": "main", "sha": BASE}}
    monkeypatch.setattr(core, "candidate_prs", lambda: (849,))
    monkeypatch.setattr(core, "decide", lambda *a, **k: (HEAD, core.Decision("success", "Eligible")))

    def api(method, path, payload=None, **kw):
        if method == "POST":
            writes.append(dict(payload, id=51))
            return writes[-1]
        if path.startswith("pulls/"):
            return pr
        if path.startswith("commits/"):
            return {"statuses": []}
        raise AssertionError(path)

    monkeypatch.setattr(core, "request_json", api)
    assert core.main() == 0
    assert [w["state"] for w in writes] == ["pending"]
    assert json.loads((tmp_path / handoff.OWNER_FILE).read_text())["receipts"][0]["status_id"] == 51


def test_ruleset_reader_is_confined(monkeypatch):
    calls = []
    monkeypatch.setattr(core, "REPO", REPO)
    monkeypatch.setattr(core, "_RULESET_READER", "reader")
    monkeypatch.setattr(core, "request_json", lambda method, path, token: calls.append((method, path, token)))
    monkeypatch.setattr(core, "_owner_receipt_run", lambda: None)
    root = f"repos/{REPO}/"
    core._ruleset_get(root + "rulesets/20523851", "normal")
    monkeypatch.setattr(core, "_owner_receipt_run", lambda: {"controller_sha": BASE})
    for path in ["rulesets/20523851", "rulesets?includes_parents=true&per_page=100&page=1"]:
        core._ruleset_get(root + path, "normal")
    for path in ["statuses/" + HEAD, "pulls/849", "rulesets/../actions", "rulesets/5?x", "actions/runs/50/artifacts"]:
        with pytest.raises(ValueError):
            core._ruleset_get(root + path, "normal")
    with pytest.raises(ValueError):
        core._ruleset_get("repos/other/project/rulesets/5", "normal")
    assert calls == [
        ("GET", "rulesets/20523851", "normal"),
        ("GET", "rulesets/20523851", "reader"),
        ("GET", "rulesets?includes_parents=true&per_page=100&page=1", "reader"),
    ]


def test_production_warning_survives_receipt_and_cannot_be_relabelled(monkeypatch):
    stage = dict(id=61, context=core.CONTEXT, state="pending", description=core._stage_description(849, BASE, True))
    final = dict(id=62, context=core.CONTEXT, state="success", description=core._ready_description(61, True))
    for row in (stage, final):
        assert len(row["description"]) <= 140
        assert "NOT complete" in row["description"] and "production-only" in row["description"]
    assert core._receipt_source([stage, final], final, 849, BASE, None, True) == stage
    assert core._receipt_source([stage, final], final, 849, BASE, None, False) is None
    final["description"] = core._ready_description(61)
    assert core._receipt_source([stage, final], final, 849, BASE, None, True) is None
    writes = []

    def api(method, path, payload=None):
        if method == "GET":
            return {"statuses": []}
        writes.append(payload)
        return dict(payload, id=67)

    monkeypatch.setattr(core, "request_json", api)
    core.publish(HEAD, core.Decision("success", core._PRODUCTION_NOTICE))
    assert writes[0]["state"] == "pending" and "NOT complete" in writes[0]["description"]
