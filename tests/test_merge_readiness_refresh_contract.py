"""Readiness refresh contract: bounded sweep wakeups, identity-only dispatch, no privileged recovery path.

Tracks the architecture merged through PR #615 (main): merge readiness wakes on
`pull_request_target`, trusted `workflow_run` completions, a 5-minute sweep and a
dispatch that carries PR identity only. Nothing here may be fixed by granting a
workflow more authority just to shorten a status delay, and no recovery path may
select a ref or accept a caller-authored payload.
"""

import pathlib

import pytest
import yaml

ROOT = pathlib.Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github/workflows"


def load(name):
    return yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))


def triggers(document):
    return document.get(True) or document.get("on")  # YAML 1.1 reads the bare key `on` as True


def test_merge_readiness_controller_holds_no_write_access_beyond_its_status():
    permissions = load("hunter-merge-readiness.yml")["permissions"]
    assert permissions["statuses"] == "write"
    assert permissions.get("contents") == "read"
    assert "actions" not in permissions or permissions["actions"] == "read"


def test_resolving_a_finding_neither_dispatches_nor_gains_actions_write():
    jobs = load("hunter-issue-agent-reconcile.yml")["jobs"]
    assert jobs["resolve-finding"]["permissions"].get("actions") == "read"
    source = (ROOT / "scripts/hunter_issue_agent_lifecycle.py").read_text(encoding="utf-8")
    resolve = source.split("def cmd_resolve", 1)[1].split("\ndef cmd_resume_bind", 1)[0]
    code = "\n".join(line for line in resolve.splitlines() if not line.strip().startswith("#"))
    assert "dispatches" not in code and "workflow_run" not in code and "workflow run" not in code
    # The resolver publishes only affected PR identities after durable writes;
    # the trusted workflow_run completion, not this job, wakes reconciliation.
    assert "_output(resolved_pr_numbers=" in code
    assert "explicit bounded recovery remains available" in code
    assert "deferred" not in code


def test_the_latency_and_recovery_are_documented_as_a_bounded_sweep():
    """The sweep's bounded role and the recovery posture must stay written down.

    The audit doc is the M1 contract the guards read, so the two claims that make
    the design safe are asserted here against both the doc and the live workflow:
    the cron is recovery, never a freshness guarantee, and recovery fails closed
    rather than escalating privilege or dispatching a ref.
    """
    audit = (ROOT / "docs/ARCHITECTURE_AUDITS/HUNTER_FAST_MERGE_M1.md").read_text(encoding="utf-8")
    on = triggers(load("hunter-merge-readiness.yml"))
    assert "the cron is a recovery path, not a freshness guarantee" in audit
    assert on["schedule"] == [{"cron": "7,22,37,52 * * * *"}]
    assert "offset 15-minute direct recovery" in audit
    assert "with PR number" in audit
    assert set((on.get("workflow_dispatch") or {}).get("inputs") or {}) == {"pr_number"}
    assert "fail closed" in audit and "fail-closed rollback" in audit
    # Recovery is never a privileged re-dispatch path: no named recovery workflow
    # exists, and none may be introduced by documentation alone.
    assert "hunter-trusted-recovery" not in audit
    assert not (WORKFLOWS / "hunter-trusted-recovery.yml").exists()


def test_no_hunter_workflow_accepts_a_dispatch_payload_or_selects_a_ref():
    """No caller-authored event, and no dispatch input that picks what gets run.

    `repository_dispatch` bodies are caller-authored execution payloads, and a
    dispatch input that selects a ref hands the run definition to whoever called
    it. Both are absent across every Hunter workflow: wakeups are GitHub events or
    a dispatch carrying PR identity only.
    """
    selectors = {"ref", "branch", "revision", "head_ref", "git_ref", "target_ref"}
    for path in sorted(WORKFLOWS.glob("hunter-*.yml")):
        on = triggers(yaml.safe_load(path.read_text(encoding="utf-8"))) or {}
        assert "repository_dispatch" not in on, path.name
        if "workflow_dispatch" not in on:
            continue
        block = on.get("workflow_dispatch") or {}
        inputs = set(block.get("inputs") or {}) if isinstance(block, dict) else set()
        assert not (inputs & selectors), path.name


def test_knowledge_receipt_producer_has_direct_trusted_pr_wakeup_and_bounded_recovery():
    """A missed GitHub cron cannot be the only path to a fresh receipt on a new head."""
    knowledge = load("hunter-issue-agent-knowledge.yml")
    on = triggers(knowledge)
    assert "pull_request_target" not in on
    assert set(on["workflow_run"]["workflows"]) == {
        "Hunter Knowledge Learning",
        "Hunter Automatic Canonicalization",
        "Hunter / Trusted Preflight Upgrade",
    }
    assert "completed" in on["workflow_run"]["types"]
    assert "workflow_dispatch" in on
    assert set(on["workflow_dispatch"]["inputs"]) == {"pr", "replay_pr737", "expected_head", "expected_base"}
    assert on["schedule"] == [{"cron": "3,18,33,48 * * * *"}]
    job = knowledge["jobs"]["knowledge-ingest"]
    assert job["environment"] == "hunter-issue-agent-control"
    assert "github.ref == 'refs/heads/main'" in job["if"]
    assert "github.actor == github.event.repository.owner.login" in job["if"]
    checkout = next(step for step in job["steps"] if step.get("name") == "Checkout trusted main")
    assert checkout["with"]["ref"] == "${{ github.sha }}"
    assert checkout["with"]["persist-credentials"] is False
    assert "pull_request" not in str(checkout["with"]["ref"])


def test_knowledge_binds_target_producer_to_base_but_ingests_associated_candidate():
    job = load("hunter-issue-agent-knowledge.yml")["jobs"]["knowledge-ingest"]
    condition = job["if"]
    assert "github.event.workflow_run.pull_requests[1] == null" in condition
    assert "github.event.workflow_run.pull_requests[0].base.repo.id == github.event.repository.id" in condition
    assert "github.event.workflow_run.pull_requests[0].base.ref == 'main'" in condition
    assert "github.event.workflow_run.event == 'pull_request_review_comment'" in condition
    assert "github.event.workflow_run.pull_requests[0].head.sha == github.event.workflow_run.head_sha" in condition
    assert "github.event.workflow_run.run_attempt == 1" in condition
    step = next(step for step in job["steps"] if step.get("id") == "ingest")
    assert "EVENT_HEAD" not in step["env"]
    assert "knowledge-ingest --native-event" in step["run"]
    assert "inputs.pr == '863'" in condition
    assert "inputs.expected_base == github.sha" in condition
    assert "github.run_attempt == '1'" in condition
    assert step["env"]["EXPECTED_HEAD"] == "${{ inputs.expected_head }}"
    assert step["env"]["EXPECTED_BASE"] == "${{ inputs.expected_base }}"
    assert '--pr "$BACKFILL_PR" --expected-head "$EXPECTED_HEAD" --expected-base "$EXPECTED_BASE"' in step["run"]


def test_knowledge_receipt_completion_wakes_same_trusted_readiness_controller():
    """Issue #588 post-rollout canary: producer and consumer share the event contract."""
    producer = load("hunter-issue-agent-knowledge.yml")
    consumer = load("hunter-merge-readiness.yml")
    producer_events = triggers(producer)
    consumer_events = triggers(consumer)
    assert "pull_request_target" not in producer_events
    assert set(producer_events["workflow_run"]["workflows"]) == {
        "Hunter Knowledge Learning",
        "Hunter Automatic Canonicalization",
        "Hunter / Trusted Preflight Upgrade",
    }
    assert producer["name"] in consumer_events["workflow_run"]["workflows"]
    assert "completed" in consumer_events["workflow_run"]["types"]
    admission = consumer["jobs"]["controller"]["if"]
    assert admission.startswith("github.ref == format('refs/heads/{0}', github.event.repository.default_branch)")
    assert "github.event.workflow_run.conclusion != 'success'" in admission
    assert "toJSON(github.event.workflow_run.pull_requests) == '[]'" in admission
    assert "github.event.workflow_run.name == 'Hunter / Issue Agent Knowledge'" in admission
    assert "github.event.workflow_run.head_branch == github.event.repository.default_branch" in admission
    assert ".github/workflows/hunter-issue-agent-knowledge.yml" in admission
    assert "github.event.workflow_run.head_repository.full_name == github.repository" in admission
    assert "github.event.workflow_run.event == 'schedule'" not in admission


def test_knowledge_receipt_recovery_uses_bounded_stale_only_sweep():
    """Issue #588 recurrence: fresh owner disposition must not wait ten minutes.

    GitHub schedules are best-effort; this is a bounded recovery cadence, not
    proof of immediate wakeup or authority to bypass the signed ledger.
    """
    workflow = load("hunter-issue-agent-knowledge.yml")
    on = triggers(workflow)
    assert on["schedule"] == [{"cron": "3,18,33,48 * * * *"}]
    assert "repository_dispatch" not in on
    assert set(on["workflow_run"]["workflows"]) == {
        "Hunter Knowledge Learning",
        "Hunter Automatic Canonicalization",
        "Hunter / Trusted Preflight Upgrade",
    }
    assert workflow["permissions"] == {}
    job = workflow["jobs"]["knowledge-ingest"]
    assert job["environment"] == "hunter-issue-agent-control"
    assert job["permissions"]["contents"] == "write"
    assert job["permissions"]["checks"] == "write"
    assert "github.ref == 'refs/heads/main'" in job["if"]
    assert "github.event_name == 'schedule'" in job["if"]
    step = next(step for step in job["steps"] if step.get("id") == "ingest")
    assert "knowledge-ingest --refresh-stale" in step["run"]


def _check_run_budget(script: str, location: str) -> None:
    units = len(script.encode("utf-16-le")) // 2
    assert units <= 21_000, f"{location}: {units} exceeds Actions run budget 21000"


def test_actions_run_budget_boundary():
    _check_run_budget("x" * 21_000, "limit")
    with pytest.raises(AssertionError, match="21001 exceeds"):
        _check_run_budget("x" * 20_999 + "🚀", "overflow")


def test_workflow_run_blocks_fit_actions_budget():
    for path in sorted(WORKFLOWS.iterdir()):
        if path.suffix not in {".yml", ".yaml"} or not path.is_file():
            continue
        for name, job in load(path.name)["jobs"].items():
            for index, step in enumerate(job.get("steps", [])):
                if "run" in step:
                    _check_run_budget(step["run"], f"{path.name}/{name}/steps[{index}]")


def test_knowledge_refresh_selects_only_missing_or_stale_exact_check(monkeypatch):
    from datetime import UTC, datetime, timedelta

    import hunter_issue_agent_lifecycle as lifecycle

    now = datetime.now(UTC)
    head = "a" * 40
    check = {
        "name": "Hunter Knowledge Receipt / PR #863",
        "external_id": f"knowledge-receipt:v1:863:{head}",
        "head_sha": head,
        "app": {"slug": "github-actions"},
        "status": "completed",
        "conclusion": "success",
        "output": {"summary": "valid verdict"},
        "completed_at": (now - timedelta(minutes=5)).isoformat(),
    }
    assert lifecycle._knowledge_receipt_refresh_required([], 863, head)
    assert not lifecycle._knowledge_receipt_refresh_required([check], 863, head)
    assert lifecycle._knowledge_receipt_refresh_required([check], 864, head)
    assert lifecycle._knowledge_receipt_refresh_required([check], 863, "b" * 40)
    check["completed_at"] = (now - timedelta(minutes=31)).isoformat()
    assert lifecycle._knowledge_receipt_refresh_required([check], 863, head)

    # Through the real scheduled entry point: a fresh exact receipt must not
    # read reviewer threads, the signed ledger or invoke any Writer.
    from types import SimpleNamespace

    import hunter_collect_learning_observations as collector

    repo = {
        "id": 1292945327,
        "full_name": "fafa33/Project-Hunter",
        "default_branch": "main",
        "owner": {"id": 34549283, "login": "fafa33"},
    }
    check["completed_at"] = now.isoformat()
    pull = {"number": 863, "head": {"sha": head, "repo": repo}, "base": {"sha": "b" * 40, "ref": "main", "repo": repo}}
    requests = []

    def get(path):
        requests.append(path)
        payload = repo if path.endswith("Project-Hunter") else [pull]
        return lifecycle.control.Read("ok", payload)

    def checks(repository, token, method, path):
        requests.append(path)
        assert method == "GET"
        return {"check_runs": [check]}

    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_EVENT_NAME", "schedule")
    monkeypatch.setattr(lifecycle, "_writer", lambda *a: object())
    monkeypatch.setattr(lifecycle, "_github", lambda *a: SimpleNamespace(get=get))
    monkeypatch.setattr(lifecycle, "_secret", lambda *a: "fixture")
    monkeypatch.setattr(lifecycle.control, "require_anchor", lambda *a: None)
    monkeypatch.setattr(lifecycle, "_store", lambda *a, **k: pytest.fail("fresh receipt read the ledger"))
    monkeypatch.setattr(collector, "_review_threads", lambda *a: pytest.fail("fresh receipt read threads"))
    monkeypatch.setattr(collector.governance, "request_json", checks)
    cfg = SimpleNamespace(repository=repo["full_name"], repository_id=repo["id"], owner_login="fafa33")
    args = SimpleNamespace(refresh_stale=True, replay_pr737=False, expected_head=None, pr=None)
    assert lifecycle.cmd_knowledge_ingest(cfg, args) == 0
    assert len(requests) == 3
