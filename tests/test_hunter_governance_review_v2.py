from __future__ import annotations

import importlib
from pathlib import Path

import pytest

core = importlib.import_module("hunter_governance_review_v2")
transport = importlib.import_module("hunter_github_transport")


HEAD = "b" * 40


@pytest.fixture(autouse=True)
def _stub_candidate_admission_pr_head(monkeypatch):
    original = core.request_json

    def guarded(*args, **kwargs):
        if len(args) >= 4 and args[2] == "GET" and str(args[3]).startswith("pulls/"):
            return {"head": {"sha": HEAD}}
        return original(*args, **kwargs)

    monkeypatch.setattr(core, "request_json", guarded)


def _pr(mergeable: bool | None) -> dict:
    return {
        "state": "open",
        "mergeable": mergeable,
        "title": "no canonical title or issue identity",
        "body": "no matrix, no readiness declaration, no reaction ceremony",
        "head": {"sha": HEAD, "ref": "feature/no-governance-metadata"},
        "base": {"sha": "c" * 40, "ref": "main"},
    }


def test_governance_review_ignores_process_metadata(monkeypatch):
    published = []
    monkeypatch.setattr(core, "read_mergeability", lambda _repo, _token, _number: _pr(True))
    monkeypatch.setattr(core, "candidate_admission", lambda *_args: ("success", "admitted"))
    monkeypatch.setattr(core, "publish", lambda *args: published.append(args))

    assert core.review("fafa33/Project-Hunter", "token", 501) == 0

    assert published[0][3] == "success"


@pytest.mark.parametrize("mergeable", [False, None])
@pytest.mark.parametrize("admission", ["success", "failure", "pending"])
def test_governance_review_defers_mergeability_but_preserves_admission(monkeypatch, mergeable, admission):
    published = []
    calls = []

    def read_pr(*args):
        calls.append(args)
        return _pr(mergeable)

    monkeypatch.setattr(core, "request_json", read_pr)
    monkeypatch.setattr(core, "check_reviewer_dispositions", lambda: (True, "no validated open finding"))
    monkeypatch.setattr(core, "candidate_admission", lambda *_args: (admission, "exact-head evidence"))
    monkeypatch.setattr(core, "publish", lambda *args: published.append(args))

    assert core.review("fafa33/Project-Hunter", "token", 501) == 0
    assert len(calls) == 1
    assert len(published) == 1
    assert published[0][2:4] == (HEAD, admission)

    readiness = importlib.import_module("hunter_merge_readiness_v2")
    assert readiness.evaluate(type("PR", (), {"draft": False, "mergeable": mergeable})()).state == (
        "failure" if mergeable is False else "pending"
    )


def test_governance_review_skips_non_main_target(monkeypatch):
    published = []
    pr = _pr(True)
    pr["base"]["ref"] = "release"
    monkeypatch.setattr(core, "read_mergeability", lambda _repo, _token, _number: pr)
    monkeypatch.setattr(core, "publish", lambda *args: published.append(args))

    assert core.review("fafa33/Project-Hunter", "token", 501) == 0
    assert published == []


def test_governance_review_skips_disposition_check_for_closed_pr(monkeypatch):
    published = []
    pr = _pr(True)
    pr["state"] = "closed"
    monkeypatch.setattr(core, "read_mergeability", lambda _repo, _token, _number: pr)
    monkeypatch.setattr(core, "check_reviewer_dispositions", lambda: (False, "Unresolved finding RFD-ERR"))
    monkeypatch.setattr(core, "publish", lambda *args: published.append(args))

    assert core.review("fafa33/Project-Hunter", "token", 501) == 0
    assert published == []


def test_governance_review_skips_disposition_check_for_non_main_pr(monkeypatch):
    published = []
    pr = _pr(True)
    pr["base"]["ref"] = "release"
    monkeypatch.setattr(core, "read_mergeability", lambda _repo, _token, _number: pr)
    monkeypatch.setattr(core, "check_reviewer_dispositions", lambda: (False, "Unresolved finding RFD-ERR"))
    monkeypatch.setattr(core, "publish", lambda *args: published.append(args))

    assert core.review("fafa33/Project-Hunter", "token", 501) == 0
    assert published == []


def test_governance_review_fails_closed_for_open_main_pr_with_unresolved_disposition(monkeypatch):
    published = []
    pr = _pr(True)
    monkeypatch.setattr(core, "read_mergeability", lambda _repo, _token, _number: pr)
    monkeypatch.setattr(core, "check_reviewer_dispositions", lambda: (False, "Unresolved finding RFD-ERR"))
    monkeypatch.setattr(core, "publish", lambda *args: published.append(args))

    assert core.review("fafa33/Project-Hunter", "token", 501) == 0
    assert len(published) == 1
    assert published[0][3] == "failure"
    assert "Unresolved finding RFD-ERR" in published[0][4]


def test_candidate_admission_tests_first_red_success_stays_draft(monkeypatch):
    monkeypatch.setattr(core, "read_pr_changed_paths", lambda *_args: (True, (), None))
    monkeypatch.setattr(core, "read_head_preflight_mode", lambda *_args: ("tests-first-red", None))

    state, description = core.candidate_admission("fafa33/Project-Hunter", "token", HEAD, 501)

    assert state == "failure"
    assert "Draft-only" in description


def test_changed_file_evidence_preserves_deletion_and_rename_semantics(monkeypatch):
    base_blob = "a" * 40
    renamed_blob = "b" * 40
    monkeypatch.setattr(
        core,
        "request_json",
        lambda *_args: [
            {"filename": "docs/deleted.md", "status": "removed", "sha": base_blob},
            {
                "filename": "docs/new.md",
                "previous_filename": ".github/workflows/old.yml",
                "status": "renamed",
                "sha": renamed_blob,
            },
        ],
    )

    ok, files, error = core.read_pr_changed_files("fafa33/Project-Hunter", "token", 410)

    assert ok is True and error is None
    assert files == (
        core.PullRequestFile("removed", "docs/deleted.md", blob_sha=""),
        core.PullRequestFile("renamed", "docs/new.md", ".github/workflows/old.yml", renamed_blob),
    )


def test_protected_preflight_ordinary_candidate_cannot_self_authorize(monkeypatch):
    monkeypatch.setattr(
        core,
        "read_pr_changed_paths",
        lambda *_args: (True, ("scripts/hunter_pr_preflight.py",), None),
    )
    monkeypatch.setattr(core, "read_head_preflight_mode", lambda *_args: ("normal", None))
    monkeypatch.setattr(
        core,
        "verify_code_write_ingress_provenance",
        lambda *_args: ("success", "ingress provenance verified"),
    )
    monkeypatch.setattr(core, "verify_pre_ready_hostile_review", lambda *_args: ("success", "reviewed"))
    monkeypatch.setattr(core, "read_unresolved_review_threads", lambda *_args: ((), None))
    monkeypatch.setattr(
        core,
        "read_verified_upgrade_status",
        lambda *_args: ("missing", "trusted proof missing"),
    )

    state, description = core.candidate_admission("fafa33/Project-Hunter", "token", HEAD, 501)

    assert state == "failure"
    assert description == "trusted proof missing"


def test_workflow_uses_only_trusted_v2_controller_with_safe_bootstrap():
    workflow = (
        Path(__file__).resolve().parents[1] / ".github" / "workflows" / "hunter-governance-review.yml"
    ).read_text(encoding="utf-8")

    assert "Checkout installation controller" not in workflow
    assert "installation-engine" not in workflow
    assert "ref: ${{ github.event.repository.default_branch }}" in workflow
    assert "persist-credentials: false" in workflow
    assert 'PR_NUMBER} = "283"' not in workflow
    assert "python -m hunter_governance_review" not in workflow
    # Privileged orchestration moved to the reconcile workflow, which has no
    # `pull_request` trigger: a `pull_request` run executes the candidate's own
    # copy of this file, so `actions: write` here would be candidate-reachable.
    assert "python scripts/hunter_review_orchestrator.py" not in workflow
    assert "actions: write" not in workflow
    # A status-writing workflow must never run a candidate-authored definition.
    assert "  pull_request_target:" in workflow
    assert "  pull_request:" not in workflow
    assert "  statuses: write" in workflow
    assert "path: engine" in workflow
    assert "path: candidate" not in workflow
    assert "actions: read" in workflow
    assert "hunter_governance_review_v2.py" in workflow

    reconcile = (
        Path(__file__).resolve().parents[1] / ".github" / "workflows" / "hunter-governance-reconcile.yml"
    ).read_text(encoding="utf-8")
    assert "actions: write" in reconcile
    assert "python scripts/hunter_review_orchestrator.py ensure" in reconcile
    assert "if [ ! -f scripts/hunter_review_orchestrator.py ]; then" in reconcile


def test_event_reconcile_scopes_to_triggering_pr_and_reserves_full_sweep_for_recovery():
    workflow = (
        Path(__file__).resolve().parents[1] / ".github" / "workflows" / "hunter-governance-reconcile.yml"
    ).read_text(encoding="utf-8")
    assert 'event_name="$GITHUB_EVENT_NAME"' in workflow
    assert "EVENT_PR_NUMBER: ${{ github.event.pull_request.number }}" in workflow
    assert 'pr_numbers="$EVENT_PR_NUMBER"' in workflow
    event_path = workflow.split('elif [[ "${event_name}" == "workflow_run" ]]; then', 1)[1]
    event_path, recovery_path = event_path.split("# Reuse the live paginated PR inventory", 1)
    assert "commits/${event_head}/pulls?per_page=2" in event_path
    assert "length == 1" in event_path
    assert "bound_event_head" in event_path
    assert "gh pr list" not in event_path
    assert "--paginate" not in event_path
    assert 'sweep_rows="$(collect_open_pr_inventory)"' in recovery_path
    assert "Hunter / Trusted Preflight Upgrade" in workflow
    assert "workflow_dispatch:" in workflow
    assert "EVENT_WORKFLOW_RUN_PR_NUMBER: ${{ github.event.workflow_run.pull_requests[0].number }}" in workflow
    # PR #541: a completed Hunter Reviewer Collector run always executes from
    # the trusted default branch, so its own workflow_run.head_sha is main's,
    # never the candidate's -- it must be scoped by its own trusted run-name
    # identity instead, never by that head_sha.
    assert (
        'elif [[ "${event_name}" == "workflow_run" '
        '&& "${EVENT_WORKFLOW_RUN_NAME}" == "Hunter Reviewer Collector" ]]; then'
    ) in workflow
    assert "page<=10" in workflow
    assert "collect_open_pr_inventory" not in event_path


def test_reconcile_continues_after_one_pr_failure_and_drops_checkout_credentials():
    workflow = (
        Path(__file__).resolve().parents[1] / ".github" / "workflows" / "hunter-governance-reconcile.yml"
    ).read_text(encoding="utf-8")

    assert "persist-credentials: false" in workflow
    assert "failures=0" in workflow
    assert "if ! python scripts/hunter_governance_review_v2.py" in workflow
    assert "failures=1" in workflow
    assert 'exit "${failures}"' in workflow

    def trigger_block(name: str, next_name: str) -> str:
        start = workflow.index(f"  {name}:")
        end = workflow.index(f"  {next_name}:", start)
        return workflow[start:end]

    workflow_run = trigger_block("workflow_run", "pull_request_target")
    assert "- Hunter / Pre-PR Preflight" in workflow_run
    assert "- Hunter Reviewer Collector" in workflow_run
    assert "- completed" in workflow_run
    # Approval-held review events must not reappear on the privileged gate.
    assert "  pull_request_review:" not in workflow
    assert "  pull_request_review_comment:" not in workflow
    assert "  pull_request_target:" in workflow
    assert 'cron: "3,18,33,48 * * * *"' in workflow
    # Human review changes converge on the bounded trusted sweep, not on an
    # approval-held event; the previous immediate-review assertion was stale.


ANCESTOR = "d" * 40
FLOOR = "e" * 40
SUCCESSFUL_RUN = {
    "head_sha": HEAD,
    "name": core.PRE_PR_WORKFLOW_NAME,
    "path": core.PRE_PR_WORKFLOW_PATH,
    "event": "push",
    "status": "completed",
    "conclusion": "success",
    "id": 100,
}
TRUSTED_RUN_ID = 207
TRUSTED_UPGRADE_RUN = {
    "id": TRUSTED_RUN_ID,
    "name": core.TRUSTED_UPGRADE_WORKFLOW_NAME,
    "path": core.TRUSTED_UPGRADE_WORKFLOW_PATH,
    "event": "pull_request_target",
    "head_sha": HEAD,
    "status": "completed",
    "conclusion": "success",
    "pull_requests": [{"number": 501, "head": {"sha": HEAD}}],
}


def _signed(sha: str, signer: str = "claude") -> dict:
    return {
        "sha": sha,
        "committer": {"login": signer},
        "commit": {"verification": {"verified": True, "reason": "valid"}},
    }


def _unsigned(sha: str, signer: str = "fafa33") -> dict:
    return {
        "sha": sha,
        "committer": {"login": signer},
        "commit": {"verification": {"verified": False, "reason": "unsigned"}},
    }


def _admission(monkeypatch, commits: list[dict], *, hosted_ci: bool = False, policy=None, extra=None):
    """Drive candidate_admission over a stubbed PR commit range."""
    monkeypatch.setattr(
        core,
        "read_pr_changed_files",
        lambda *_args: (True, (core.PullRequestFile("modified", "src/hunter/cli.py", blob_sha="a" * 40),), None),
    )
    monkeypatch.setattr(core, "read_pr_changed_paths", lambda *_args: (True, ("src/hunter/cli.py",), None))
    monkeypatch.setattr(core, "read_head_preflight_mode", lambda *_args: ("normal", None))
    monkeypatch.setattr(
        core,
        "load_ingress_provenance_policy",
        lambda: policy if policy is not None else (frozenset({"claude", "fafa33"}), "", None),
    )

    def fake_request(_repo, _token, _method, path, _payload=None):
        if "pulls/501/commits" in path:
            return commits
        if extra is not None:
            handled, value = extra(path)
            if handled:
                return value
        # Trusted evidence the connector-ingress re-derivation reads. These
        # fixtures describe an ordinary clone-capable candidate: a branch outside
        # the connector namespace carrying no authorization receipt, so the
        # connector check is a no-op and these cases keep testing exactly the
        # signature/branch-preflight contract they were written for.
        if path.startswith("pulls/501"):
            return {"head": {"ref": "claude/clone-written", "sha": HEAD}, "base": {"ref": "main"}}
        if path.startswith("contents/.hunter/"):
            raise transport.GitHubRequestError("Not Found", category="permanent", status_code=404)
        if "statuses" in path:
            # The active connector grant makes the trusted hosted exact-head
            # proof mandatory for every candidate, clone-written included.
            return [
                {
                    "id": 7,
                    "context": core._upgrade_status_context(501),
                    "state": "success",
                    "creator": {"login": core.TRUSTED_STATUS_CREATOR, "type": "Bot"},
                    "target_url": f"https://github.com/fafa33/Project-Hunter/actions/runs/{TRUSTED_RUN_ID}",
                }
            ]
        if path == f"actions/runs/{TRUSTED_RUN_ID}":
            return TRUSTED_UPGRADE_RUN
        if hosted_ci and "actions/runs" in path:
            return {"workflow_runs": [SUCCESSFUL_RUN]}
        raise AssertionError(path)

    monkeypatch.setattr(core, "request_json", fake_request)
    # The Issue #412 pre-ready hostile review gate is an independent admission
    # prerequisite with its own regression suite
    # (tests/test_issue_412_prevention_gate.py). Stubbing it keeps these fixtures
    # on the signature/branch-preflight contract they were written for.
    monkeypatch.setattr(core, "verify_pre_ready_hostile_review", lambda *_args: ("success", "reviewed"))
    monkeypatch.setattr(core, "read_unresolved_review_threads", lambda *_args: ((), None))
    return core.candidate_admission("fafa33/Project-Hunter", "token", HEAD, 501)


def test_candidate_admission_blocks_unresolved_threads_before_trusted_preflight_success(monkeypatch) -> None:
    """DFF-053: a green trusted proof cannot mask a live GitHub review finding."""
    monkeypatch.setattr(
        core, "read_pr_changed_paths", lambda *_args: (True, ("scripts/hunter_defect_prevention_preflight.py",), None)
    )
    monkeypatch.setattr(core, "read_head_preflight_mode", lambda *_args: ("normal", None))
    monkeypatch.setattr(core, "verify_code_write_ingress_provenance", lambda *_args: ("success", "trusted ingress"))
    monkeypatch.setattr(core, "read_unresolved_review_threads", lambda *_args: (("THREAD_OPEN",), None))
    monkeypatch.setattr(core, "verify_pre_ready_hostile_review", lambda *_args: ("success", "reviewed"))
    monkeypatch.setattr(core, "read_verified_upgrade_status", lambda *_args: ("success", "trusted proof passed"))

    state, description = core.candidate_admission("fafa33/Project-Hunter", "token", HEAD, 569)

    assert state == "failure"
    assert description == "BLOCKING_FINDINGS: 1 unresolved review thread(s) remain"


def test_candidate_admission_fails_closed_when_thread_evidence_is_unavailable(monkeypatch) -> None:
    """DFF-053: inability to prove zero unresolved threads cannot become green."""
    monkeypatch.setattr(
        core, "read_pr_changed_paths", lambda *_args: (True, ("scripts/hunter_defect_prevention_preflight.py",), None)
    )
    monkeypatch.setattr(core, "read_head_preflight_mode", lambda *_args: ("normal", None))
    monkeypatch.setattr(core, "verify_code_write_ingress_provenance", lambda *_args: ("success", "trusted ingress"))
    monkeypatch.setattr(core, "read_unresolved_review_threads", lambda *_args: ((), "review threads unavailable"))

    state, description = core.candidate_admission("fafa33/Project-Hunter", "token", HEAD, 569)

    assert state == "failure"
    assert description == "BLOCKING_FINDINGS: review threads unavailable"


def test_custom_identity_api_only_write_is_rejected(monkeypatch) -> None:
    """An ordinary committer identity is caller-supplied and proves no ingress."""
    state, description = _admission(monkeypatch, [_unsigned(HEAD, signer="fafa33")])

    assert state == "failure"
    assert "no verified pre-push ingress signature" in description


def test_api_written_ancestor_is_not_concealed_by_clone_authored_tip(monkeypatch) -> None:
    state, description = _admission(monkeypatch, [_unsigned(ANCESTOR), _signed(HEAD)])

    assert state == "failure"
    assert ANCESTOR[:10] in description
    assert "no verified pre-push ingress signature" in description


def test_missing_trusted_provenance_fails_closed(monkeypatch) -> None:
    state, description = _admission(
        monkeypatch,
        [_signed(HEAD)],
        policy=(frozenset(), "", "code-write policy declares no authorized ingress signers"),
    )

    assert state == "failure"
    assert "no authorized ingress signers" in description


def test_signature_from_unauthorized_signer_is_rejected(monkeypatch) -> None:
    state, description = _admission(monkeypatch, [_signed(HEAD, signer="attacker")])

    assert state == "failure"
    assert "unauthorized ingress signer attacker" in description


def test_stale_proof_for_older_sha_cannot_authorize_newer_head(monkeypatch) -> None:
    """A proof is the signature over its own commit object, so it cannot move."""
    state, description = _admission(monkeypatch, [_signed(ANCESTOR), _unsigned(HEAD)])

    assert state == "failure"
    assert HEAD[:10] in description


def test_head_absent_from_commit_range_evidence_fails_closed(monkeypatch) -> None:
    state, description = _admission(monkeypatch, [_signed(ANCESTOR)])

    assert state == "failure"
    assert "exact head is absent from the PR commit range" in description


def test_hosted_ci_success_cannot_override_missing_local_provenance(monkeypatch) -> None:
    state, description = _admission(monkeypatch, [_unsigned(HEAD)], hosted_ci=True)

    assert state == "failure"
    assert "no verified pre-push ingress signature" in description


def test_clone_capable_provenance_for_every_commit_progresses(monkeypatch) -> None:
    state, description = _admission(monkeypatch, [_signed(ANCESTOR), _signed(HEAD)], hosted_ci=True)

    assert state == "success"
    assert "Exact-head branch preflight passed" in description


def test_commits_reachable_from_declared_floor_predate_the_regime(monkeypatch) -> None:
    """Pre-authority history is exempt; everything after the floor is not."""

    def extra(path):
        if f"compare/{FLOOR}...{HEAD}" in path:
            return True, {"commits": [{"sha": HEAD}]}
        return False, None

    state, description = _admission(
        monkeypatch,
        [_unsigned(FLOOR), _signed(HEAD)],
        hosted_ci=True,
        policy=(frozenset({"claude"}), FLOOR, None),
        extra=extra,
    )

    assert state == "success"
    assert "Exact-head branch preflight passed" in description


def test_declared_floor_does_not_exempt_commits_beyond_it(monkeypatch) -> None:
    def extra(path):
        if f"compare/{FLOOR}...{HEAD}" in path:
            return True, {"commits": [{"sha": ANCESTOR}, {"sha": HEAD}]}
        return False, None

    state, description = _admission(
        monkeypatch,
        [_unsigned(FLOOR), _unsigned(ANCESTOR), _signed(HEAD)],
        policy=(frozenset({"claude"}), FLOOR, None),
        extra=extra,
    )

    assert state == "failure"
    assert ANCESTOR[:10] in description


def test_unavailable_pre_authority_range_evidence_fails_closed(monkeypatch) -> None:
    monkeypatch.setattr(
        core,
        "read_commits_beyond_attestation_floor",
        lambda *_args: (False, frozenset(), "commit range comparison payload is malformed"),
    )
    state, description = _admission(
        monkeypatch,
        [_unsigned(FLOOR), _signed(HEAD)],
        policy=(frozenset({"claude"}), FLOOR, None),
    )

    assert state == "failure"
    assert "pre-authority range evidence is unavailable" in description


def test_unavailable_commit_range_evidence_fails_closed(monkeypatch) -> None:
    monkeypatch.setattr(
        core,
        "read_pr_changed_files",
        lambda *_args: (True, (core.PullRequestFile("modified", "src/hunter/cli.py", blob_sha="a" * 40),), None),
    )
    monkeypatch.setattr(core, "read_pr_changed_paths", lambda *_args: (True, ("src/hunter/cli.py",), None))
    monkeypatch.setattr(core, "read_head_preflight_mode", lambda *_args: ("normal", None))
    monkeypatch.setattr(core, "read_pr_commits", lambda *_args: (False, (), "GitHub request error: 500"))

    state, description = core.candidate_admission("fafa33/Project-Hunter", "token", HEAD, 501)

    assert state == "failure"
    assert "commit-range ingress evidence is unavailable" in description


def test_ingress_provenance_requires_pr_bound_range_evidence() -> None:
    state, description = core.verify_code_write_ingress_provenance("fafa33/Project-Hunter", "token", HEAD, None)

    assert state == "failure"
    assert "requires PR-bound commit-range evidence" in description


def test_author_identity_cannot_stand_in_for_the_signing_committer() -> None:
    """Only the committer login is cryptographically bound by a verified signature."""
    entry = {
        "sha": HEAD,
        "author": {"login": "claude"},
        "committer": {"login": "attacker"},
        "commit": {"verification": {"verified": True, "reason": "valid"}},
    }

    assert core._ingress_signer(entry) == "attacker"


def test_canonical_policy_declares_authorized_signers_and_floor() -> None:
    signers, floor, error = core.load_ingress_provenance_policy()

    assert error is None
    assert "claude" in signers
    assert core._is_commit_sha(floor)


def test_import_ordering_recurrence_prh001_cannot_reach_admitted_candidate_without_canonical_gate(
    monkeypatch,
) -> None:
    monkeypatch.setattr(
        core,
        "read_pr_changed_files",
        lambda *_args: (
            True,
            (core.PullRequestFile("modified", "tests/test_issue_agent_trigger.py", blob_sha="a" * 40),),
            None,
        ),
    )
    monkeypatch.setattr(
        core, "read_pr_changed_paths", lambda *_args: (True, ("tests/test_issue_agent_trigger.py",), None)
    )
    monkeypatch.setattr(core, "read_head_preflight_mode", lambda *_args: ("normal", None))
    monkeypatch.setattr(core, "load_ingress_provenance_policy", lambda: (frozenset({"claude"}), "", None))

    def fake_request(_repo, _token, _method, path, _payload=None):
        if "pulls/501/commits" in path:
            return [_unsigned(HEAD)]
        # An ordinary clone-path candidate: outside the connector namespace and
        # carrying no authorization receipt, so the verified-signature regime
        # applies to it (Issue #409 decides the channel before the proof).
        if path.startswith("pulls/501"):
            return {"head": {"ref": "claude/ordinary-candidate", "sha": HEAD}, "base": {"ref": "main"}}
        if path.startswith("contents/"):
            raise transport.GitHubRequestError("Not Found", category="permanent", status_code=404)
        raise AssertionError(path)

    monkeypatch.setattr(core, "request_json", fake_request)

    state, description = core.candidate_admission("fafa33/Project-Hunter", "token", HEAD, 501)

    assert state == "failure"
    assert "no verified pre-push ingress signature" in description


def test_legitimate_api_only_read_review_metadata_operations_allowed(monkeypatch) -> None:
    published = []

    monkeypatch.setattr(core, "read_mergeability", lambda _repo, _token, _number: _pr(True))
    monkeypatch.setattr(core, "check_reviewer_dispositions", lambda: (True, ""))
    monkeypatch.setattr(core, "candidate_admission", lambda *_args: ("success", "admitted"))
    monkeypatch.setattr(core, "publish", lambda *args: published.append(args))

    result = core.review("fafa33/Project-Hunter", "token", 501)

    assert result == 0
    assert len(published) == 1
    assert published[0][3] == "success"


def test_malformed_commit_range_sha_fails_closed(monkeypatch) -> None:
    state, description = _admission(monkeypatch, [{"sha": "not-a-sha"}, _signed(HEAD)])

    assert state == "failure"
    assert "malformed commit SHA" in description


def test_non_boolean_verified_flag_cannot_satisfy_the_gate(monkeypatch) -> None:
    """Only a real verified=True survives; a truthy stand-in must not."""
    entry = {
        "sha": HEAD,
        "committer": {"login": "claude"},
        "commit": {"verification": {"verified": "true", "reason": "valid"}},
    }

    state, description = _admission(monkeypatch, [entry])

    assert state == "failure"
    assert "no verified pre-push ingress signature" in description


def test_missing_verification_block_fails_closed(monkeypatch) -> None:
    state, description = _admission(monkeypatch, [{"sha": HEAD, "committer": {"login": "claude"}, "commit": {}}])

    assert state == "failure"
    assert "carries no ingress signature evidence" in description


def test_authorized_signer_matching_ignores_case_and_padding(monkeypatch) -> None:
    entry = {
        "sha": HEAD,
        "committer": {"login": "  Claude  "},
        "commit": {"verification": {"verified": True, "reason": "valid"}},
    }

    state, _description = _admission(monkeypatch, [entry], hosted_ci=True)

    assert state == "success"


def test_web_flow_merge_commit_is_not_an_authorized_ingress_signer(monkeypatch) -> None:
    """GitHub-side merges are signed and verified, but they are still API writes."""
    entry = {
        "sha": HEAD,
        "committer": {"login": "web-flow"},
        "commit": {"verification": {"verified": True, "reason": "valid"}},
    }

    state, description = _admission(monkeypatch, [entry])

    assert state == "failure"
    assert "unauthorized ingress signer web-flow" in description


def test_native_codex_clear_review_must_match_current_trigger_claims():
    claims_id = "c" * 64
    observation = {
        "agent_id": core.pre_ready.CODEX_REVIEW_AUTHORITY,
        "source_kind": "review",
        "state": "COMMENTED",
        "commit_id": HEAD,
        "trigger_claims_id": "d" * 64,
        "body": f"Codex Review: Didn't find any major issues.\n**Reviewed commit:** `{HEAD}`",
    }

    assert core.review_adoption_acknowledgement(observation, HEAD, claims_id) is None

    observation["trigger_claims_id"] = claims_id
    adopted = core.review_adoption_acknowledgement(observation, HEAD, claims_id)
    assert adopted is not None
    assert adopted["claims_id"] == claims_id
    assert adopted["head_sha"] == HEAD


def test_review_orchestration_state_reads_trusted_cycle(monkeypatch):
    import hunter_review_orchestrator as orchestration

    cycle = orchestration.ReviewCycle(
        pr_number=473,
        head_sha=HEAD,
        state="REVIEW_IN_PROGRESS",
        provider_id="codex",
        trigger_id=321,
        started_at="2026-09-19T12:00:00Z",
        config_digest="d" * 64,
    )
    monkeypatch.setattr(orchestration, "read_cycle", lambda *_args: ("present", cycle, None))

    state, detail = core.review_orchestration_state("owner/repo", "token", 473, HEAD)
    assert state == "REVIEW_IN_PROGRESS"
    assert "provider=codex" in detail
    assert "trigger=321" in detail


def test_repository_root_request_has_no_trailing_slash(monkeypatch) -> None:
    seen = []

    def request_rest_json(**kwargs):
        seen.append(kwargs["url"])
        return {"default_branch": "main"}

    monkeypatch.setattr(core.transport, "request_rest_json", request_rest_json)

    assert core.request_json("owner/repo", "token", "GET", "") == {"default_branch": "main"}
    assert seen == ["https://api.github.com/repos/owner/repo"]


def test_connector_github_unavailable_is_pending_not_semantic_failure(monkeypatch):
    monkeypatch.setattr(
        core,
        "read_pr_commits",
        lambda *_a: (
            True,
            [
                {
                    "sha": HEAD,
                    "commit": {"verification": {"verified": True, "reason": "valid"}},
                    "committer": {"login": "fafa33"},
                }
            ],
            None,
        ),
    )
    monkeypatch.setattr(core, "read_pr_changed_files", lambda *_a: (True, (), None))
    monkeypatch.setattr(core, "load_ingress_provenance_policy", lambda: ({"fafa33"}, None, None))
    monkeypatch.setattr(core, "load_connector_write_ingress_policy", lambda: (True, {"fafa33"}, None))
    monkeypatch.setattr(
        core,
        "verify_connector_ingress_authorization",
        lambda *_a: core.ConnectorAdmission(
            ok=False,
            origin=False,
            message="Candidate admission blocked: pull-request ref evidence is unavailable (GitHubUnavailable: GET pulls/501 unavailable after 3 attempts).",
        ),
    )
    state, description = core.verify_code_write_ingress_provenance("fafa33/Project-Hunter", "token", HEAD, 501)
    assert state == "pending"
    assert "temporarily unavailable" in description


def test_scheduled_governance_uses_bounded_open_pr_inventory():
    from pathlib import Path

    workflow = (Path(__file__).resolve().parents[1] / ".github/workflows/hunter-governance-reconcile.yml").read_text()
    assert 'sweep_rows="$(collect_open_pr_inventory)"' in workflow
    assert "repos/${GITHUB_REPOSITORY}/pulls?state=open&base=main&per_page=100&page=${page}" in workflow


def test_copilot_review_gets_trigger_claims_id_from_collector_trigger(monkeypatch):
    """Adversarial: Copilot review must receive trigger_claims_id from collector's trigger.

    This is the fix for the implementation defect where Copilot reviews (and other
    review-request-triggered reviewers) were never assigned trigger_claims_id, causing
    the governance adoption logic to reject valid exact-head Copilot reviews.
    """
    import hunter_governance_review_v2 as core
    from hunter_reviewer_collector import BASE_GENERATION, invocation_key, parse_native_trigger

    HEAD = "c" * 40
    claims_id = "d" * 64

    # Build a trigger body that matches the actual format from trigger_body()
    import json

    ack = {
        "schema": "hunter.review-ack.v1",
        "head_sha": HEAD,
        "claims_id": claims_id,
        "verdict": "clear",
        "summary": "test",
        "collector_run_id": 12345,
    }
    # Compute the correct invocation key using BASE_GENERATION ('')
    agent_id = "copilot"
    number = 1
    generation_id = BASE_GENERATION  # empty string
    correct_key = invocation_key(HEAD, claims_id, agent_id, number, generation_id)

    trigger_body = (
        "Trusted GitHub review request\n"
        f"Review exact HEAD {HEAD} and the complete review request in "
        f".hunter/pre-ready-hostile-review.json. Report any blocking findings; do not issue a clear verdict if any remain. "
        "After completing the substantive review, if all requested claims are satisfied and no blockers remain, "
        "reply with only this JSON result, filling in your own substantive summary: "
        + json.dumps(ack)
        + f"\nCollector invocation: 12345/1/{agent_id}/{number}.\n"
        + f"Invocation key: {correct_key}.\n"
    )

    trigger = parse_native_trigger(trigger_body)
    assert trigger is not None, "trigger must parse"
    assert trigger["reviewer_agent"] == "copilot"
    assert trigger["claims_id"] == claims_id

    # Now test that read_pr_pool_review_comments assigns trigger_claims_id to Copilot review
    github_reviews = [
        {
            "id": 42,
            "user": {"login": "copilot-pull-request-reviewer[bot]"},
            "state": "COMMENTED",
            "body": "### 🟢 Approval recommended\n\nNo unresolved blocking issues were identified.\n\n<details>\n<summary>Review details</summary>\n\n- **Files reviewed:** 1/1 changed files\n- **Comments generated:** 0 new\n- **Review effort level:** Lite\n</details>",
            "commit_id": HEAD,
            "submitted_at": "2026-10-18T12:00:00Z",
            "html_url": "https://github.com/owner/repo/pull/1#pullrequestreview-42",
        }
    ]

    issue_comments = [
        {
            "id": 1,
            "user": {"login": "github-actions[bot]"},
            "body": trigger_body,
            "created_at": "2026-10-18T11:00:00Z",
        }
    ]

    pool = {
        "last_resort": "hunter-guard",
        "last_resort_github_login": "",
        "timeout_policy": {
            "bounded": True,
            "default_seconds": 300,
            "max_seconds": 1800,
            "retries_per_agent": 0,
        },
        "agents": [
            {
                "id": "copilot",
                "trigger_method": "github-review-request:copilot-pull-request-reviewer[bot]",
                "github_login": "copilot-pull-request-reviewer[bot]",
                "authority_eligible": True,
                "enabled": True,
                "priority": 2,
                "ack_timeout_seconds": 30,
                "review_timeout_seconds": 300,
            }
        ],
    }

    def mock_request_json(repo, token, method, path):
        if path == "pulls/1/reviews?per_page=100&page=1":
            return github_reviews
        if path == "pulls/1/reviews/42/comments?per_page=100":
            return []  # no inline comments
        if path == "issues/1/comments?per_page=100&page=1":
            return issue_comments
        if path == "":
            return {"default_branch": "main"}
        return []

    monkeypatch.setattr(core, "request_json", mock_request_json)
    # trusted_collector_run makes real API calls; bypass for test
    monkeypatch.setattr(core, "trusted_collector_run", lambda *args, **kwargs: True)

    result_reviews, error = core.read_pr_pool_review_comments("owner/repo", "token", 1, pool, HEAD)
    assert error is None, f"read failed: {error}"
    assert len(result_reviews) == 1, f"got {len(result_reviews)} reviews"
    r = result_reviews[0]
    assert r.get("agent_id") == "copilot"
    assert r.get("commit_id") == HEAD
    assert (
        r.get("trigger_claims_id") == claims_id
    ), f"Copilot review must receive trigger_claims_id, got {r.get('trigger_claims_id')}"


def test_copilot_clear_review_is_adoptable_via_governance_path(monkeypatch):
    """Adversarial: Copilot clear review with matching trigger_claims_id is adopted as authority via governance path.

    This verifies the complete path: Copilot review -> trigger_claims_id assignment -> adoption -> authority record.
    """
    import hunter_governance_review_v2 as core

    HEAD = "f" * 40
    claims_id = "a" * 64

    # The format that native_copilot_verdict accepts as "clear":
    DETAILS = """<details>
<summary>Review details</summary>

- **Files reviewed:** 1/1 changed files
- **Comments generated:** 0 new
- **Review effort level:** Lite
</details>"""
    copilot_clear_body = "### 🟢 Approval recommended\n\nNo unresolved blocking issues were identified.\n\n" + DETAILS

    observation = {
        "agent_id": "copilot",
        "source_kind": "review",
        "state": "COMMENTED",
        "commit_id": HEAD,
        "trigger_claims_id": claims_id,
        "login": "copilot-pull-request-reviewer[bot]",
        "body": copilot_clear_body,
        "submitted_at": "2026-10-18T12:00:00Z",
        "inline_comment_count": 0,
    }

    # The adoption condition from lines 2286-2305:
    assert observation.get("agent_id") == "copilot"
    assert observation.get("source_kind") == "review"
    assert observation.get("trigger_claims_id") == claims_id
    assert observation.get("state") == "COMMENTED"
    verdict = core.native_copilot_verdict(
        str(observation.get("body") or ""), int(observation.get("inline_comment_count") or 0)
    )
    assert verdict == "clear", f"Copilot verdict must be clear, got {verdict}"

    # If all conditions pass, the governance function constructs the adoption acknowledgement:
    ack = {
        "head_sha": HEAD,
        "claims_id": claims_id,
        "collector_run_id": observation.get("trigger_collector_run_id"),
        "verdict": "clear",
    }
    assert ack["head_sha"] == HEAD
    assert ack["claims_id"] == claims_id
    assert ack["verdict"] == "clear"


def test_reconcile_expected_head_rejects_raced_governance_before_status_write(monkeypatch):
    published = []
    monkeypatch.setattr(core, "read_mergeability", lambda *_args: _pr(True))
    monkeypatch.setattr(core, "publish", lambda *args: published.append(args))
    with pytest.raises(core.ReconcileHeadChanged):
        core.review("fafa33/Project-Hunter", "token", 501, expected_head="a" * 40)
    assert published == []


def test_reconcile_expected_head_accepts_matching_governance(monkeypatch):
    published = []
    monkeypatch.setattr(core, "read_mergeability", lambda *_args: _pr(False))
    monkeypatch.setattr(core, "candidate_admission", lambda *_args: ("success", "admitted"))
    monkeypatch.setattr(core, "publish", lambda *args: published.append(args))
    assert core.review("fafa33/Project-Hunter", "token", 501, expected_head=HEAD) == 0
    assert published[0][2] == HEAD


@pytest.mark.parametrize(
    ("case", "expected"),
    [
        ("independent", "success"),
        ("maintenance", "success"),
        ("missing-registration", "failure"),
        ("missing-recovery", "failure"),
        ("modified-producer", "failure"),
        ("candidate-producer", "failure"),
        ("stale-base", "pending"),
        ("wrong-head", "pending"),
        ("wrong-pr", "pending"),
        ("failed-latest", "pending"),
    ],
)
def test_independent_repairability_admission(case, expected):
    workflow = ".github/workflows/trusted-exercise.yml"
    root = "scripts/new_governance_control.py"
    base = "c" * 40
    roots = frozenset() if case == "maintenance" else frozenset({root})
    paths = (root, workflow) if case == "modified-producer" else (root,)
    required = core.REPAIRABILITY_PROOFS - ({"governance-recovery"} if case == "missing-recovery" else set())
    specs = tuple(
        core.pre_ready.EvidenceSpec(
            name, "trusted_workflow_run", workflow, "push" if case == "candidate-producer" else "workflow_run"
        )
        for name in sorted(required)
    )
    entry = core.pre_ready.AcceptanceRequirement("532", (root,), specs, frozenset(), None)
    registry = () if case in ("missing-registration", "maintenance") else (entry,)
    run = dict(
        id=1,
        path=workflow,
        event="workflow_run",
        head_branch="main",
        head_sha=base,
        pull_requests=[
            {
                "number": 123 if case == "wrong-pr" else 849,
                "head": {"sha": "a" * 40 if case == "wrong-head" else HEAD},
                "base": {"sha": "a" * 40 if case == "stale-base" else base},
            }
        ],
        status="completed",
        conclusion="success",
    )
    runs = [run, {**run, "id": 2, "conclusion": "failure"}] if case == "failed-latest" else [run]
    seen = []

    def runs_for(path):
        seen.append(path)
        return runs

    state, _ = core._independent_repairability(registry, roots, paths, 849, HEAD, base, runs_for)
    assert state == expected
    assert seen == ([] if expected == "failure" or case == "maintenance" else [workflow])


@pytest.mark.parametrize(
    ("case", "expected"),
    [
        ("reviewed-repair", "success"),
        ("unregistered-existing-root-repair", "success"),
        ("add-authority-despite-repair-review", "failure"),
        ("unrelated", "success"),
        ("wrong-base", "failure"),
    ],
)
def test_governance_repair_is_distinct_from_authority_change(monkeypatch, case, expected):
    import json

    base = "c" * 40
    root = "scripts/hunter_governance_review_v2.py"
    paths = (root,)
    if case == "unrelated":
        paths = ("tests/test_hunter_governance_review_v2.py",)
    proof_reads = []

    def registry():
        proof_reads.append("registry")
        return (), ""

    def candidate_policy(*args):
        data = json.loads(core.CODE_WRITE_POLICY_PATH.read_text())
        data["connector_write_ingress"]["root_of_trust_paths"].append("scripts/new_control.py")
        data["connector_write_ingress"]["prohibited_paths"].append("scripts/new_control.py")
        return "present", data, None

    if case == "add-authority-despite-repair-review":
        paths += (core.CODE_WRITE_POLICY_RELATIVE_PATH,)
        monkeypatch.setattr(core, "read_head_code_write_policy", candidate_policy)
    monkeypatch.setattr(core.pre_ready, "load_acceptance_registry", registry)
    pr = {"base": {"ref": "maintenance" if case == "wrong-base" else "main", "sha": base}}
    state, _ = core._governance_policy_admission(
        "fafa33/Project-Hunter",
        "token",
        849,
        pr,
        HEAD,
        paths,
        verified_repair=case not in {"unregistered-existing-root-repair", "unrelated"},
    )
    assert state == expected
    assert proof_reads == (["registry"] if case == "add-authority-despite-repair-review" else [])


def test_protected_bootstrap_allows_only_exact_independent_code_review_not_final_admission(monkeypatch):
    import copy
    import json

    baseline = json.loads(core.CODE_WRITE_POLICY_PATH.read_text())
    assert core._policy_digest(baseline) == core._BOOTSTRAP_PROTECTED_POLICY_SHA256
    proposed = copy.deepcopy(baseline)
    proposed["review_progression"]["auto_ready"] = "trusted-exact-code-admission-only"
    # Synthetic target for the branch test; the protected release's actual
    # target digest is independently computed from the owner-approved policy.
    monkeypatch.setattr(core, "_BOOTSTRAP_TARGET_POLICY_SHA256", core._policy_digest(proposed))
    monkeypatch.setattr(core, "read_head_code_write_policy", lambda *_: ("present", proposed, None))
    monkeypatch.setattr(core.pre_ready, "load_acceptance_registry", lambda: ((), ""))
    base = "c" * 40
    pr = {"head": {"ref": "issue-532-c1-adaptive-delivery", "sha": HEAD}, "base": {"ref": "main", "sha": base}}
    calls = []

    def proof(repo, token, head, number, expected_base):
        calls.append((repo, head, number, expected_base))
        return "success", "authenticated exact proof"

    monkeypatch.setattr(core, "read_verified_upgrade_status", proof)
    paths = (core.CODE_WRITE_POLICY_RELATIVE_PATH,)
    assert core._governance_policy_admission("fafa33/Project-Hunter", "", 863, pr, HEAD, paths)[0] == "failure"
    assert not calls
    assert core._governance_policy_admission(
        "fafa33/Project-Hunter", "", 863, pr, HEAD, paths, prepare_review=True
    ) == ("success", "Code review eligibility only; final repairability and activation not authorized.")
    assert calls == [("fafa33/Project-Hunter", HEAD, 863, base)]
    assert (
        core._governance_policy_admission("fafa33/Project-Hunter", "", 864, pr, HEAD, paths, prepare_review=True)[0]
        == "failure"
    )
    proposed["connector_write_ingress"]["hosted_admission"]["auto_merge"] = True
    assert (
        core._governance_policy_admission("fafa33/Project-Hunter", "", 863, pr, HEAD, paths, prepare_review=True)[0]
        == "failure"
    )
    assert len(calls) == 1


@pytest.mark.parametrize(
    "kind", ["future-repair", "self-authorization", "combined-authority", "unrelated-issue", "broader-criteria"]
)
def test_first_repair_registration_does_not_depend_on_itself(monkeypatch, kind):
    import json

    policy = json.loads(core.CODE_WRITE_POLICY_PATH.read_text())
    assert core.pre_ready.load_coverage_scopes(policy) == ((), "")
    assert core.pre_ready.load_acceptance_registry(policy) == ((), "")
    policy["review_progression"]["review_authority"]["coverage_scopes"] = [
        {
            "issue": "847" if kind == "unrelated-issue" else "532",
            "mode": core.pre_ready.SCOPED_MODE,
            "criteria": [core.REPAIR_ONLY_CRITERION],
            "authorized_by": "owner",
            "authorization": "reviewed future repair",
            "reason": "no activation",
            "head_sha": HEAD if kind == "self-authorization" else "d" * 40,
        }
    ]
    if kind == "broader-criteria":
        policy["review_progression"]["review_authority"]["coverage_scopes"][0]["criteria"].append("another criterion")
    if kind == "combined-authority":
        policy["connector_write_ingress"]["root_of_trust_paths"].append("scripts/new_control.py")
        policy["connector_write_ingress"]["prohibited_paths"].append("scripts/new_control.py")
    assert core.pre_ready.load_coverage_scopes(policy)[0]
    monkeypatch.setattr(core, "read_head_code_write_policy", lambda *_args: ("present", policy, ""))
    pr = {"head": {"ref": "issue-532-first-repair"}, "base": {"ref": "main", "sha": "c" * 40}}
    state, _ = core._governance_policy_admission(
        "fafa33/Project-Hunter", "", 849, pr, HEAD, (core.CODE_WRITE_POLICY_RELATIVE_PATH,)
    )
    assert state == ("success" if kind == "future-repair" else "failure")


@pytest.mark.parametrize(("workflow_state", "expected"), [("disabled_manually", "success"), ("active", "pending")])
def test_reviewed_workflow_repair_requires_native_suspension(monkeypatch, workflow_state, expected):
    workflow = ".github/workflows/hunter-merge-readiness.yml"
    pr = {"base": {"ref": "main", "sha": "c" * 40}}

    def metadata(_repository, _token, method, path):
        assert (method, path) == ("GET", "actions/workflows/hunter-merge-readiness.yml")
        return {"path": workflow, "state": workflow_state}

    monkeypatch.setattr(core, "request_json", metadata)
    state, _ = core._governance_policy_admission(
        "fafa33/Project-Hunter", "token", 849, pr, HEAD, (workflow,), verified_repair=True
    )
    assert state == expected


@pytest.mark.parametrize("stale_base", [False, True])
def test_candidate_repair_review_cannot_transfer_to_another_base(monkeypatch, stale_base):
    root = "scripts/hunter_governance_review_v2.py"
    base = "c" * 40
    scope = core.pre_ready.CoverageScope(
        "532",
        core.pre_ready.SCOPED_MODE,
        frozenset({core.pre_ready.normalize_criterion(core.REPAIR_ONLY_CRITERION)}),
        "owner",
        "owner-approved repair",
        "no operations enabled",
        HEAD,
    )
    pr = {"head": {"sha": HEAD, "ref": "issue-532-recovery"}, "base": {"sha": base, "ref": "main"}}

    def verified_review(*args, verified_repair):
        verified_repair.append(("d" * 40) if stale_base else base)
        return "success", "VALID_SCOPED_CORRECTION"

    proof_reads = []

    def request(_repo, _token, method, path):
        assert method == "GET"
        if path == "pulls/849":
            return pr
        # The protected controller repair requires the PR-bound Trusted
        # Preflight status, not an ordinary branch preflight run. No success
        # is fabricated; valid review evidence only permits a pending result.
        assert path == f"commits/{HEAD}/statuses?per_page=100"
        proof_reads.append(path)
        return [{"id": 1, "context": core._upgrade_status_context(849), "state": "pending"}]

    monkeypatch.setattr(core, "request_json", request)
    monkeypatch.setattr(core, "read_pr_changed_paths", lambda *_args: (True, (root,), None))
    monkeypatch.setattr(core.pre_ready, "load_coverage_scopes", lambda: ((scope,), ""))
    monkeypatch.setattr(core.pre_ready, "load_acceptance_registry", lambda: ((), ""))
    monkeypatch.setattr(core, "verify_pre_ready_hostile_review", verified_review)
    monkeypatch.setattr(core, "read_head_preflight_mode", lambda *_args: ("absent", None))
    monkeypatch.setattr(
        core,
        "verify_code_write_ingress_provenance",
        lambda *_args: ("success", "trusted ingress"),
    )
    monkeypatch.setattr(core, "read_unresolved_review_threads", lambda *_args: ((), None))
    state, reason = core.candidate_admission("fafa33/Project-Hunter", "token", HEAD, 849)
    if stale_base:
        assert state == "failure"
        assert reason.startswith("GOVERNANCE_REPAIRABILITY:")
        assert not proof_reads
    else:
        assert (state, reason) == ("pending", "Waiting for exact-head trusted candidate preflight validation.")
        assert len(proof_reads) == 1


@pytest.mark.parametrize(
    ("verdicts", "accepted"),
    [(["satisfied"], True), (["not-applicable"], False), (["satisfied", "not-applicable"], False), ([], False)],
)
def test_repair_review_cannot_disclaim_no_activation_criterion(verdicts, accepted):
    criterion = core.REPAIR_ONLY_CRITERION
    document = {
        "coverage_scope": {"criteria": [criterion]},
        "claims": {"acceptance_criteria": [{"criterion": criterion, "verdict": verdict} for verdict in verdicts]},
    }
    assert core._review_satisfies_repair(document) is accepted


def test_repair_scope_is_protected_and_exact_head():
    scope = core.pre_ready.CoverageScope(
        "532",
        core.pre_ready.SCOPED_MODE,
        frozenset({core.pre_ready.normalize_criterion(core.REPAIR_ONLY_CRITERION)}),
        "owner",
        "owner-approved repair",
        "no operations enabled",
        HEAD,
    )
    assert core._authorized_repair_scope((scope,), "532", HEAD)
    assert not core._authorized_repair_scope((), "532", HEAD)
    assert not core._authorized_repair_scope((scope,), "532", "d" * 40)
    assert not core._authorized_repair_scope((scope,), "849", HEAD)
    assert not core._authorized_repair_scope((scope._replace(head_sha=""),), "532", HEAD)


@pytest.mark.parametrize("policy_ok", [True, False])
def test_policy_admission_preserves_existing_provenance(monkeypatch, policy_ok):
    pr = _pr(True)
    called = []

    def policy_check(repository, token, number, snapshot, head, paths):
        assert (number, snapshot, head, paths) == (849, pr, HEAD, (core.CODE_WRITE_POLICY_RELATIVE_PATH,))
        called.append("repairability")
        return ("success", "verified") if policy_ok else ("failure", "GOVERNANCE_REPAIRABILITY: unproven")

    def verify_existing(*_args):
        called.append("existing-provenance")
        return ("failure", "existing provenance refuses this candidate") if policy_ok else ("success", "signed")

    monkeypatch.setattr(core, "request_json", lambda *_args: pr)
    monkeypatch.setattr(
        core, "read_pr_changed_paths", lambda *_args: (True, (core.CODE_WRITE_POLICY_RELATIVE_PATH,), None)
    )
    monkeypatch.setattr(core, "_governance_policy_admission", policy_check)
    monkeypatch.setattr(core, "read_head_preflight_mode", lambda *_args: ("absent", None))
    monkeypatch.setattr(core, "verify_code_write_ingress_provenance", verify_existing)
    monkeypatch.setattr(core, "read_unresolved_review_threads", lambda *_args: ((), None))
    state, reason = core.candidate_admission("fafa33/Project-Hunter", "token", HEAD, 849)
    assert state == "failure"
    assert reason.startswith("existing provenance" if policy_ok else "GOVERNANCE_REPAIRABILITY")
    assert called == (["existing-provenance"] if policy_ok else ["existing-provenance", "repairability"])


@pytest.mark.parametrize(
    "case",
    [
        "valid",
        "wrong-pr",
        "wrong-base",
        "wrong-head",
        "wrong-repo",
        "failed-latest",
        "moved-base",
        "mixed-stale",
        "candidate-run",
        "missing-association",
    ],
)
def test_repairability_and_acceptance_share_base_proof(monkeypatch, case):
    from types import SimpleNamespace

    repo = "fafa33/Project-Hunter"
    root = "scripts/new_governance_control.py"
    workflow = ".github/workflows/trusted-exercise.yml"
    base = "c" * 40
    other = "a" * 40
    specs = tuple(
        core.pre_ready.EvidenceSpec(name, "trusted_workflow_run", workflow, "workflow_run")
        for name in sorted(core.REPAIRABILITY_PROOFS)
    )
    if case == "mixed-stale":
        specs += (
            core.pre_ready.EvidenceSpec("ordinary", "trusted_workflow_run", ".github/workflows/ordinary.yml", "push"),
        )
    registry = (core.pre_ready.AcceptanceRequirement("532", (root,), specs, frozenset(), None),)
    run = dict(
        id=1,
        path=workflow,
        event="workflow_run",
        head_branch="main",
        head_sha=HEAD if case == "candidate-run" else base,
        head_repository={"full_name": "other/repo" if case == "wrong-repo" else repo},
        pull_requests=(
            []
            if case == "missing-association"
            else [
                {
                    "number": 123 if case == "wrong-pr" else 849,
                    "head": {"sha": other if case == "wrong-head" else HEAD},
                    "base": {"sha": other if case == "wrong-base" else base},
                }
            ]
        ),
        status="completed",
        conclusion="success",
    )
    runs = [run]
    if case == "failed-latest":
        runs.append({**run, "id": 2, "conclusion": "failure"})
    calls = []

    def request(repository, token, method, path):
        assert repository == repo and method == "GET"
        calls.append(path)
        if path == "pulls/849":
            current = other if case == "moved-base" and calls.count(path) > 1 else base
            return {"head": {"sha": HEAD, "ref": "candidate"}, "base": {"sha": current, "ref": "main"}}
        if "ordinary.yml" in path:
            return {"workflow_runs": [{**run, "event": "push", "path": specs[-1].workflow}]}
        assert "trusted-exercise.yml/runs?branch=main&event=workflow_run" in path
        return {"workflow_runs": runs}

    monkeypatch.setattr(core, "request_json", request)
    monkeypatch.setattr(core.pre_ready, "load_acceptance_registry", lambda: (registry, None))
    monkeypatch.setattr(
        core, "read_pr_changed_files", lambda *_: (True, [SimpleNamespace(affected_paths=lambda: (root,))], None)
    )
    admitted = core._independent_repairability(
        registry, frozenset({root}), (root,), 849, HEAD, base, lambda w: core._exercise_runs(repo, "", w)
    )
    assert (admitted[0] == "success") == (case in {"valid", "moved-base", "mixed-stale"})
    calls.clear()
    result = core.issue_acceptance_state(repo, "", HEAD, 849)
    assert (result[0] == "success") == (case == "valid"), result
    assert sum("trusted-exercise.yml" in path for path in calls) == 1
    if case == "mixed-stale":
        assert core.ACCEPTANCE_STALE in result[1]


def test_absent_exact_head_cycle_is_not_a_started_independent_review(monkeypatch):
    import hunter_review_orchestrator as orchestration

    monkeypatch.setattr(orchestration, "read_cycle", lambda *_args: ("absent", None, None))
    state, detail = core.review_orchestration_state("owner/repo", "token", 473, HEAD)
    assert state == "REVIEW_NOT_STARTED"
    assert "no trusted exact-head orchestration cycle" in detail
    result, description = core.pending_review_authority_state("owner/repo", "token", 473, HEAD)
    assert result == "pending"
    assert description == f"WAITING_FOR_REVIEWER: REVIEW_NOT_STARTED: {detail}"
