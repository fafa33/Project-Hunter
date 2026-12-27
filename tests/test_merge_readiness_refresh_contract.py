"""Readiness refresh contract: bounded sweep wakeups, identity-only dispatch, no privileged recovery path.

Tracks the architecture merged through PR #615 (main): merge readiness wakes on
`pull_request_target`, trusted `workflow_run` completions, a 5-minute sweep and a
dispatch that carries PR identity only. Nothing here may be fixed by granting a
workflow more authority just to shorten a status delay, and no recovery path may
select a ref or accept a caller-authored payload.
"""

import itertools
import os
import pathlib
import subprocess

import pytest
import yaml

ROOT = pathlib.Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github/workflows"


def load(name):
    return yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))


def triggers(document):
    return document.get(True) or document.get("on")  # YAML 1.1 reads the bare key `on` as True


def test_merge_readiness_wakes_on_trusted_events_with_identity_only_dispatch():
    on = triggers(load("hunter-merge-readiness.yml"))
    assert "pull_request_target" in on and "workflow_run" in on
    # The same completion-by-completion wakeup list the M1 contract documents.
    assert set(on["workflow_run"]["workflows"]) == {
        "CI",
        "Dependency review",
        "Hunter Governance Review Reconcile",
        "Hunter / Issue Agent Knowledge",
        "Hunter / Pre-PR Preflight",
        "Hunter / Trusted Preflight Upgrade",
        "CodeQL default setup bridge",
    }
    assert on["schedule"] == [{"cron": "7,22,37,52 * * * *"}]
    # Recovery is the sweep plus the default-branch reconcile workflow. The manual
    # wake carries PR identity only -- no ref selection -- and no
    # `repository_dispatch` payload path exists for any caller to author.
    assert "repository_dispatch" not in on
    assert set((on.get("workflow_dispatch") or {}).get("inputs") or {}) == {"pr_number"}
    reconcile = WORKFLOWS / "hunter-governance-reconcile.yml"
    assert reconcile.exists()
    # Reconcile is the privileged wake path, and it must never run the
    # candidate's own definition.
    assert "pull_request" not in triggers(load(reconcile.name))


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
    assert set(on["workflow_run"]["workflows"]) == {"Hunter Knowledge Learning", "Hunter Automatic Canonicalization"}
    assert "completed" in on["workflow_run"]["types"]
    assert "workflow_dispatch" in on
    assert "schedule" not in on
    job = knowledge["jobs"]["knowledge-ingest"]
    assert job["environment"] == "hunter-issue-agent-control"
    assert "github.ref == 'refs/heads/main'" in job["if"]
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


def test_knowledge_receipt_recovery_uses_bounded_trusted_five_minute_sweep():
    """Issue #588 recurrence: fresh owner disposition must not wait ten minutes.

    GitHub schedules are best-effort; this is a bounded recovery cadence, not
    proof of immediate wakeup or authority to bypass the signed ledger.
    """
    workflow = load("hunter-issue-agent-knowledge.yml")
    on = triggers(workflow)
    assert "schedule" not in on
    assert "repository_dispatch" not in on
    assert set(on["workflow_run"]["workflows"]) == {"Hunter Knowledge Learning", "Hunter Automatic Canonicalization"}
    assert workflow["permissions"] == {}
    job = workflow["jobs"]["knowledge-ingest"]
    assert job["environment"] == "hunter-issue-agent-control"
    assert job["permissions"]["contents"] == "write"
    assert job["permissions"]["checks"] == "write"
    assert "github.ref == 'refs/heads/main'" in job["if"]


def test_direct_sweeps_and_reconcile_recovery_are_bounded_and_offset():
    direct = triggers(load("hunter-merge-readiness.yml"))["schedule"]
    reconcile = triggers(load("hunter-governance-reconcile.yml"))["schedule"]
    assert reconcile == [{"cron": "3,18,33,48 * * * *"}]
    field, separator, recurring = direct[0]["cron"].partition(" ")
    assert separator and recurring == "* * * *"
    assert field == "7,22,37,52"
    minutes = [int(value) for value in field.split(",")]
    boundaries = [*minutes, minutes[0] + 60]
    assert all(b - a == 15 for a, b in itertools.pairwise(boundaries))
    assert set(minutes).isdisjoint({3, 18, 33, 48})


def _run_reconcile_refresh(tmp_path, *, event, mode, bound=False):
    workflow = load("hunter-governance-reconcile.yml")
    body = next(step["run"] for step in workflow["jobs"]["reconcile"]["steps"] if step.get("id") == "reconcile")
    assert "${{" not in body
    prelude = r"""
gh() {
  case "$*" in
    *'/pulls?state=open&base=main&per_page=100'*)
      echo 'MOCK_LIST' >&2
      if [[ "$MODE" == error ]]; then return 44; fi
      if [[ "$MODE" == cap ]]; then
        local page="${2##*page=}"
        jq -cn --arg sha "$FIRST_HEAD" --argjson page "$page" '[range(1;101) | {number: (($page - 1) * 100 + .), head: {sha: $sha}}]'
        return
      fi
      case "$MODE" in
        empty) printf '[]\n' ;;
        malformed) printf '{"not":"an array"}\n' ;;
        extra) printf '[{"number":42,"head":{"sha":"%s\\tignored"}}]\n' "$FIRST_HEAD" ;;
        duplicate) printf '[{"number":42,"head":{"sha":"%s"}},{"number":42,"head":{"sha":"%s"}}]\n' "$FIRST_HEAD" "$SECOND_HEAD" ;;
        *) printf '[{"number":42,"head":{"sha":"%s"}},{"number":57,"head":{"sha":"%s"}}]\n' "$FIRST_HEAD" "$SECOND_HEAD" ;;
      esac
      ;;
    *'/actions/workflows/codeql-default-setup-bridge.yml/runs?'*)
      printf 'MOCK_BRIDGE_CANDIDATES\n' >&2
      if [[ "$MODE" == late_codeql ]]; then
        jq -cn --arg good "$FIRST_HEAD" --arg stale "$SECOND_HEAD" '
          def row($n; $head; $age):
            {id: $n, event:"pull_request", conclusion:"failure", run_attempt:1,
             created_at: ((now - $age) | strftime("%Y-%m-%dT%H:%M:%SZ")),
             head_sha:$head, pull_requests:[{number:$n}]};
          {workflow_runs:[row(42;$good;900),row(42;$good;1000),row(57;$good;900),
            row(57;$stale;3600), (row(57;$stale;900)|.run_attempt=2)]}'
      elif [[ "$MODE" == bridge_list_error ]]; then return 44
      else printf '{"workflow_runs":[]}\n'; fi
      ;;
    *'/pulls?per_page=2'*)
      printf 'MOCK_ASSOCIATION\n' >&2
      if [[ "$MODE" == association_error ]]; then return 44; fi
      if [[ "$MODE" == ambiguous || "$MODE" == empty ]]; then return 0; fi
      printf '42\n'
      ;;
    'pr list '*) printf 'MOCK_SEARCH\n' >&2; printf '42\n' ;;
    *'/pulls/42'*)
      printf 'MOCK_DETAIL 42\n' >&2
      if [[ "$MODE" == reviewer_closed && "$*" == *'.state == "open"'* ]]; then return 0; fi
      printf '%s\n' "$SECOND_HEAD"
      ;;
    *'/pulls/57'*) printf 'MOCK_DETAIL 57\n' >&2; printf '%s\n' "$SECOND_HEAD" ;;
    *) echo "Unexpected mocked API call" >&2; return 93 ;;
  esac
}
python() {
  printf 'MOCK_CHILD %s\n' "$*"
  case "$MODE:$*" in
    quota_codeql:*" --recover "*|quota_governance:*" governance "*|quota_orchestration:*" ensure "*)
      printf '1060\n' > "$HUNTER_RECONCILE_CORE_RESET_FILE"
      return 4
      ;;
  esac
  if [[ "$MODE" == race && "$*" == *" governance "* && "$*" == *" --pr 42 "* ]]; then
    return 5
  fi
}
"""
    output = tmp_path / "github-output"
    output.touch()
    producer_name, producer_path = {
        "target_review": ("Hunter Governance Review", ".github/workflows/hunter-governance-review.yml"),
        "target_wrong_path": ("Hunter Governance Review", ".github/workflows/other.yml"),
        "native_ok": ("CodeQL", "dynamic/github-code-scanning/codeql"),
        "quota_codeql": ("CodeQL", "dynamic/github-code-scanning/codeql"),
        "native_failed": ("CodeQL", "dynamic/github-code-scanning/codeql"),
        "alias": ("Hunter Governance Review", ".github/workflows/hunter-governance-review.yml"),
        "manual_review": ("Hunter Governance Review", ".github/workflows/hunter-governance-review.yml"),
        "reviewer_completion": ("Hunter Reviewer Collector", ".github/workflows/hunter-reviewer-collector.yml"),
        "reviewer_closed": ("Hunter Reviewer Collector", ".github/workflows/hunter-reviewer-collector.yml"),
    }.get(mode, ("CodeQL default setup bridge", ".github/workflows/codeql-default-setup-bridge.yml"))
    target = mode.startswith("target_")
    if target and mode not in {"target_review", "target_wrong_path"}:
        producer_name = "Hunter / Trusted Preflight Upgrade"
        producer_path = ".github/workflows/hunter-trusted-preflight-upgrade.yml"
    return subprocess.run(
        ["bash", "-c", prelude + "\n" + body],
        env={
            "PATH": os.defpath,
            "GITHUB_REPOSITORY": "fafa33/Project-Hunter",
            "GITHUB_OUTPUT": str(output),
            "RUNNER_TEMP": str(tmp_path) if mode.startswith("quota_") or mode == "stale_handoff" else "",
            "MODE": mode,
            "FIRST_HEAD": "1" * 40,
            "GITHUB_EVENT_NAME": event,
            "EVENT_PR_NUMBER": "42",
            "EVENT_WORKFLOW_RUN_NAME": producer_name,
            "EVENT_WORKFLOW_RUN_ATTEMPT": "2" if mode == "bridge_retry" else "1",
            "EVENT_WORKFLOW_RUN_CONCLUSION": (
                "success" if target or mode in {"native_ok", "bridge_ok", "quota_codeql"} else "failure"
            ),
            "EVENT_PR_BASE_SHA": "3" * 40 if mode == "target_base" else "1" * 40,
            "EVENT_PR_BASE_REF": "other" if mode == "target_ref" else "main",
            "EVENT_REPOSITORY_ID": "123",
            "EVENT_PR_BASE_REPO": "456" if mode == "target_repo" else "123",
            "EVENT_PR_HEAD_SHA": "" if mode == "target_missing" else ("4" if mode == "target_stale" else "2") * 40,
            "EVENT_WORKFLOW_RUN_EVENT": (
                "pull_request_target"
                if target
                else (
                    "workflow_run"
                    if mode == "alias"
                    else ("pull_request" if producer_name == "CodeQL default setup bridge" else "workflow_dispatch")
                )
            ),
            "EVENT_WORKFLOW_RUN_PATH": producer_path,
            "EVENT_WORKFLOW_RUN_TITLE": (
                "Hunter Reviewer Collector PR 42" if mode in {"reviewer_completion", "reviewer_closed"} else ""
            ),
            "EVENT_WORKFLOW_RUN_HEAD_SHA": (
                "1" * 40
                if target
                else (
                    "bad"
                    if mode == "malformed_sha"
                    else ("1" if mode in {"stale_event", "stale_handoff"} else "2") * 40
                )
            ),
            "EVENT_WORKFLOW_RUN_PR_NUMBER": (("bad" if mode == "malformed_association" else "42") if bound else ""),
            "EVENT_WORKFLOW_RUN_OTHER_PR_NUMBER": "57" if mode == "multiple" else "",
            "SECOND_HEAD": "2" * 40,
        },
        capture_output=True,
        text=True,
        check=False,
        timeout=15,
    )


@pytest.mark.parametrize("event", ["schedule", "push", "workflow_dispatch"])
def test_full_reconcile_uses_paginated_head_bindings_without_duplicate_gets(tmp_path, event):
    result = _run_reconcile_refresh(tmp_path, event=event, mode="valid")
    assert result.returncode == 0, result.stderr
    assert result.stderr.count("MOCK_LIST") == 1
    assert "MOCK_DETAIL" not in result.stderr
    for number, head in [(42, "1" * 40), (57, "2" * 40)]:
        relevant = [
            line for line in result.stdout.splitlines() if line.startswith("MOCK_CHILD ") and f"--pr {number} " in line
        ]
        assert len(relevant) == 2
        assert all("--recover" not in line for line in relevant)
        assert all(head in line for line in relevant)


@pytest.mark.parametrize("mode", ["malformed", "extra", "duplicate", "error"])
def test_incomplete_reconcile_head_inventory_fails_closed_before_children(tmp_path, mode):
    result = _run_reconcile_refresh(tmp_path, event="schedule", mode=mode)
    assert result.returncode != 0
    assert "MOCK_CHILD" not in result.stdout
    assert "MOCK_DETAIL" not in result.stderr


def test_empty_reconcile_head_inventory_has_no_children(tmp_path):
    result = _run_reconcile_refresh(tmp_path, event="schedule", mode="empty")
    assert result.returncode == 0, result.stderr
    assert "MOCK_CHILD" not in result.stdout


def test_scoped_reconcile_retains_fresh_detail_read(tmp_path):
    result = _run_reconcile_refresh(tmp_path, event="pull_request_target", mode="valid")
    assert result.returncode == 0, result.stderr
    assert "MOCK_LIST" not in result.stderr
    assert result.stderr.count("MOCK_DETAIL 42") == 1
    assert result.stdout.count("MOCK_CHILD ") == 2
    assert "--recover" not in result.stdout
    assert all("2" * 40 in line for line in result.stdout.splitlines() if line.startswith("MOCK_CHILD "))


def test_stale_head_from_reconcile_inventory_cannot_emit_completion(tmp_path):
    result = _run_reconcile_refresh(tmp_path, event="schedule", mode="race")
    assert result.returncode != 0
    assert "MOCK_DETAIL" not in result.stderr
    assert "HEAD race for PR #42" in result.stdout
    assert "invocation completed for PR #42" not in result.stdout
    assert "invocation completed for PR #57" in result.stdout
    assert not any(line.startswith("MOCK_CHILD ") and " ensure --pr 42 " in line for line in result.stdout.splitlines())


@pytest.mark.parametrize(
    ("mode", "calls"),
    [("quota_codeql", 1), ("quota_governance", 1), ("quota_orchestration", 2)],
)
def test_confirmed_reconcile_core_quota_stops_children_and_handoff(tmp_path, mode, calls):
    event = "workflow_run" if mode == "quota_codeql" else "schedule"
    result = _run_reconcile_refresh(tmp_path, event=event, mode=mode, bound=True)
    assert result.returncode == 1, (result.stdout, result.stderr)
    assert "Confirmed GitHub core quota exhaustion" in result.stdout
    mock_children = [line for line in result.stdout.splitlines() if line.startswith("MOCK_CHILD ")]
    assert len(mock_children) == calls
    expected = "2" if event == "workflow_run" else "1"
    assert all("--pr 42 " in line and expected * 40 in line for line in mock_children)
    assert (tmp_path / "github-output").read_text() == ""
    assert not list(tmp_path.glob("hunter-reconcile-core.*"))


@pytest.mark.parametrize("mode", ["valid", "stale_event"])
def test_bound_completion_omits_search_but_requires_live_exact_head(tmp_path, mode):
    result = _run_reconcile_refresh(tmp_path, event="workflow_run", mode=mode, bound=True)
    assert result.returncode == 0, result.stderr
    assert "MOCK_SEARCH" not in result.stderr
    assert result.stderr.count("MOCK_DETAIL 42") == 1
    assert ("MOCK_CHILD" in result.stdout) == (mode == "valid")


@pytest.mark.parametrize("mode", ["valid", "stale_event", "ambiguous", "empty", "association_error"])
def test_unbound_completion_uses_one_bounded_exact_commit_lookup(tmp_path, mode):
    result = _run_reconcile_refresh(tmp_path, event="workflow_run", mode=mode)
    assert (result.returncode != 0) == (mode == "association_error"), result.stderr
    assert result.stderr.count("MOCK_ASSOCIATION") == 1
    assert "MOCK_SEARCH" not in result.stderr and "MOCK_LIST" not in result.stderr
    assert ("MOCK_DETAIL 42" in result.stderr) == (mode in {"valid", "stale_event"})
    assert ("MOCK_CHILD" in result.stdout) == (mode == "valid")


@pytest.mark.parametrize("mode", ["malformed_sha", "malformed_association", "multiple"])
def test_invalid_completion_never_searches_or_sweeps(tmp_path, mode):
    result = _run_reconcile_refresh(tmp_path, event="workflow_run", mode=mode, bound=True)
    assert result.returncode == 0, result.stderr
    assert "MOCK_" not in result.stdout + result.stderr


def test_generic_ambiguous_completion_is_rejected_before_runner():
    condition = load("hunter-governance-reconcile.yml")["jobs"]["reconcile"]["if"]
    assert "!github.event.workflow_run.pull_requests[1].number" in condition
    assert "github.event.workflow_run.head_sha != ''" in condition


def test_governance_alias_does_not_repeat_trusted_upgrade_work(tmp_path):
    for attempt in (tmp_path / "first", tmp_path / "redelivery"):
        attempt.mkdir()
        result = _run_reconcile_refresh(attempt, event="workflow_run", mode="alias", bound=True)
        assert result.returncode == 0, result.stderr
        assert "MOCK_" not in result.stdout + result.stderr
    manual = tmp_path / "manual"
    manual.mkdir()
    result = _run_reconcile_refresh(manual, event="workflow_run", mode="manual_review", bound=True)
    assert result.returncode == 0, result.stderr
    assert "MOCK_CHILD" in result.stdout


def test_duplicate_upgrade_chain_is_excluded_before_job():
    workflow = load("hunter-governance-reconcile.yml")
    assert "Hunter / Trusted Preflight Upgrade" in triggers(workflow)["workflow_run"]["workflows"]
    assert "Hunter Governance Review" in triggers(workflow)["workflow_run"]["workflows"]
    reviewer = triggers(load("hunter-governance-review.yml"))
    assert reviewer["workflow_run"] == {
        "workflows": ["Hunter / Trusted Preflight Upgrade"],
        "types": ["completed"],
    }
    assert "workflow_dispatch" in reviewer
    condition = workflow["jobs"]["reconcile"]["if"]
    assert "github.event.workflow_run.event == 'workflow_run'" in condition
    assert ".github/workflows/hunter-governance-review.yml" in condition


def test_stale_completion_has_no_readiness_handoff(tmp_path):
    result = _run_reconcile_refresh(tmp_path, event="workflow_run", mode="stale_handoff", bound=True)
    assert result.returncode == 0, (result.stdout, result.stderr)
    assert "MOCK_CHILD" not in result.stdout
    assert (tmp_path / "github-output").read_text() == "handoff_ready=false\n"
    assert not (tmp_path / "hunter-readiness-handoff").exists()


def test_reconcile_cli_accounting_does_not_invent_paginated_wire_counts():
    import subprocess

    workflow = load("hunter-governance-reconcile.yml")
    code = next(
        step["run"] for step in workflow["jobs"]["reconcile"]["steps"] if "reconcile_gh() {" in step.get("run", "")
    )
    wrapper = "reconcile_gh() {" + code.split("reconcile_gh() {", 1)[1].split("\n}", 1)[0] + "\n}"
    result = subprocess.run(
        [
            "bash",
            "-c",
            "set -eu\n"
            "gh() { printf '%s\\n' data; }\n" + wrapper + '\nreconcile_gh pull_detail api "private-path"\n'
            'reconcile_gh status_history api --paginate "private-path"\n',
        ],
        # Exercise only the local gh fallback regardless of the parent CI environment.
        env={"PATH": os.defpath},
        check=True,
        capture_output=True,
        text=True,
    )
    assert result.stdout.splitlines() == ["data", "data"]
    assert "category=pull_detail invocation=1 paginated=false wire_requests=unknown" in result.stderr
    assert "category=status_history invocation=1 paginated=true wire_requests=unknown" in result.stderr
    assert "private-path" not in result.stderr
    assert "reconcile_gh open_pr_inventory api" in code
    assert "reconcile_gh open_pr_inventory api --paginate" not in code


def test_reconcile_inventory_at_limit_fails_without_partial_processing(tmp_path):
    result = _run_reconcile_refresh(tmp_path, event="schedule", mode="cap")
    assert result.stderr.count("MOCK_LIST") == 10
    assert "Open PR inventory exceeded its 10-page bound" in result.stderr
    assert result.returncode != 0
    assert "MOCK_CHILD" not in result.stdout
    assert "MOCK_DETAIL" not in result.stderr


def test_reconcile_inventory_collects_two_pages_without_an_extra_probe():
    workflow = load("hunter-governance-reconcile.yml")
    code = next(step["run"] for step in workflow["jobs"]["reconcile"]["steps"] if step.get("id") == "reconcile")
    helper = (
        "collect_open_pr_inventory() {" + code.split("collect_open_pr_inventory() {", 1)[1].split("\n}", 1)[0] + "\n}"
    )
    fixture = r"""
reconcile_gh() {
  printf '%s\n' "${3}" >&2
  case "${3}" in
    *page=1) jq -cn '[range(1;101) | {number: ., head: {sha: ("a"*40)}}]' ;;
    *page=2) jq -cn '[{number: 101, head: {sha: ("b"*40)}}]' ;;
    *) return 80 ;;
  esac
}
"""
    result = subprocess.run(
        [
            "bash",
            "-c",
            "set -eu\nGITHUB_REPOSITORY=example/hunter\n" + fixture + helper + "\ncollect_open_pr_inventory",
        ],
        check=True,
        text=True,
        capture_output=True,
    )
    assert [line.rsplit("=", 1)[1] for line in result.stderr.splitlines()] == ["1", "2"]
    assert result.stdout.splitlines() == [*(f"{i}\t{'a' * 40}" for i in range(1, 101)), f"101\t{'b' * 40}"]


def test_review_only_completion_omits_optional_codeql_but_keeps_live_governance(tmp_path):
    result = _run_reconcile_refresh(tmp_path, event="workflow_run", mode="reviewer_completion")
    assert result.returncode == 0, (result.stdout, result.stderr)
    assert result.stderr.count("MOCK_DETAIL 42") == 1
    assert "MOCK_LIST" not in result.stderr
    assert "hunter_codeql_bridge.py --recover" not in result.stdout
    assert " governance --pr 42 " in result.stdout
    assert ("--expected-head " + "2" * 40) in result.stdout


@pytest.mark.parametrize("mode", ["late_codeql", "bridge_list_error", "valid"])
def test_scheduled_codeql_fallback_reads_one_page_and_checks_only_eligible_exact_heads(tmp_path, mode):
    result = _run_reconcile_refresh(tmp_path, event="schedule", mode=mode)
    assert result.returncode == 0, (result.stdout, result.stderr)
    assert result.stderr.count("MOCK_BRIDGE_CANDIDATES") == 1
    calls = [line for line in result.stdout.splitlines() if "hunter_codeql_bridge.py --recover" in line]
    assert len(calls) == (1 if mode == "late_codeql" else 0)
    if calls:
        assert "--pr 42 --head " + "1" * 40 in calls[0]
    assert "governance --pr 57" in result.stdout


def test_codeql_completion_keeps_canonical_recovery(tmp_path):
    result = _run_reconcile_refresh(tmp_path, event="workflow_run", mode="native_ok", bound=True)
    assert result.returncode == 0, result.stderr
    assert "hunter_codeql_bridge.py --recover" in result.stdout
    assert " governance --pr 42 " in result.stdout


def test_closed_pr_from_review_completion_uses_no_child_and_no_handoff(tmp_path):
    result = _run_reconcile_refresh(tmp_path, event="workflow_run", mode="reviewer_closed")
    assert result.returncode == 0, (result.stdout, result.stderr)
    assert result.stderr.count("MOCK_DETAIL 42") == 1
    assert "MOCK_CHILD" not in result.stdout
    assert (tmp_path / "github-output").read_text() == "handoff_ready=false\n"


def test_trusted_readiness_preserves_required_exact_head_receipt():
    workflow = load("hunter-merge-readiness.yml")
    controller = workflow["jobs"]["controller"]
    assert {k for k, v in workflow["permissions"].items() if v == "write"} == {"statuses"}
    assert "permissions" not in controller
    assert controller["if"].startswith("github.ref == format('refs/heads/{0}', github.event.repository.default_branch)")
    checkout = controller["steps"][0]
    assert checkout["with"]["ref"] == "${{ github.workflow_sha }}"
    assert checkout["with"]["persist-credentials"] is False
    assert controller["steps"][1]["run"].endswith("bootstrap_external_review_469.py readiness")
    receipts = [step for step in controller["steps"] if "actions/upload-artifact@" in step.get("uses", "")]
    assert len(receipts) == 1
    assert "steps.publish.outputs.receipt_required" in receipts[0]["if"]
    assert receipts[0]["with"]["if-no-files-found"] == "error"
    assert receipts[0]["with"]["name"] == "hunter-owner-readiness-${{ github.run_id }}-${{ github.run_attempt }}"


@pytest.mark.parametrize(
    "mode,expected",
    [("native_ok", 1), ("native_failed", 0), ("bridge_ok", 0), ("bridge_pending", 0), ("bridge_retry", 0)],
)
def test_codeql_wakeup_is_bounded(tmp_path, mode, expected):
    result = _run_reconcile_refresh(tmp_path, event="workflow_run", mode=mode, bound=True)
    assert result.returncode == 0, result.stderr
    assert result.stdout.count("hunter_codeql_bridge.py --recover") == expected
    assert "MOCK_LIST" not in result.stderr


def test_hosted_reconcile_routes_reads_and_stops_before_next_request(tmp_path) -> None:
    workflow = load("hunter-governance-reconcile.yml")
    code = next(
        step["run"] for step in workflow["jobs"]["reconcile"]["steps"] if "reconcile_gh() {" in step.get("run", "")
    )
    wrapper = "reconcile_gh() {" + code.split("reconcile_gh() {", 1)[1].split("\n}", 1)[0] + "\n}"
    marker = tmp_path / "stop"
    script = (
        r"""
set -euo pipefail
export GITHUB_ACTIONS=true
gh() { echo 'UNOBSERVED CLI' >&2; return 93; }
stop_on_confirmed_core_exhaustion() { [[ ! -s "$HUNTER_RECONCILE_CORE_RESET_FILE" ]] || exit 17; }
python() {
  if [[ "$2" == "--reconcile-receipt" ]]; then
    [[ "$3" == "$invocation_head" && "$4" == "$resolution_marker" ]] || return 94
    echo receipt >&2
    return 0
  fi
  [[ "$1 $2" == 'scripts/hunter_github_transport.py --reconcile-read' ]] || return 92
  printf '%s\n' "$3" >&2
  if [[ "$3" == */actions/artifacts/3/zip ]]; then
    printf '1060\n' > "$HUNTER_RECONCILE_CORE_RESET_FILE"
  else
    printf '%s\n' '{"head":{"sha":"bound"}}'
  fi
}
"""
        + wrapper
        + r"""
invocation_head=aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa
resolution_marker=hunter-resolution-reconcile/12/1
reconcile_gh status_write api "repos/example/project/statuses/$invocation_head"
reconcile_gh pull_detail api repos/example/project/pulls/847 --jq '.head.sha'
reconcile_gh artifact_download api repos/example/project/actions/artifacts/3/zip
reconcile_gh pull_detail api repos/example/project/pulls/848
"""
    )
    run = subprocess.run(
        ["bash", "-c", script],
        env={"PATH": os.defpath, "HUNTER_RECONCILE_CORE_RESET_FILE": str(marker)},
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert run.returncode == 17, run.stderr
    assert run.stdout.strip() == "bound"
    assert run.stderr.splitlines() == [
        "receipt",
        "repos/example/project/pulls/847",
        "repos/example/project/actions/artifacts/3/zip",
    ]


@pytest.mark.parametrize(
    "mode",
    [
        "target_upgrade",
        "target_review",
        "target_base",
        "target_ref",
        "target_repo",
        "target_missing",
        "target_stale",
        "target_wrong_path",
        "target_unbound",
    ],
)
def test_target_completion_binds_associated_candidate(tmp_path, mode):
    result = _run_reconcile_refresh(tmp_path, event="workflow_run", mode=mode, bound=mode != "target_unbound")
    assert result.returncode == 0, result.stderr
    children = [line for line in result.stdout.splitlines() if line.startswith("MOCK_CHILD ")]
    if mode in {"target_upgrade", "target_review"}:
        assert len(children) == 2
        assert all("--pr 42 " in line and "2" * 40 in line for line in children)
    else:
        assert not children
        assert (tmp_path / "github-output").read_text() in {"", "handoff_ready=false\n"}
    assert "MOCK_LIST" not in result.stderr and "MOCK_SEARCH" not in result.stderr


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
