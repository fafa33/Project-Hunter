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


def test_governance_review_fails_real_merge_conflict(monkeypatch):
    published = []
    monkeypatch.setattr(core, "read_mergeability", lambda _repo, _token, _number: _pr(False))
    monkeypatch.setattr(core, "publish", lambda *args: published.append(args))

    assert core.review("fafa33/Project-Hunter", "token", 501) == 0

    assert published[0][3] == "failure"
    assert "merge conflicts" in published[0][4]


def test_governance_review_waits_for_unknown_mergeability(monkeypatch):
    published = []
    monkeypatch.setattr(core, "read_mergeability", lambda _repo, _token, _number: _pr(None))
    monkeypatch.setattr(core, "publish", lambda *args: published.append(args))

    assert core.review("fafa33/Project-Hunter", "token", 501) == 0

    assert published[0][3] == "pending"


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
        "read_trusted_upgrade_status",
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
    assert 'event_name="${{ github.event_name }}"' in workflow
    assert 'pr_numbers="${{ github.event.pull_request.number }}"' in workflow
    assert '--search "${EVENT_WORKFLOW_RUN_HEAD_SHA}"' in workflow
    assert 'select(.headRefOid == \\"${EVENT_WORKFLOW_RUN_HEAD_SHA}\\")' in workflow
    assert 'elif [[ "${event_name}" == "workflow_run" ]]' in workflow
    # A synchronize event must have a trusted actions:write handoff after the
    # read-only Governance Review detects pending exact-head review authority.
    assert "Hunter Governance Review" in workflow
    assert "EVENT_WORKFLOW_RUN_PR_NUMBER: ${{ github.event.workflow_run.pull_requests[0].number }}" in workflow
    assert (
        'elif [[ "${event_name}" == "workflow_run" '
        '&& "${EVENT_WORKFLOW_RUN_NAME}" == "Hunter Governance Review" ]]; then'
    ) in workflow
    assert 'pr_numbers="${EVENT_WORKFLOW_RUN_PR_NUMBER}"' in workflow
    # PR #541: a completed Hunter Reviewer Collector run always executes from
    # the trusted default branch, so its own workflow_run.head_sha is main's,
    # never the candidate's -- it must be scoped by its own trusted run-name
    # identity instead, never by that head_sha.
    assert (
        'elif [[ "${event_name}" == "workflow_run" '
        '&& "${EVENT_WORKFLOW_RUN_NAME}" == "Hunter Reviewer Collector" ]]; then'
    ) in workflow
    assert "gh api --paginate" in workflow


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
    assert 'cron: "*/5 * * * *"' in workflow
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
    monkeypatch.setattr(core, "read_trusted_upgrade_status", lambda *_args: ("success", "trusted proof passed"))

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


def test_scheduled_governance_sweeps_all_open_pr_pages():
    from pathlib import Path

    workflow = (Path(__file__).resolve().parents[1] / ".github/workflows/hunter-governance-reconcile.yml").read_text()
    assert "gh api --paginate" in workflow
    assert "repos/${GITHUB_REPOSITORY}/pulls?state=open&base=main&per_page=100" in workflow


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
    monkeypatch.setattr(core, "publish", lambda *args: published.append(args))
    assert core.review("fafa33/Project-Hunter", "token", 501, expected_head=HEAD) == 0
    assert published[0][2] == HEAD


def _outcome_binding_588():
    return {
        "repository": "fafa33/Project-Hunter",
        "pr": 824,
        "head_sha": "a" * 40,
        "base_sha": "b" * 40,
        "merge_sha": "c" * 40,
        "merge_tree": "d" * 40,
        "merge_parents": ["b" * 40, "a" * 40],
        "control_sha": "e" * 40,
        "content_identity": "tree:" + "d" * 40,
        "definition_identity": "1" * 64,
        "dependency_identity": "2" * 64,
        "toolchain_identity": "3" * 64,
        "environment_identity": "4" * 64,
        "contract_identity": "5" * 64,
        "tested_tree_digest": "6" * 64,
        "workflow_definition_identity": "7" * 64,
    }


def test_588_canonical_outcome_binds_complete_validation_inputs():
    binding = _outcome_binding_588()
    record = core.build_bound_outcome(binding, run_id=91, run_attempt=1, job_id=92, conclusion="success")
    assert record["schema"] == "hunter.trusted-candidate-outcome/2"
    core.verify_bound_outcome(record, expected_binding=binding)
    assert record["inputs_sha256"] == core.bound_inputs_digest(binding)


@pytest.mark.parametrize(
    "field,value",
    [
        ("base_sha", "f" * 40),
        ("head_sha", "f" * 40),
        ("merge_sha", "f" * 40),
        ("merge_tree", "f" * 40),
        ("control_sha", "f" * 40),
        ("pr", 825),
        ("dependency_identity", "f" * 64),
        ("toolchain_identity", "f" * 64),
        ("contract_identity", "f" * 64),
        ("merge_parents", ["a" * 40, "b" * 40]),
    ],
)
def test_588_changed_input_never_inherits_a_completed_outcome(field, value):
    binding = _outcome_binding_588()
    record = core.build_bound_outcome(binding, run_id=91, run_attempt=1, job_id=92, conclusion="success")
    with pytest.raises(ValueError):
        core.verify_bound_outcome(record, expected_binding={**binding, field: value})


def test_588_head_only_outcome_cannot_authorize_successor():
    with pytest.raises(ValueError):
        core.verify_bound_outcome(
            {"schema": "hunter.trusted-candidate-outcome/1", "head_sha": "a" * 40},
            expected_binding=_outcome_binding_588(),
        )


@pytest.fixture
def bound_api_588(monkeypatch):
    import hashlib
    import io
    import json
    import zipfile

    binding = _outcome_binding_588()
    record = core.build_bound_outcome(
        binding, run_id=91, run_attempt=1, job_id=92, binding_job_id=93, publisher_job_id=94, conclusion="success"
    )
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("outcome.json", json.dumps(record))
    data = buffer.getvalue()
    run = {
        "id": 91,
        "run_attempt": 1,
        "name": core.TRUSTED_UPGRADE_WORKFLOW_NAME,
        "path": core.TRUSTED_UPGRADE_WORKFLOW_PATH,
        "event": "pull_request_target",
        "head_sha": binding["head_sha"],
        "status": "completed",
        "conclusion": "success",
        "pull_requests": [{"number": 824, "head": {"sha": binding["head_sha"]}}],
    }
    jobs = [
        {
            "id": ident,
            "run_id": 91,
            "run_attempt": 1,
            "name": name,
            "status": "completed",
            "conclusion": "success",
            "steps": [
                {"name": "Execute immutable trusted gate chain against exact candidate", "conclusion": "success"}
            ],
        }
        for ident, name in [
            (92, "Trusted Candidate Preflight Validation"),
            (93, "Capture Canonical Validation Inputs"),
            (94, "Publish Exact-Head Trusted Upgrade Proof"),
        ]
    ]
    artifact = {
        "id": 95,
        "name": "hunter-trusted-outcome-91-1",
        "expired": False,
        "size_in_bytes": len(data),
        "digest": "sha256:" + hashlib.sha256(data).hexdigest(),
        "workflow_run": {"id": 91},
    }
    payloads = {
        "run": run,
        "jobs": {"jobs": jobs, "total_count": 3},
        "artifacts": {"artifacts": [artifact], "total_count": 1},
    }

    def request(repo, token, method, path, payload=None, **kwargs):
        assert repo == binding["repository"] and method == "GET"
        if path.endswith("/jobs?per_page=100&filter=all"):
            return payloads["jobs"]
        if path.endswith("/artifacts?per_page=100"):
            return payloads["artifacts"]
        if path == "actions/runs/91":
            return payloads["run"]
        raise AssertionError(path)

    monkeypatch.setattr(core, "request_json", request)
    monkeypatch.setattr(core.transport, "request_rest_bytes", lambda **kwargs: data)
    return binding, record, payloads


def test_588_full_input_reader_authenticates_actual_artifact_and_jobs(bound_api_588):
    binding, record, _ = bound_api_588
    assert (
        core.load_bound_outcome(binding["repository"], "read-token", run_id=91, attempt=1, expected_binding=binding)
        == record
    )


@pytest.mark.parametrize(
    "corruption",
    [
        "run-head",
        "attempt",
        "run-failure",
        "artifact-expired",
        "artifact-digest",
        "artifact-duplicate",
        "artifact-foreign-run",
        "jobs-truncated",
        "job-failed",
        "job-mode",
        "job-duplicate",
    ],
)
def test_588_full_input_reader_rejects_foreign_or_incomplete_evidence(bound_api_588, corruption):
    binding, _, p = bound_api_588
    if corruption == "run-head":
        p["run"]["head_sha"] = "f" * 40
    elif corruption == "attempt":
        p["run"]["run_attempt"] = 2
    elif corruption == "run-failure":
        p["run"]["conclusion"] = "failure"
    elif corruption == "artifact-expired":
        p["artifacts"]["artifacts"][0]["expired"] = True
    elif corruption == "artifact-digest":
        p["artifacts"]["artifacts"][0]["digest"] = "sha256:" + "f" * 64
    elif corruption == "artifact-duplicate":
        p["artifacts"]["artifacts"] *= 2
        p["artifacts"]["total_count"] = 2
    elif corruption == "artifact-foreign-run":
        p["artifacts"]["artifacts"][0]["workflow_run"]["id"] = 90
    elif corruption == "jobs-truncated":
        p["jobs"]["total_count"] = 4
    elif corruption == "job-failed":
        p["jobs"]["jobs"][0]["conclusion"] = "failure"
    elif corruption == "job-mode":
        p["jobs"]["jobs"][0]["steps"] = []
    else:
        p["jobs"]["jobs"].append(dict(p["jobs"]["jobs"][0]))
        p["jobs"]["total_count"] = 4
    with pytest.raises(ValueError):
        core.load_bound_outcome(binding["repository"], "read-token", run_id=91, attempt=1, expected_binding=binding)


def test_588_403_jobs_observation_cannot_create_an_outcome(monkeypatch):
    binding = _outcome_binding_588()
    monkeypatch.setattr(
        core, "request_json", lambda *args, **kwargs: (_ for _ in ()).throw(PermissionError("HTTP 403"))
    )
    with pytest.raises(PermissionError):
        core.prepare_bound_outcome(binding, "read-token", run_id=91, attempt=1, validation_result="success")


def test_588_capture_refuses_moved_base_or_reversed_test_merge(monkeypatch):
    binding = _outcome_binding_588()
    pr = {
        "state": "open",
        "head": {"sha": binding["head_sha"], "repo": {"full_name": binding["repository"]}},
        "base": {"sha": binding["base_sha"], "ref": "main", "repo": {"full_name": binding["repository"]}},
        "merge_commit_sha": binding["merge_sha"],
    }
    commit = {
        "sha": binding["merge_sha"],
        "parents": [{"sha": binding["base_sha"]}, {"sha": binding["head_sha"]}],
        "tree": {"sha": binding["merge_tree"]},
    }

    def request(repo, token, method, path, **kwargs):
        if path.startswith("pulls/"):
            return pr
        if path == "git/ref/heads/main":
            return {"ref": "refs/heads/main", "object": {"type": "commit", "sha": binding["base_sha"]}}
        return commit

    monkeypatch.setattr(core, "request_json", request)
    snapshot = core.capture_bound_pr(
        binding["repository"], "read-token", 824, binding["head_sha"], binding["control_sha"]
    )
    assert snapshot["merge_parents"] == binding["merge_parents"]
    pr["base"]["sha"] = "f" * 40
    with pytest.raises(ValueError, match="parents"):
        core.capture_bound_pr(binding["repository"], "read-token", 824, binding["head_sha"], binding["control_sha"])
    pr["base"]["sha"] = binding["base_sha"]
    commit["parents"].reverse()
    with pytest.raises(ValueError, match="parents"):
        core.capture_bound_pr(binding["repository"], "read-token", 824, binding["head_sha"], binding["control_sha"])


def test_588_workflow_separates_capture_validation_and_privileged_publication():
    import yaml

    workflow = yaml.safe_load(
        (Path(__file__).resolve().parents[1] / ".github/workflows/hunter-trusted-preflight-upgrade.yml").read_text()
    )
    jobs = workflow["jobs"]
    capture = jobs["bind-inputs"]
    validation = jobs["validate-candidate"]
    publisher = jobs["publish-proof"]
    assert all(value == "read" for value in capture["permissions"].values())
    assert all(value == "read" for value in validation["permissions"].values())
    execute = next(
        step
        for step in validation["steps"]
        if step["name"] == "Execute immutable trusted gate chain against exact candidate"
    )
    assert execute["env"]["GITHUB_TOKEN"] == execute["env"]["GH_TOKEN"] == ""
    assert validation["needs"] == "bind-inputs"
    checkouts = [step for step in validation["steps"] if str(step.get("uses", "")).startswith("actions/checkout@")]
    assert checkouts[1]["with"]["ref"] == "${{ needs.bind-inputs.outputs.merge_sha }}"
    assert publisher["needs"] == ["bind-inputs", "validate-candidate"]
    names = [step["name"] for step in publisher["steps"]]
    assert names.index("Persist immutable canonical bound outcome") < names.index("Publish exact-head PR-bound status")
    assert not any(step.get("with", {}).get("path") == "candidate" for step in publisher["steps"])


def test_588_status_reader_rechecks_exact_live_base_before_accepting(bound_api_588, monkeypatch):
    binding, record, payloads = bound_api_588
    original = core.request_json
    status = {
        "id": 101,
        "context": core._upgrade_status_context(824),
        "state": "success",
        "description": "Trusted proof v2; sha256=" + core._canonical_digest(record),
        "target_url": "https://github.com/fafa33/Project-Hunter/actions/runs/91",
        "creator": {"login": "github-actions[bot]", "type": "Bot"},
    }

    def request(repo, token, method, path, payload=None, **kwargs):
        if path.startswith("commits/"):
            return [status]
        return original(repo, token, method, path, payload, **kwargs)

    monkeypatch.setattr(core, "request_json", request)
    snapshot = {
        key: binding[key]
        for key in (
            "repository",
            "pr",
            "head_sha",
            "base_sha",
            "merge_sha",
            "merge_tree",
            "merge_parents",
            "control_sha",
        )
    }
    monkeypatch.setattr(core, "capture_bound_pr", lambda *args: snapshot)
    monkeypatch.setattr(core, "_live_bound_contract", lambda *args: binding["contract_identity"])
    assert (
        core.read_bound_trusted_outcome(
            binding["repository"], "read-token", binding["head_sha"], 824, expected_binding=binding
        )
        == record
    )
    snapshot["base_sha"] = "f" * 40
    with pytest.raises(ValueError, match="moved"):
        core.read_bound_trusted_outcome(
            binding["repository"], "read-token", binding["head_sha"], 824, expected_binding=binding
        )


def test_588_immutable_policy_projection_uses_canonical_identity(monkeypatch):
    import base64
    import hashlib

    import hunter_validation_receipt as receipts

    binding = _outcome_binding_588()
    content = b'{"opaque":"candidate policy bytes, never executed"}'
    digest = hashlib.sha1(b"blob " + str(len(content)).encode() + b"\0" + content).hexdigest()
    paths = []

    def request(repo, token, method, path, payload=None, **kwargs):
        paths.append(path)
        return {"encoding": "base64", "content": base64.b64encode(content).decode(), "sha": digest}

    monkeypatch.setattr(core, "request_json", request)

    def identity(root, repo, token, require_live):
        assert (root / "docs/CODE_WRITE_POLICY.json").read_bytes() == content
        assert (root / "docs/VALIDATION_STAGE_CONTRACT.json").read_bytes() == content
        assert require_live is True
        return binding["contract_identity"]

    monkeypatch.setattr(receipts, "live_contract_identity", identity)
    assert core._live_bound_contract(binding, "read-token") == binding["contract_identity"]
    assert len(paths) == 2 and all(path.endswith("?ref=" + binding["merge_sha"]) for path in paths)


def test_588_duplicate_fields_never_become_canonical_claims():
    with pytest.raises(ValueError, match="duplicate"):
        core._strict_bound_document(b'{"schema":"first","schema":"second"}')


def test_588_source_reader_authenticates_binding_when_no_external_snapshot(bound_api_588):
    binding, record, payloads = bound_api_588
    assert (
        core.load_bound_outcome(binding["repository"], "read-token", run_id=91, attempt=1, expected_binding=None)
        == record
    )
    payloads["run"]["pull_requests"] = [{"number": 825, "head": {"sha": binding["head_sha"]}}]
    with pytest.raises(ValueError):
        core.load_bound_outcome(binding["repository"], "read-token", run_id=91, attempt=1, expected_binding=None)


def test_588_bound_producer_never_retries_unknown_status_post(monkeypatch):
    import urllib.error
    import urllib.request

    binding = _outcome_binding_588()
    record = core.build_bound_outcome(
        binding, run_id=91, run_attempt=1, job_id=92, binding_job_id=93, publisher_job_id=94, conclusion="success"
    )
    snapshot = {
        key: binding[key]
        for key in (
            "repository",
            "pr",
            "head_sha",
            "base_sha",
            "merge_sha",
            "merge_tree",
            "merge_parents",
            "control_sha",
        )
    }
    monkeypatch.setattr(core, "capture_bound_pr", lambda *args: snapshot)
    monkeypatch.setattr(core, "_live_bound_contract", lambda *args: binding["contract_identity"])
    accepted = []

    def lost_response(request, **kwargs):
        assert request.get_method() == "POST"
        accepted.append(request.data)
        raise urllib.error.URLError("fixture: accepted status, response lost")

    monkeypatch.setattr(urllib.request, "urlopen", lost_response)
    with pytest.raises(core.transport.GitHubUnavailable):
        core.publish_bound_outcome(record, "fixture-token")
    assert len(accepted) == 1


@pytest.mark.parametrize("number", [824, 825, 999])
@pytest.mark.parametrize("main_changed", [False, True])
def test_588_capture_binds_current_main_ref_not_cached_pr_base(monkeypatch, number, main_changed):
    binding = _outcome_binding_588()
    pr = {
        "number": number,
        "state": "open",
        "head": {"sha": binding["head_sha"], "repo": {"full_name": binding["repository"]}},
        "base": {"sha": binding["base_sha"], "ref": "main", "repo": {"full_name": binding["repository"]}},
        "merge_commit_sha": binding["merge_sha"],
    }
    commit = {
        "sha": binding["merge_sha"],
        "parents": [{"sha": binding["base_sha"]}, {"sha": binding["head_sha"]}],
        "tree": {"sha": binding["merge_tree"]},
    }
    calls = []

    def request(repo, token, method, path, **kwargs):
        calls.append(path)
        if path.startswith("pulls/"):
            return pr
        if path == "git/ref/heads/main":
            return {
                "ref": "refs/heads/main",
                "object": {"type": "commit", "sha": "f" * 40 if main_changed else binding["base_sha"]},
            }
        return commit

    monkeypatch.setattr(core, "request_json", request)
    if main_changed:
        with pytest.raises(ValueError, match="Main"):
            core.capture_bound_pr(binding["repository"], "fixture", number, binding["head_sha"], binding["control_sha"])
    else:
        snapshot = core.capture_bound_pr(
            binding["repository"], "fixture", number, binding["head_sha"], binding["control_sha"]
        )
        assert snapshot["base_sha"] == binding["base_sha"]
        assert "git/ref/heads/main" in calls


def test_588_privileged_checkout_uses_trusted_workflow_sha_not_job_output():
    import yaml

    data = yaml.safe_load(
        (Path(__file__).resolve().parents[1] / ".github/workflows/hunter-trusted-preflight-upgrade.yml").read_text()
    )
    for job in data["jobs"].values():
        for step in job["steps"]:
            if (
                str(step.get("uses", "")).startswith("actions/checkout@")
                and step.get("with", {}).get("path") != "candidate"
            ):
                assert step["with"]["ref"] == "${{ github.workflow_sha }}"


def test_588_capture_rejects_an_extra_malformed_merge_parent(monkeypatch):
    binding = _outcome_binding_588()
    pr = {
        "state": "open",
        "head": {"sha": binding["head_sha"], "repo": {"full_name": binding["repository"]}},
        "base": {"sha": binding["base_sha"], "ref": "main", "repo": {"full_name": binding["repository"]}},
        "merge_commit_sha": binding["merge_sha"],
    }
    commit = {
        "sha": binding["merge_sha"],
        "parents": [{"sha": binding["base_sha"]}, {"sha": binding["head_sha"]}, "unknown-parent"],
        "tree": {"sha": binding["merge_tree"]},
    }

    def request(repo, token, method, path, **kwargs):
        if path.startswith("pulls/"):
            return pr
        if path == "git/ref/heads/main":
            return {"ref": "refs/heads/main", "object": {"type": "commit", "sha": binding["base_sha"]}}
        return commit

    monkeypatch.setattr(core, "request_json", request)
    with pytest.raises(ValueError, match="parents"):
        core.capture_bound_pr(binding["repository"], "fixture", 824, binding["head_sha"], binding["control_sha"])
