from __future__ import annotations

import hashlib
import json
from typing import Any

import hunter_connector_write_ingress as ingress
import hunter_defect_prevention_preflight as prevention
import hunter_governance_review_v2 as core
import hunter_merge_readiness_v2 as readiness
import hunter_pre_ready_review as review
import pytest

_REAL_READ_REVIEWS = core.read_pr_pool_review_comments

HEAD = "a" * 40
BASE = "0" * 40
PR_NUMBER = 469
COPILOT = "chatgpt-codex-connector[bot]"


def _change(path: str, blob: str = "1" * 40, status: str = "modified") -> ingress.ConnectorFileChange:
    return ingress.ConnectorFileChange(status, path, "", blob)


CANDIDATE_CHANGES = (
    _change("scripts/hunter_writer_provenance.py", "1" * 40, "added"),
    _change("docs/DEFECT_REGISTRY.json", "2" * 40),
)


def _attempt(
    agent_id: str = "codex",
    *,
    status: str = "exhausted",
    reason: str = "rate-limited at the configured timeout",
    ack_timeout_seconds: int = 30,
    review_timeout_seconds: int = 300,
    failure_class: str = "transient",
    attempt_count: int = 1,
    invocation_reference: str = "actions/runs/6372342596",
) -> dict[str, Any]:
    return {
        "agent_id": agent_id,
        "status": status,
        "reason": reason,
        "ack_timeout_seconds": ack_timeout_seconds,
        "review_timeout_seconds": review_timeout_seconds,
        "failure_class": failure_class,
        "attempt_count": attempt_count,
        "invocation_reference": invocation_reference,
    }


def _agent(
    agent_id: str = "codex",
    *,
    priority: int = 1,
    enabled: bool = True,
    ack_timeout_seconds: int = 30,
    review_timeout_seconds: int = 300,
) -> dict[str, Any]:
    return {
        "id": agent_id,
        "priority": priority,
        "enabled": enabled,
        "exact_head_support": True,
        "ack_timeout_seconds": ack_timeout_seconds,
        "review_timeout_seconds": review_timeout_seconds,
        "retryable": True,
    }


CODEX_AGENT = _agent()
ALTERNATE = _agent("alternate-agent-1", priority=2)


def _pool(*, agents: tuple = (), last_resort: str = "opencode", retries_per_agent: int = 0) -> dict[str, Any]:
    return {
        "last_resort": last_resort,
        "timeout_policy": {
            "bounded": True,
            "default_seconds": 300,
            "max_seconds": 300,
            "retries_per_agent": retries_per_agent,
        },
        "agents": (CODEX_AGENT,) + tuple(agents),
    }


def _use_pool(monkeypatch, pool: dict[str, Any]) -> None:
    monkeypatch.setattr(review, "load_reviewer_pool", lambda *_args, **_kwargs: (pool, ""))


def _authority(authority_type: str = "codex", head_sha: str = HEAD, attempts=None, **overrides: Any) -> dict[str, Any]:
    authority: dict[str, Any] = {
        "type": authority_type,
        "tool": "codex-cli" if authority_type == "codex" else "opencode-hunter-review",
        "head_sha": head_sha,
        "reviewed_at": "2026-09-13T00:00:00Z",
        "artifact": review.REVIEW_RELATIVE_PATH,
    }
    if authority_type == "opencode":
        authority.update(
            {
                "fallback_reason": "Codex unavailable (rate-limited)",
                "unresolved_thread_count": 0,
                "governance_state": "success",
                "trusted_preflight_state": "success",
                "structured_evidence_status": "complete",
            }
        )
    if authority_type != "codex":
        default_attempts = [dict(_attempt())]
        if authority_type == "opencode":
            default_attempts += [dict(_attempt("copilot")), dict(_attempt("gemini")), dict(_attempt("groq"))]
        authority["reviewer_attempts"] = list(attempts) if attempts is not None else default_attempts
    authority.update(overrides)
    return authority


FAMILIES = (
    {"id": "DFF-010", "applicability": {"changed_paths": ["scripts/"]}},
    {"id": "DFF-013", "applicability": {"changed_paths": ["docs/DEFECT_REGISTRY.json"]}},
)


def _review_document(
    *, changes=CANDIDATE_CHANGES, base=BASE, authority=None, findings=(), families=("DFF-010", "DFF-013")
) -> dict:
    claims = review.build_claims(
        issue="467",
        base_ref="main",
        base_sha=base,
        changes=changes,
        acceptance_criteria=(
            {"id": "AC-1", "criterion": "the gate blocks Ready", "verdict": "satisfied", "evidence": "this suite"},
        ),
        defect_families=tuple({"family": name, "outcome": "clear", "evidence": "swept"} for name in families),
        findings=tuple(findings),
        adversarial_dimensions=tuple(review.REQUIRED_ADVERSARIAL_DIMENSIONS),
    )
    return review.document_for(claims, authority=authority if authority is not None else _authority())


def _verify(
    document: Any,
    *,
    changes=CANDIDATE_CHANGES,
    base=BASE,
    head_sha=HEAD,
    resolution_corrections=None,
) -> review.ReviewVerdict:
    return review.verify_claims(
        document,
        base_sha=base,
        changes=changes,
        families=FAMILIES,
        resolution_corrections=resolution_corrections,
        head_sha=head_sha,
    )


def _install_governance(
    monkeypatch,
    *,
    document: Any,
    state: str = "present",
    comments: tuple[Any, ...] = (),
    artifact_changed: bool = True,
) -> None:
    monkeypatch.setattr(core, "read_pr_refs", lambda *_args: (True, "issue-467-reviewer-pool-failover", "main", None))
    monkeypatch.setattr(core, "read_merge_base", lambda *_args: (True, BASE, None))
    changed_files = [
        core.PullRequestFile("added", "scripts/hunter_writer_provenance.py", "", "1" * 40),
        core.PullRequestFile("modified", "docs/DEFECT_REGISTRY.json", "", "2" * 40),
    ]
    if state == "present" and artifact_changed:
        changed_files.append(core.PullRequestFile("modified", review.REVIEW_RELATIVE_PATH, "", "9" * 40))
    monkeypatch.setattr(
        core,
        "read_pr_changed_files",
        lambda *_args: (True, tuple(changed_files), None),
    )
    monkeypatch.setattr(core, "read_head_pre_ready_review", lambda *_args: (state, document, None))
    monkeypatch.setattr(core.pre_ready, "load_families", lambda *_args, **_kwargs: (FAMILIES, ""))
    monkeypatch.setattr(core, "read_issue_acceptance_criteria", lambda *_args: ("present", (), ""))
    monkeypatch.setattr(core, "read_pr_commits", lambda *_args: (True, ({"sha": HEAD},), None))
    monkeypatch.setattr(core, "read_pr_pool_review_comments", lambda *_args: (comments, None))


# ---------------------------------------------------------------------------
# Strict exact-head binding: an ancestor-recorded head is stale, never valid.
# ---------------------------------------------------------------------------


def test_an_ancestor_recorded_head_is_stale_not_valid() -> None:
    """An ancestor artifact must never become the authority for a later head."""
    recorded = "c" * 40
    evaluated = "e" * 40
    document = _review_document(authority=_authority(authority_type="opencode", head_sha=recorded))

    verdict = _verify(document, head_sha=evaluated)

    assert verdict.state == "stale"
    assert "recorded for exact head" in verdict.reason
    assert "not the evaluated exact head" in verdict.reason


def test_the_exact_head_recorded_artifact_is_still_valid() -> None:
    verdict = _verify(_review_document())

    assert verdict.state == "valid"
    assert verdict.ok is True, verdict.reason


def test_hosted_admission_rejects_an_artifact_recorded_for_an_ancestor_head(monkeypatch) -> None:
    recorded = "d" * 40
    document = _review_document(authority=_authority(authority_type="opencode", head_sha=recorded))
    _install_governance(monkeypatch, document=document, state="present")
    monkeypatch.setattr(core, "read_pr_commits", lambda *_args: (True, ({"sha": recorded}, {"sha": HEAD}), None))

    state, description = core.verify_pre_ready_hostile_review("repo", "token", HEAD, PR_NUMBER)

    assert state == "failure"
    assert "not the evaluated exact head" in description


def test_an_exact_head_finding_does_not_replace_required_structured_evidence(monkeypatch) -> None:
    comments = (
        {"login": COPILOT, "commit_id": HEAD, "body": "P1 finding with a long substantive adversarial explanation"},
    )
    _install_governance(monkeypatch, document=None, state="absent", comments=comments)

    state, description = core.verify_pre_ready_hostile_review("repo", "token", HEAD, PR_NUMBER)

    assert state == "failure"
    assert "hostile review" in description


def test_zero_exact_head_reviews_fail_closed_without_an_artifact(monkeypatch) -> None:
    _install_governance(monkeypatch, document=None, state="absent", comments=())
    monkeypatch.setattr(core, "read_pr_pool_review_comments", lambda *_args: ((), None))

    state, description = core.verify_pre_ready_hostile_review("repo", "token", HEAD, PR_NUMBER)

    assert state == "failure"
    assert "hostile review" in description


def test_an_exact_head_comment_does_not_rescue_a_stale_artifact(monkeypatch) -> None:
    stale = _review_document(authority=_authority(authority_type="opencode", head_sha="d" * 40))
    comments = (
        {"login": COPILOT, "commit_id": HEAD, "body": "deep substantive adversarial review body with evidence"},
    )
    _install_governance(monkeypatch, document=stale, state="present", comments=comments)

    state, description = core.verify_pre_ready_hostile_review("repo", "token", HEAD, PR_NUMBER)

    assert state == "failure"


def test_an_agent_comment_on_an_older_commit_is_not_exact_head_authority(monkeypatch) -> None:
    comments = (
        {"login": COPILOT, "commit_id": "9" * 40, "body": "finding against older content with full explanation"},
    )
    _install_governance(monkeypatch, document=None, state="absent", comments=comments)

    state, description = core.verify_pre_ready_hostile_review("repo", "token", HEAD, PR_NUMBER)

    assert state == "failure"
    assert "hostile review" in description


# ---------------------------------------------------------------------------
# Trusted exhaustion evidence: the guard relies on machine evidence, not prose.
# ---------------------------------------------------------------------------


def test_a_fake_timeout_attempt_is_unproven_exhaustion(monkeypatch) -> None:
    _use_pool(monkeypatch, _pool())
    document = _review_document(authority=_authority("opencode", attempts=[_attempt(review_timeout_seconds=299)]))

    verdict = _verify(document)

    assert verdict.state == "incomplete"
    assert "ack/review timeout budgets" in verdict.reason
    assert "30/300" in verdict.reason


def test_a_retryable_transient_single_attempt_is_not_exhausted(monkeypatch) -> None:
    _use_pool(monkeypatch, _pool(retries_per_agent=1))
    document = _review_document(
        authority=_authority("opencode", attempts=[_attempt(failure_class="transient", attempt_count=1)])
    )

    verdict = _verify(document)

    assert verdict.state == "incomplete"
    assert "attempt" in verdict.reason


def test_a_missing_invocation_reference_is_unproven_exhaustion(monkeypatch) -> None:
    _use_pool(monkeypatch, _pool())
    document = _review_document(authority=_authority("opencode", attempts=[_attempt(invocation_reference="")]))

    verdict = _verify(document)

    assert verdict.state == "incomplete"
    assert "invocation_reference" in verdict.reason


def test_a_missing_failure_class_is_unproven_exhaustion(monkeypatch) -> None:
    _use_pool(monkeypatch, _pool())
    document = _review_document(authority=_authority("opencode", attempts=[_attempt(failure_class="unexpected")]))

    verdict = _verify(document)

    assert verdict.state == "incomplete"
    assert "failure_class" in verdict.reason


def test_a_permanent_failure_single_attempt_is_trustworthy(monkeypatch) -> None:
    _use_pool(monkeypatch, _pool())
    document = _review_document(
        authority=_authority("opencode", attempts=[_attempt(failure_class="permanent", attempt_count=1)])
    )

    verdict = _verify(document)

    assert verdict.state == "valid"
    assert verdict.ok is True, verdict.reason


def test_two_retryable_transient_attempts_with_the_exact_timeout_are_trustworthy(monkeypatch) -> None:
    _use_pool(monkeypatch, _pool())
    document = _review_document(authority=_authority("opencode", attempts=[_attempt()]))

    verdict = _verify(document)

    assert verdict.state == "valid"
    assert verdict.ok is True, verdict.reason


def test_a_guard_that_skips_an_enabled_alternate_is_pool_not_exhausted(monkeypatch) -> None:
    _use_pool(monkeypatch, _pool(agents=(ALTERNATE,)))
    document = _review_document(authority=_authority("opencode", attempts=[_attempt()]))

    verdict = _verify(document)

    assert verdict.state == "incomplete"
    assert ALTERNATE["id"] in verdict.reason


def test_exhaustion_failure_kind_distinguishes_unproven_from_unattempted(monkeypatch) -> None:
    pool = _pool()
    _use_pool(monkeypatch, pool)

    fake_timeout = _authority("opencode", attempts=[_attempt(review_timeout_seconds=299)])
    assert review.exhaustion_failure_kind(pool, fake_timeout, "opencode") == "EXHAUSTION_UNPROVEN"

    skipped_pool = _pool(agents=(ALTERNATE,))
    _use_pool(monkeypatch, skipped_pool)
    skipped = _authority("opencode", attempts=[_attempt()])
    assert review.exhaustion_failure_kind(skipped_pool, skipped, "opencode") == "POOL_NOT_EXHAUSTED"

    trustworthy = _authority("opencode", attempts=[_attempt()])
    assert review.exhaustion_failure_kind(pool, trustworthy, "opencode") is None


# ---------------------------------------------------------------------------
# Merge-readiness review-authority states are explicit and fail closed.
# ---------------------------------------------------------------------------


def _comment(login: str = COPILOT, commit_id: str = HEAD, body: str = "substantive") -> dict[str, str]:
    return {"login": login, "commit_id": commit_id, "body": body}


def _state(
    *,
    comments=(),
    guard=("absent", None, None),
    threads=0,
    has_unresolved=False,
    guard_trusted=("success", "authenticated exhaustion fixture"),
    pool=None,
):
    """Exercise the production verifier with authenticated transport fixtures."""
    with pytest.MonkeyPatch.context() as patch:
        state, document, error = guard
        snapshots = list(comments)
        if document is not None and not snapshots:
            snapshots = [
                {
                    "id": 1,
                    "agent_id": document["authority"]["type"],
                    "login": "guard[bot]",
                    "state": "COMMENTED",
                    "commit_id": HEAD,
                    "body": json.dumps(document),
                }
            ]
        else:
            snapshots = [
                {**c, "id": 1, "agent_id": "codex", "state": "COMMENTED", "body": json.dumps(_review_document())}
                for c in snapshots
            ]
        _install_governance(patch, document=document, state=state, comments=tuple(snapshots))
        _use_pool(patch, pool or _pool())
        patch.setattr(core, "read_unresolved_review_threads", lambda *a: (tuple(str(n) for n in range(threads)), None))
        patch.setattr(core, "check_reviewer_dispositions", lambda: (not has_unresolved, "unresolved finding"))
        patch.setattr(
            core, "verify_trusted_exhaustion", lambda *a: (guard_trusted[0], "EXHAUSTION_UNPROVEN: " + guard_trusted[1])
        )
        return readiness.resolve_review_authority(
            core.verify_pre_ready_hostile_review("repo", "token", HEAD, PR_NUMBER)
        )


def test_authority_state_missing_with_no_agent_review_and_no_artifact() -> None:
    assert _state().state == "MISSING_REVIEW_AUTHORITY"


def test_authority_state_valid_agent_review_at_the_exact_head() -> None:
    verdict = _state(comments=(_comment(),))
    assert verdict.state == "VALID_AGENT_REVIEW"


def test_authority_state_blocking_findings_with_unresolved_threads() -> None:
    verdict = _state(comments=(_comment(),), threads=1)
    assert verdict.state == "BLOCKING_FINDINGS"


def test_authority_state_blocking_findings_with_validated_unresolved_disposition() -> None:
    verdict = _state(comments=(_comment(),), has_unresolved=True)
    assert verdict.state == "BLOCKING_FINDINGS"


def test_authority_state_missing_when_only_older_commit_review_exists() -> None:
    verdict = _state(comments=(_comment(commit_id="9" * 40),))
    assert verdict.state == "MISSING_REVIEW_AUTHORITY"


def test_authority_state_malformed_when_the_artifact_is_unreadable() -> None:
    verdict = _state(guard=("invalid", None, "not readable JSON"))
    assert verdict.state == "MALFORMED_REVIEW"


def test_a_live_pending_orchestration_cycle_is_not_misclassified_as_malformed() -> None:
    """Issue #534 root cause #2 (live PR #535 failure).

    The shared verifier legitimately reports a third outcome, "pending", when a
    review request is committed and bound to this exact head but no reviewer has
    adopted it yet while a trusted exact-head orchestration cycle is genuinely
    still WAITING_FOR_REVIEWER/REVIEW_IN_PROGRESS/FAILOVER_IN_PROGRESS. The
    resolver only ever handled "success" explicitly and otherwise searched for a
    REVIEW_AUTHORITY_STATES prefix; none of those states is ever the prefix of a
    pending detail, so this ordinary wait silently became a hard MALFORMED_REVIEW
    failure -- exactly what Hunter Merge Readiness reported live on PR #535 after
    the missing ready_for_review trigger (the earlier #534 fix) started publishing
    a real orchestration cycle.
    """
    verdict = readiness.resolve_review_authority(
        ("pending", "WAITING_FOR_REVIEWER: no trusted exact-head orchestration cycle has been published")
    )
    # A live wait is a third outcome, not a hard failure. The tri-state landed on
    # main (#541) is the authority here: a pending exact-head cycle is reported as
    # PENDING_VERIFICATION so readiness blocks on the wait and resolves itself.
    assert verdict.state != "MALFORMED_REVIEW"
    assert verdict.state == readiness.PENDING_VERIFICATION


def test_review_authority_state_waits_while_a_committed_review_request_is_unadopted(monkeypatch) -> None:
    """End-to-end reproduction of the live PR #535 failure through review_authority_state.

    A review-request document (produced by `prepare_request`, never `record`) is
    committed and bound to this exact head; no reviewer has adopted it yet; the
    trusted orchestration cycle is genuinely WAITING_FOR_REVIEWER. Before the fix,
    Hunter Merge Readiness reported this as "failure" (MALFORMED_REVIEW), a state
    that can never resolve on its own since no fix a contributor could push
    changes it -- only a reviewer that the broken contract prevented from ever
    being reachable as "pending" could. After the fix this must be "pending".
    """
    _use_pool(monkeypatch, _pool())
    claims = review.build_claims(
        issue="534",
        base_ref="main",
        base_sha=BASE,
        changes=CANDIDATE_CHANGES,
        acceptance_criteria=(),
        defect_families=(),
        findings=(),
        adversarial_dimensions=tuple(review.REQUIRED_ADVERSARIAL_DIMENSIONS),
    )
    claims_id = review.review_id(claims)
    document = {
        "schema": review.REVIEW_SCHEMA,
        "review_id": claims_id,
        "claims": claims,
        "review_request": {"schema": "hunter.review-request.v1", "claims_id": claims_id},
    }
    _install_governance(monkeypatch, document=document, state="present", comments=())
    monkeypatch.setattr(readiness, "unresolved_review_threads", lambda _number: ())
    monkeypatch.setattr(readiness, "changes_requested_reviewers", lambda _number: ())
    monkeypatch.setattr(core, "check_reviewer_dispositions", lambda: (True, ""))
    monkeypatch.setattr(
        core,
        "pending_review_authority_state",
        lambda *_a: ("pending", "WAITING_FOR_REVIEWER: no trusted exact-head orchestration cycle has been published"),
    )
    monkeypatch.setattr(
        core,
        "review_orchestration_state",
        lambda *_a: ("WAITING_FOR_REVIEWER", "no trusted exact-head orchestration cycle has been published"),
    )
    monkeypatch.setenv("GH_REPO", "owner/repo")
    monkeypatch.setenv("GH_TOKEN", "dummy")

    state, message = readiness.review_authority_state(HEAD, PR_NUMBER)

    assert state == "pending"
    assert "WAITING_FOR_REVIEWER" in message


def test_authority_state_pool_not_exhausted_for_a_guard_that_skips_an_alternate() -> None:
    doc = _review_document(authority=_authority("opencode", attempts=[_attempt()]))
    guard = ("present", doc, None)
    verdict = _state(
        pool=_pool(agents=(ALTERNATE,)),
        guard=guard,
        guard_trusted=("success", ""),
    )
    assert verdict.state == "POOL_NOT_EXHAUSTED"


def test_authority_state_exhaustion_unproven_for_fake_timeout_evidence() -> None:
    doc = _review_document(authority=_authority("opencode", attempts=[_attempt(review_timeout_seconds=299)]))
    guard = ("present", doc, None)
    verdict = _state(
        pool=_pool(),
        guard=guard,
        guard_trusted=("success", ""),
    )
    assert verdict.state == "EXHAUSTION_UNPROVEN"


def test_authority_state_blocks_last_resort_without_verifiable_identity() -> None:
    doc = _review_document(authority=_authority("opencode", head_sha=HEAD, attempts=[_attempt()]))
    guard = ("present", doc, None)
    verdict = _state(
        pool=_pool(),
        guard=guard,
        guard_trusted=("success", ""),
    )
    assert verdict.state == "MISSING_REVIEW_AUTHORITY"


def test_unidentified_guard_cannot_reach_exhaustion_reverification() -> None:
    doc = _review_document(authority=_authority("opencode", head_sha=HEAD, attempts=[_attempt()]))
    guard = ("present", doc, None)
    verdict = _state(
        pool=_pool(),
        guard=guard,
        guard_trusted=("failure", "run evidence is missing"),
    )
    assert verdict.state == "MISSING_REVIEW_AUTHORITY"


def test_review_authority_state_surfaces_the_state_name_and_blocks(monkeypatch) -> None:
    _use_pool(monkeypatch, _pool())
    monkeypatch.setattr(core, "read_head_pre_ready_review", lambda *_args: ("absent", None, None))
    monkeypatch.setattr(core, "read_pr_pool_review_comments", lambda *_args: ((), None))
    monkeypatch.setattr(readiness, "unresolved_review_threads", lambda _number: ())
    monkeypatch.setattr(readiness, "changes_requested_reviewers", lambda _number: ())
    monkeypatch.setattr(core, "check_reviewer_dispositions", lambda: (True, ""))
    _install_governance(monkeypatch, document=None, state="absent")

    state, message = readiness.review_authority_state(HEAD, PR_NUMBER)

    assert state == "pending"
    assert "MISSING_REVIEW_AUTHORITY" in message


def test_a_stale_authority_state_is_surfaced_by_merge_readiness(monkeypatch) -> None:
    _use_pool(monkeypatch, _pool())
    monkeypatch.setattr(core, "read_head_pre_ready_review", lambda *_args: ("absent", None, None))
    monkeypatch.setattr(
        core,
        "read_pr_pool_review_comments",
        lambda *_args: ((_comment(commit_id="9" * 40),), None),
    )
    monkeypatch.setattr(readiness, "unresolved_review_threads", lambda _number: ())
    monkeypatch.setattr(readiness, "changes_requested_reviewers", lambda _number: ())
    monkeypatch.setattr(core, "check_reviewer_dispositions", lambda: (True, ""))
    _install_governance(monkeypatch, document=None, state="absent")
    monkeypatch.setenv("GH_REPO", "owner/repo")
    monkeypatch.setenv("GH_TOKEN", "dummy")

    state, message = readiness.review_authority_state(HEAD, PR_NUMBER)

    assert state == "pending"
    assert "MISSING_REVIEW_AUTHORITY" in message


def test_merge_ready_success_describes_deterministic_authority() -> None:
    decision = readiness.evaluate(
        readiness.StaticReadinessObservation(
            review_authority=("success", "VALID_AGENT_REVIEW: exact-head review verified"),
            governance_status={"id": 99, "state": "success"},
            check_runs=tuple(
                {"id": i, "name": name, "status": "completed", "conclusion": "success"}
                for i, name in enumerate(readiness.REQUIRED_CHECKS, start=1)
            ),
            knowledge_receipt=("success", ""),
        )
    )
    assert decision.state == "success"
    assert "Required PR checks pass; main SonarCloud not assessed;" in decision.description


def test_required_authority_states_are_all_declared() -> None:
    declared = set(readiness.REVIEW_AUTHORITY_STATES)
    assert declared == {
        "MISSING_REVIEW_AUTHORITY",
        "VALID_AGENT_REVIEW",
        "VALID_LAST_RESORT_GUARD",
        "VALID_SCOPED_CORRECTION",
        "STALE_REVIEW",
        "MALFORMED_REVIEW",
        "BLOCKING_FINDINGS",
        "POOL_NOT_EXHAUSTED",
        "EXHAUSTION_UNPROVEN",
    }


# ---------------------------------------------------------------------------
# PR #541: a pending verifier tri-state must never be misclassified as a hard
# failure. The verifier's own contract is success/pending/failure, and only
# "pending" can legitimately carry an orchestration-cycle state name (like
# "WAITING_FOR_REVIEWER") that shares no prefix with any REVIEW_AUTHORITY_STATES
# entry. Production observed exactly this: a freshly committed, structurally
# valid review request with no orchestration cycle published yet was reported
# by Hunter Merge Readiness as "failure: MALFORMED_REVIEW: WAITING_FOR_REVIEWER:
# ..." instead of the benign wait it actually was.
# ---------------------------------------------------------------------------


def test_resolve_review_authority_does_not_misclassify_a_pending_wait_as_malformed() -> None:
    verdict = readiness.resolve_review_authority(
        ("pending", "WAITING_FOR_REVIEWER: no trusted exact-head orchestration cycle has been published")
    )

    assert verdict.state != "MALFORMED_REVIEW"
    assert verdict.state == readiness.PENDING_VERIFICATION


def test_review_authority_state_stays_pending_while_a_fresh_request_awaits_orchestration(monkeypatch) -> None:
    """PR #541 regression: a valid, unadopted review request is a wait, not a failure."""
    monkeypatch.setattr(readiness, "unresolved_review_threads", lambda _number: ())
    monkeypatch.setattr(readiness, "changes_requested_reviewers", lambda _number: ())
    monkeypatch.setattr(core, "check_reviewer_dispositions", lambda: (True, ""))
    monkeypatch.setattr(
        core,
        "verify_pre_ready_hostile_review",
        lambda *_a: ("pending", "WAITING_FOR_REVIEWER: no trusted exact-head orchestration cycle has been published"),
    )
    monkeypatch.setattr(
        core,
        "review_orchestration_state",
        lambda *_a: ("WAITING_FOR_REVIEWER", "no trusted exact-head orchestration cycle has been published"),
    )

    state, message = readiness.review_authority_state(HEAD, PR_NUMBER)

    assert state == "pending", message
    assert "MALFORMED_REVIEW" not in message
    assert "WAITING_FOR_REVIEWER" in message


# ---------------------------------------------------------------------------
# Historical backfill manifest: the curated record set is pinned against drift.
# ---------------------------------------------------------------------------


def _family(family_id: str, *, boundary: str = "review", lifecycle: str = "regression-tested") -> dict[str, Any]:
    return {
        "id": family_id,
        "title": "fixture family",
        "invariant": "fixture invariant",
        "lifecycle": lifecycle,
        "applicability": {"changed_paths": ["scripts/"], "rationale": "fixture"},
        "prevention": {
            "mechanism": "fixture mechanism",
            "boundary": boundary,
            "guard_reference": "scripts/hunter_defect_prevention_preflight.py::validate_historical_defect_backfill",
        },
        "regression_evidence": [
            "tests/test_historical_defect_backfill.py::test_the_canonical_historical_defect_backfill_is_valid"
        ],
        "sources": ["fixture"],
    }


def _record(**overrides: object) -> dict[str, Any]:
    record: dict[str, object] = {
        "id": "HBF-999-001",
        "source_pr": 999,
        "source_reference": "reviewer inline comment 9999999999",
        "reviewer": "chatgpt-codex-connector[bot]",
        "severity": "P1",
        "classification": "confirmed",
        "original_defect": "the fixture defect",
        "canonical_family": "DFF-099",
        "dff_id": "DFF-099",
        "fix_reference": "PR #999",
        "regression_test_reference": "tests/test_historical_defect_backfill.py::test_the_canonical_historical_defect_backfill_is_valid",
        "selector_reference": "DFF-099 scope declares scripts/",
        "gate_reference": "scripts/hunter_defect_prevention_preflight.py::validate_historical_defect_backfill",
        "status": "guarded",
    }
    record.update(overrides)
    return record


def _pin(record: dict[str, object]) -> dict[str, Any]:
    return {
        "source_pr": record["source_pr"],
        "dff_id": record["dff_id"],
        "classification": record["classification"],
        "severity": record["severity"],
        "status": record["status"],
        "defect_digest": prevention.historical_defect_digest(record),
    }


def _write(tmp_path, *, records=None, manifest=None) -> object:
    records = list(records) if records is not None else [_record()]
    if manifest is None:
        manifest = {
            "version": 1,
            "record_ids": sorted(str(r["id"]) for r in records),
            "confirmed_ids": sorted(str(r["id"]) for r in records if r["classification"] == "confirmed"),
            "family_ids": sorted(
                str(r["dff_id"]) for r in records if r["classification"] == "confirmed" and str(r["dff_id"])
            ),
            "included_pull_requests": sorted(int(r["source_pr"]) for r in records),
            "pins": {str(r["id"]): _pin(r) for r in records},
        }
    manifest["expected_count"] = len(manifest["record_ids"])
    path = tmp_path / "HISTORICAL_DEFECT_BACKFILL.json"
    path.write_text(
        json.dumps(
            {
                "version": 1,
                "purpose": "test",
                "window": {"pull_requests": [999]},
                "manifest": manifest,
                "records": records,
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    return path


def _patch(monkeypatch, tmp_path, *, records=None, manifest=None) -> None:
    if manifest == "missing":
        records = list(records) if records is not None else [_record()]
        path = tmp_path / "HISTORICAL_DEFECT_BACKFILL.json"
        path.write_text(
            json.dumps(
                {"version": 1, "purpose": "test", "window": {"pull_requests": [999]}, "records": records},
                indent=2,
            ),
            encoding="utf-8",
        )
    else:
        path = _write(tmp_path, records=records, manifest=manifest)
    monkeypatch.setattr(prevention, "BACKFILL_PATH", path)
    if manifest != "missing":
        pinned = json.loads(path.read_text())["manifest"]
        monkeypatch.setattr(
            prevention,
            "TRUSTED_BACKFILL_MANIFEST_DIGEST",
            hashlib.sha256(json.dumps(pinned, sort_keys=True, separators=(",", ":")).encode()).hexdigest(),
        )


def _governing_registry(monkeypatch, tmp_path) -> None:
    path = tmp_path / "registry.json"
    path.write_text(
        json.dumps({"version": 1, "defects": [], "families": [_family("DFF-099")]}, indent=2), encoding="utf-8"
    )
    monkeypatch.setattr(prevention, "REGISTRY_PATH", path)


def test_the_canonical_backfill_gains_a_matching_manifest() -> None:
    assert prevention.validate_historical_defect_backfill() == []
    backfill = prevention._load_object(prevention.BACKFILL_PATH)
    manifest = backfill["manifest"]
    assert manifest["version"] == 1
    assert manifest["record_ids"] == sorted(str(r["id"]) for r in backfill["records"])
    assert manifest["confirmed_ids"] == sorted(
        str(r["id"]) for r in backfill["records"] if r["classification"] == "confirmed"
    )


def test_backfill_without_a_manifest_is_refused(monkeypatch, tmp_path) -> None:
    _patch(monkeypatch, tmp_path, manifest="missing")
    _governing_registry(monkeypatch, tmp_path)
    errors = prevention.validate_historical_defect_backfill()
    assert any("manifest" in error for error in errors)


def test_a_deleted_pinned_record_is_refused(monkeypatch, tmp_path) -> None:
    manifest = {
        "version": 1,
        "record_ids": ["HBF-999-001", "HBF-999-002"],
        "confirmed_ids": ["HBF-999-001"],
        "family_ids": ["DFF-099"],
        "included_pull_requests": [999],
        "pins": {str(r["id"]): _pin(r) for r in (_record(), _record(id="HBF-999-002"))},
    }
    _patch(monkeypatch, tmp_path, records=[_record(), _record(id="HBF-999-002")], manifest=manifest)
    _governing_registry(monkeypatch, tmp_path)

    # HBF-999-002 is silently deleted from records while the manifest still pins it.
    backfill = prevention._load_object(prevention.BACKFILL_PATH)
    backfill["records"] = [r for r in backfill["records"] if r["id"] != "HBF-999-002"]
    prevention.BACKFILL_PATH.write_text(json.dumps(backfill, indent=2), encoding="utf-8")

    errors = prevention.validate_historical_defect_backfill()
    assert any("HBF-999-002" in error for error in errors)


def test_an_unsigned_new_record_is_refused(monkeypatch, tmp_path) -> None:
    _patch(monkeypatch, tmp_path, records=[_record()])
    _governing_registry(monkeypatch, tmp_path)
    backfill = prevention._load_object(prevention.BACKFILL_PATH)
    backfill["records"].append(_record(id="HBF-999-009"))
    prevention.BACKFILL_PATH.write_text(json.dumps(backfill, indent=2), encoding="utf-8")

    errors = prevention.validate_historical_defect_backfill()
    assert any("HBF-999-009" in error for error in errors)


def test_a_pinned_record_whose_family_changed_is_refused(monkeypatch, tmp_path) -> None:
    _patch(monkeypatch, tmp_path, records=[_record()])
    _governing_registry(monkeypatch, tmp_path)
    backfill = prevention._load_object(prevention.BACKFILL_PATH)
    backfill["records"][0]["dff_id"] = "DFF-777"
    backfill["records"][0]["canonical_family"] = "DFF-777"
    prevention.BACKFILL_PATH.write_text(json.dumps(backfill, indent=2), encoding="utf-8")

    errors = prevention.validate_historical_defect_backfill()
    assert any("DFF-777" in error for error in errors)


def test_a_pinned_record_whose_defect_text_changed_is_refused(monkeypatch, tmp_path) -> None:
    _patch(monkeypatch, tmp_path, records=[_record()])
    _governing_registry(monkeypatch, tmp_path)
    backfill = prevention._load_object(prevention.BACKFILL_PATH)
    backfill["records"][0]["original_defect"] = "silently rewritten defect text"
    prevention.BACKFILL_PATH.write_text(json.dumps(backfill, indent=2), encoding="utf-8")

    errors = prevention.validate_historical_defect_backfill()
    assert any("digest" in error for error in errors)


def test_a_matching_manifests_backfill_is_valid(monkeypatch, tmp_path) -> None:
    _patch(monkeypatch, tmp_path, records=[_record()])
    _governing_registry(monkeypatch, tmp_path)
    assert prevention.validate_historical_defect_backfill() == []


# ---------------------------------------------------------------------------
# Machine-gate accounting: only executing machine boundaries count as gated.
# ---------------------------------------------------------------------------


def test_only_machine_boundary_families_count_as_gated(monkeypatch, tmp_path) -> None:
    families = [
        _family("DFF-091", boundary="hosted-gate", lifecycle="hosted-enforced"),
        _family("DFF-092", boundary="local-pre-push", lifecycle="locally-enforced"),
        _family("DFF-093", boundary="review", lifecycle="regression-tested"),
    ]
    records = [
        _record(id="HBF-091-001", dff_id="DFF-091", canonical_family="DFF-091"),
        _record(id="HBF-092-001", dff_id="DFF-092", canonical_family="DFF-092"),
        _record(id="HBF-093-001", dff_id="DFF-093", canonical_family="DFF-093"),
    ]
    path = tmp_path / "HISTORICAL_DEFECT_BACKFILL.json"
    path.write_text(
        json.dumps(
            {
                "version": 1,
                "purpose": "test",
                "window": {"pull_requests": [999]},
                "manifest": {
                    "version": 1,
                    "record_ids": sorted(r["id"] for r in records),
                    "confirmed_ids": sorted(r["id"] for r in records),
                    "family_ids": ["DFF-091", "DFF-092", "DFF-093"],
                    "included_pull_requests": [999],
                    "pins": {r["id"]: _pin(r) for r in records},
                },
                "records": records,
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    registry_path = tmp_path / "registry.json"
    registry_path.write_text(
        json.dumps({"version": 1, "defects": [], "families": families}, indent=2),
        encoding="utf-8",
    )
    monkeypatch.setattr(prevention, "BACKFILL_PATH", path)
    monkeypatch.setattr(prevention, "REGISTRY_PATH", registry_path)

    monkeypatch.setattr(
        prevention,
        "MACHINE_FAMILY_BINDINGS",
        {
            (
                f["id"],
                f["prevention"]["boundary"],
                f["prevention"]["guard_reference"],
            ): "scripts/hunter_defect_prevention_preflight.py::validate_defect_prevention_lifecycle"
            for f in families[:2]
        },
    )
    coverage = prevention.historical_backfill_coverage()
    assert coverage["families_with_gate"] == 2
    assert coverage["families_without_gate"] == 1
    assert coverage["confirmed_families"] == 3


def test_a_nonempty_gate_reference_on_a_review_boundary_is_not_a_machine_gate(monkeypatch, tmp_path) -> None:
    families = [_family("DFF-094", boundary="review", lifecycle="regression-tested")]
    records = [_record(id="HBF-094-001", dff_id="DFF-094", canonical_family="DFF-094")]
    path = tmp_path / "HISTORICAL_DEFECT_BACKFILL.json"
    path.write_text(
        json.dumps(
            {
                "version": 1,
                "purpose": "test",
                "window": {"pull_requests": [999]},
                "manifest": {
                    "version": 1,
                    "record_ids": ["HBF-094-001"],
                    "confirmed_ids": ["HBF-094-001"],
                    "family_ids": ["DFF-094"],
                    "included_pull_requests": [999],
                    "pins": {r["id"]: _pin(r) for r in records},
                },
                "records": records,
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    registry_path = tmp_path / "registry.json"
    registry_path.write_text(
        json.dumps({"version": 1, "defects": [], "families": families}, indent=2),
        encoding="utf-8",
    )
    monkeypatch.setattr(prevention, "BACKFILL_PATH", path)
    monkeypatch.setattr(prevention, "REGISTRY_PATH", registry_path)

    coverage = prevention.historical_backfill_coverage()
    assert coverage["families_with_gate"] == 0


def test_the_canonical_backfill_reports_review_boundary_families_as_without_a_gate() -> None:
    coverage = prevention.historical_backfill_coverage()
    assert coverage["families_without_gate"] > 0
    assert coverage["families_with_gate"] < coverage["confirmed_families"]


def test_families_without_a_machine_gate_do_not_fail_the_guard() -> None:
    assert prevention.validate_historical_defect_backfill() == []


def test_zero_reviews_cannot_admit_a_candidate_authored_exact_head_artifact(monkeypatch):
    _install_governance(monkeypatch, document=_review_document())
    assert core.verify_pre_ready_hostile_review("repo", "token", HEAD, PR_NUMBER)[0] == "failure"


def test_zero_reviews_cannot_admit_when_no_defect_family_applies(monkeypatch):
    _install_governance(monkeypatch, document=None, state="absent")
    monkeypatch.setattr(core.pre_ready, "load_families", lambda: ((), ""))
    assert core.verify_pre_ready_hostile_review("repo", "token", HEAD, PR_NUMBER)[0] == "failure"


def test_guard_with_unresolved_threads_is_never_valid():
    assert (
        _state(
            guard=("present", _review_document(authority=_authority("opencode", attempts=[_attempt()])), None),
            threads=1,
        ).state
        == "MISSING_REVIEW_AUTHORITY"
    )


def test_correct_looking_exhaustion_without_trusted_result_is_blocked(monkeypatch):
    _use_pool(monkeypatch, _pool())
    _install_governance(monkeypatch, document=_review_document(authority=_authority("opencode", attempts=[_attempt()])))
    monkeypatch.setattr(core, "request_json", lambda *a, **kw: {})
    assert core.verify_pre_ready_hostile_review("repo", "token", HEAD, PR_NUMBER)[0] == "failure"


def _trusted_review(
    agent_id="codex", body="Completed adversarial review of this exact change with no blocking findings."
):
    return {"id": 31, "login": COPILOT, "agent_id": agent_id, "commit_id": HEAD, "body": body, "state": "COMMENTED"}


def test_positive_exact_head_review_and_complete_evidence_admit(monkeypatch):
    _install_governance(monkeypatch, document=_review_document(), comments=(_trusted_review(),))
    monkeypatch.setattr(core, "read_unresolved_review_threads", lambda *a: ((), None))
    monkeypatch.setattr(core, "check_reviewer_dispositions", lambda: (True, ""))
    assert core.verify_pre_ready_hostile_review("repo", "token", HEAD, PR_NUMBER)[0] == "success"


def test_external_exact_head_structured_review_avoids_artifact_commit(monkeypatch):
    document = _review_document()
    _install_governance(
        monkeypatch, document=None, state="absent", comments=(_trusted_review(body=json.dumps(document)),)
    )
    monkeypatch.setattr(core, "read_unresolved_review_threads", lambda *a: ((), None))
    monkeypatch.setattr(core, "check_reviewer_dispositions", lambda: (True, ""))
    assert core.verify_pre_ready_hostile_review("repo", "token", HEAD, PR_NUMBER)[0] == "success"


def test_exact_head_review_cannot_admit_unresolved_threads(monkeypatch):
    _install_governance(monkeypatch, document=_review_document(), comments=(_trusted_review(),))
    monkeypatch.setattr(core, "read_unresolved_review_threads", lambda *a: (("thread",), None))
    assert core.verify_pre_ready_hostile_review("repo", "token", HEAD, PR_NUMBER)[0] == "failure"


def test_review_fetch_uses_submitted_reviews_and_rejects_spoofed_identity(monkeypatch):
    rows = [
        dict(
            id=1,
            user={"login": COPILOT},
            commit_id=HEAD,
            state="COMMENTED",
            body="Completed adversarial review with detailed evidence for all changed paths.",
        ),
        dict(
            id=2,
            user={"login": "author"},
            commit_id=HEAD,
            state="APPROVED",
            body="Completed adversarial review with detailed evidence for all changed paths.",
        ),
    ]
    monkeypatch.setattr(core, "request_json", lambda *a: rows)
    reviews, error = core.read_pr_pool_review_comments("repo", "token", PR_NUMBER, _pool(), HEAD)
    assert error is None
    assert [r["id"] for r in reviews if r["agent_id"]] == [1]
    assert reviews[0]["agent_id"] == "codex"


def _trusted_exhaustion(monkeypatch, *, outcome="timed_out", **overrides):
    agent = {**CODEX_AGENT, "trigger_method": "configured trigger", "evidence_parser": "configured parser"}
    pool = {**_pool(), "agents": (agent,)}
    attempt = _attempt(invocation_reference=f"pulls/{PR_NUMBER}/reviews/31")
    evidence = dict(
        schema="hunter.reviewer-attempt.v1",
        head_sha=HEAD,
        agent_id="codex",
        priority=1,
        ack_timeout_seconds=30,
        review_timeout_seconds=300,
        trigger_method="configured trigger",
        retryable=True,
        evidence_parser="configured parser",
        retries_per_agent=0,
        status="exhausted",
        attempt_count=1,
        failure_class="transient",
        outcome=outcome,
    )
    evidence.update(overrides)
    result = dict(id=31, commit_id=HEAD, state="COMMENTED", user={"login": COPILOT}, body=json.dumps(evidence))
    monkeypatch.setattr(core, "request_json", lambda *a: result)
    return core.verify_trusted_exhaustion(
        "repo", "token", PR_NUMBER, HEAD, pool, _authority("opencode", attempts=[attempt])
    )


def test_actual_trusted_configured_exhaustion_allows_guard_eligibility(monkeypatch):
    assert _trusted_exhaustion(monkeypatch)[0] == "success"


def test_trusted_result_cannot_substitute_a_different_timeout(monkeypatch):
    assert _trusted_exhaustion(monkeypatch, review_timeout_seconds=1)[0] == "failure"


def test_trusted_result_cannot_substitute_a_different_trigger(monkeypatch):
    assert _trusted_exhaustion(monkeypatch, trigger_method="unconfigured trigger")[0] == "failure"


def test_available_reviewer_is_not_exhausted(monkeypatch):
    assert _trusted_exhaustion(monkeypatch, outcome="available")[0] == "failure"


def test_rewriting_records_and_manifest_together_cannot_remove_accepted_history(monkeypatch, tmp_path):
    original = prevention._load_object(prevention.BACKFILL_PATH)
    original["records"] = [r for r in original["records"] if r["id"] != "HBF-450-001"]
    original["manifest"] = prevention.historical_manifest(original["records"])
    path = tmp_path / "backfill.json"
    path.write_text(json.dumps(original))
    monkeypatch.setattr(prevention, "BACKFILL_PATH", path)
    assert any("trusted canonical manifest" in e for e in prevention.validate_historical_defect_backfill())


def test_a_declared_machine_boundary_without_an_executing_binding_is_not_gated():
    family = _family("DFF-099", boundary="hosted-gate", lifecycle="hosted-enforced")
    assert not prevention._family_has_machine_gate(family)


def test_audited_canonical_machine_boundary_is_gated():
    registry = prevention._load_object(prevention.REGISTRY_PATH)
    family = next(f for f in registry["families"] if f["id"] == "DFF-013")
    assert prevention._family_has_machine_gate(family)


def test_pr469_zero_reviews_all_checks_green_does_not_require_terminal_review_opportunity(monkeypatch):
    _install_governance(monkeypatch, document=_review_document())
    authority = core.verify_pre_ready_hostile_review("repo", "token", HEAD, PR_NUMBER)
    observation = readiness.StaticReadinessObservation(
        review_authority=authority,
        governance_status={"id": 99, "state": "success"},
        check_runs=tuple(
            {"id": n, "name": name, "status": "completed", "conclusion": "success"}
            for n, name in enumerate(readiness.REQUIRED_CHECKS, 1)
        ),
        knowledge_receipt=("success", ""),
    )
    assert readiness.evaluate(observation).state == "success"


def test_zero_external_review_does_not_force_ready_candidate_back_to_draft(monkeypatch):
    import hunter_candidate_admission as admission

    pr = {"state": "open", "draft": False, "head": {"sha": HEAD}, "base": {"ref": "main"}, "node_id": "PR469"}
    monkeypatch.setattr(core, "read_mergeability", lambda *a: pr)
    monkeypatch.setattr(core, "candidate_admission", lambda *a: ("success", "deterministic admission verified"))
    monkeypatch.setattr(admission, "ready_checks", lambda *a: ("success", "deterministic gates green"))
    transitions = []
    monkeypatch.setattr(admission, "convert_to_draft", lambda token, node: transitions.append(node) or True)
    assert admission.enforce_candidate_admission("repo", "token", PR_NUMBER) == 0
    assert transitions == []


def test_pending_admission_keeps_ready_pr_available_to_reviewers(monkeypatch):
    import hunter_candidate_admission as admission

    pr = {"state": "open", "draft": False, "head": {"sha": HEAD}, "base": {"ref": "main"}, "node_id": "PR469"}
    monkeypatch.setattr(core, "read_mergeability", lambda *a: pr)
    monkeypatch.setattr(core, "candidate_admission", lambda *a: ("pending", "review authority is unproven"))
    transitions = []
    monkeypatch.setattr(admission, "convert_to_draft", lambda token, node: transitions.append(node) or True)
    assert admission.enforce_candidate_admission("repo", "token", PR_NUMBER) == 0
    assert transitions == []


def test_reviewed_candidate_waits_ready_for_unpublished_security_checks(monkeypatch):
    import hunter_candidate_admission as admission

    pr = {
        "state": "open",
        "draft": False,
        "head": {"sha": HEAD},
        "base": {"ref": "main"},
        "node_id": "PR469",
        "mergeable": True,
    }
    monkeypatch.setattr(core, "read_mergeability", lambda *a: pr)
    monkeypatch.setattr(core, "candidate_admission", lambda *a: ("success", "valid exact-head review"))
    monkeypatch.setattr(core, "request_json", lambda *a: {"check_runs": []} if "check-runs" in a[-1] else [])
    transitions = []
    monkeypatch.setattr(admission, "convert_to_draft", lambda token, node: transitions.append(node) or True)
    assert admission.enforce_candidate_admission("repo", "token", PR_NUMBER) == 0
    assert transitions == []


def test_external_structured_review_cannot_claim_another_reviewers_identity(monkeypatch):
    document = _review_document()
    forged = {
        **_trusted_review(agent_id="alternate-agent-1", body=json.dumps(document)),
        "login": "alternate[bot]",
        "id": 32,
    }
    _install_governance(monkeypatch, document=None, state="absent", comments=(_trusted_review(), forged))
    monkeypatch.setattr(core, "read_unresolved_review_threads", lambda *a: ((), None))
    monkeypatch.setattr(core, "check_reviewer_dispositions", lambda: (True, ""))
    assert core.verify_pre_ready_hostile_review("repo", "token", HEAD, PR_NUMBER)[0] == "failure"


def test_human_changes_requested_blocks_even_with_exact_codex_review(monkeypatch):
    document = _review_document()
    _install_governance(monkeypatch, document=document)
    rows = [
        dict(id=1, user={"login": COPILOT}, commit_id=HEAD, state="COMMENTED", body=json.dumps(document)),
        dict(id=2, user={"login": "human-reviewer"}, commit_id=HEAD, state="CHANGES_REQUESTED", body=""),
    ]
    monkeypatch.setattr(core, "read_pr_pool_review_comments", _REAL_READ_REVIEWS)
    monkeypatch.setattr(core, "request_json", lambda *a: rows)
    monkeypatch.setattr(core, "read_unresolved_review_threads", lambda *a: ((), None))
    monkeypatch.setattr(core, "check_reviewer_dispositions", lambda: (True, ""))
    assert core.verify_pre_ready_hostile_review("repo", "token", HEAD, PR_NUMBER)[0] == "failure"


def test_ready_workflow_can_read_required_check_evidence():
    import yaml

    workflow = yaml.safe_load((prevention.ROOT / ".github/workflows/hunter-candidate-admission.yml").read_text())
    assert workflow["permissions"].get("checks") == "read"
    assert workflow["permissions"].get("statuses") == "read"


def test_every_hosted_review_consumer_can_read_collector_and_guard_evidence():
    import yaml

    workflows = prevention.ROOT / ".github/workflows"
    expected = {
        "hunter-candidate-admission.yml": {"actions": "read", "checks": "read"},
        "hunter-governance-review.yml": {"actions": "read", "checks": "read"},
        "hunter-governance-reconcile.yml": {"actions": "write", "checks": "read"},
        "hunter-merge-readiness.yml": {"actions": "read", "checks": "read"},
    }
    for filename, permissions in expected.items():
        workflow = yaml.safe_load((workflows / filename).read_text())
        for permission, access in permissions.items():
            assert workflow["permissions"].get(permission) == access


def _request_and_ack():
    document = _review_document(authority=_authority(head_sha="c" * 40))
    document["review_request"] = {"schema": "hunter.review-request.v1", "claims_id": document["review_id"]}
    ack = {
        "schema": "hunter.review-ack.v1",
        "head_sha": HEAD,
        "claims_id": document["review_id"],
        "verdict": "clear",
        "summary": "Completed the adversarial review of all requested criteria and changed surfaces; no blocking findings remain.",
    }
    return document, ack


def test_review_fetch_rejects_authenticated_native_codex_clear_issue_comment(monkeypatch):
    body = (
        "Codex Review: Didn't find any major issues. Nice work!\n\n"
        f"**Reviewed commit:** `{HEAD[:10]}`\n\n"
        "<details><summary>ℹ️ About Codex in GitHub</summary>\nGitHub integration details\n</details>"
    )

    def request(_repository, _token, _method, path, *_args):
        if path.startswith("pulls/"):
            return []
        if path.startswith("issues/"):
            return [
                {
                    "id": 99,
                    "user": {"login": COPILOT},
                    "body": body,
                    "created_at": "2026-09-13T23:00:00Z",
                    "html_url": "https://github.com/fafa33/Project-Hunter/pull/476#issuecomment-99",
                },
            ]
        raise AssertionError(path)

    monkeypatch.setattr(core, "request_json", request)
    observations, error = core.read_pr_pool_review_comments("repo", "token", PR_NUMBER, _pool(), HEAD)

    assert error is None
    assert observations == []


def test_authenticated_native_codex_issue_comment_does_not_adopt_exact_head_review_request(monkeypatch):
    monkeypatch.setattr(
        core,
        "pending_review_authority_state",
        lambda *_a: ("failure", "MISSING_REVIEW_AUTHORITY: terminal reviewer exhaustion"),
    )
    document, _ = _request_and_ack()
    native = {
        **_trusted_review(
            body=(
                "Codex Review: Didn't find any major issues. Nice work!\n\n"
                f"**Reviewed commit:** `{HEAD[:10]}`\n\n"
                "<details><summary>ℹ️ About Codex in GitHub</summary>\nGitHub integration details\n</details>"
            )
        ),
        "source_kind": "issue_comment",
        "submitted_at": "2026-09-13T23:00:00Z",
    }
    _install_governance(monkeypatch, document=document, comments=(native,))
    monkeypatch.setattr(core, "read_unresolved_review_threads", lambda *a: ((), None))
    monkeypatch.setattr(core, "check_reviewer_dispositions", lambda: (True, ""))

    state, reason = core.verify_pre_ready_hostile_review("repo", "token", HEAD, PR_NUMBER)

    assert state == "failure", reason


def test_a_current_authenticated_acknowledgement_establishes_new_exact_head_authority(monkeypatch):
    document, ack = _request_and_ack()
    snapshot = {**_trusted_review(body=json.dumps(ack)), "submitted_at": "2026-09-13T23:00:00Z"}
    _install_governance(monkeypatch, document=document, comments=(snapshot,))
    monkeypatch.setattr(core, "read_unresolved_review_threads", lambda *a: ((), None))
    monkeypatch.setattr(core, "check_reviewer_dispositions", lambda: (True, ""))
    assert core.verify_pre_ready_hostile_review("repo", "token", HEAD, PR_NUMBER)[0] == "success"
    assert document["authority"]["head_sha"] == "c" * 40  # Historical evidence is not rebound.


def test_a_request_without_explicit_reviewer_adoption_is_not_authority(monkeypatch):
    monkeypatch.setattr(
        core,
        "pending_review_authority_state",
        lambda *_a: ("failure", "MISSING_REVIEW_AUTHORITY: terminal reviewer exhaustion"),
    )
    document, ack = _request_and_ack()
    _install_governance(monkeypatch, document=document, comments=(_trusted_review(),))
    assert core.verify_pre_ready_hostile_review("repo", "token", HEAD, PR_NUMBER)[0] == "failure"


def test_review_request_adoption_of_another_claims_digest_is_blocked(monkeypatch):
    monkeypatch.setattr(
        core,
        "pending_review_authority_state",
        lambda *_a: ("failure", "MISSING_REVIEW_AUTHORITY: terminal reviewer exhaustion"),
    )
    document, ack = _request_and_ack()
    ack["claims_id"] = "0" * 64
    _install_governance(monkeypatch, document=document, comments=(_trusted_review(body=json.dumps(ack)),))
    assert core.verify_pre_ready_hostile_review("repo", "token", HEAD, PR_NUMBER)[0] == "failure"


def test_github_actions_ack_without_matching_result_cannot_create_api_review_authority(monkeypatch):
    _document, ack = _request_and_ack()
    ack.update({"reviewer_agent": "gemini", "collector_run_id": 123, "response_digest": "e" * 64})
    pool = _pool(
        agents=(
            {
                "id": "gemini",
                "priority": 2,
                "enabled": True,
                "exact_head_support": True,
                "timeout_seconds": 300,
                "retryable": False,
                "trigger_method": "api:gemini",
                "evidence_parser": "provider-json.v1",
            },
        )
    )

    def request(_repository, _token, _method, path, *_args):
        if path.startswith("pulls/"):
            return []
        if path.startswith("issues/"):
            return [
                {
                    "id": 99,
                    "user": {"login": "github-actions[bot]"},
                    "body": json.dumps(ack),
                    "created_at": "2026-09-13T23:00:00Z",
                    "html_url": "https://github.com/fafa33/Project-Hunter/pull/476#issuecomment-99",
                }
            ]
        raise AssertionError(path)

    monkeypatch.setattr(core, "request_json", request)
    observations, error = core.read_pr_pool_review_comments("repo", "token", PR_NUMBER, pool, HEAD)

    assert error is None
    assert observations == []


def test_github_actions_ack_requires_matching_trusted_api_result(monkeypatch):
    document, ack = _request_and_ack()
    ack.update({"reviewer_agent": "gemini", "collector_run_id": 123, "trigger_id": 456, "response_digest": "e" * 64})
    pool = _pool(
        agents=(
            {
                "id": "gemini",
                "priority": 2,
                "enabled": True,
                "exact_head_support": True,
                "timeout_seconds": 300,
                "retryable": False,
                "trigger_method": "api:gemini",
                "evidence_parser": "provider-json.v1",
            },
        )
    )
    result = {
        "schema": "hunter.reviewer-result.v1",
        "head_sha": HEAD,
        "claims_id": document["review_id"],
        "reviewer_agent": "gemini",
        "collector_run_id": 123,
        "trigger_id": 456,
        "verdict": "clear",
        "summary": "Completed the adversarial review of all requested criteria and changed surfaces; no blocking findings remain.",
        "response_digest": "e" * 64,
    }
    trigger_body = __import__("hunter_reviewer_collector").api_trigger_body(
        HEAD, document["review_id"], pool["agents"][1], 123, 1, 1
    )
    monkeypatch.setattr(core, "trusted_collector_run", lambda *_a, **_k: True)

    def request(_repository, _token, _method, path, *_args):
        if path.startswith("pulls/"):
            return []
        if path.startswith("issues/"):
            return [
                {
                    "id": 456,
                    "user": {"login": "github-actions[bot]"},
                    "body": trigger_body,
                    "created_at": "2026-09-13T22:59:58Z",
                    "html_url": "trigger",
                },
                {
                    "id": 98,
                    "user": {"login": "github-actions[bot]"},
                    "body": json.dumps(result),
                    "created_at": "2026-09-13T22:59:59Z",
                    "html_url": "https://github.com/fafa33/Project-Hunter/pull/476#issuecomment-98",
                },
                {
                    "id": 99,
                    "user": {"login": "github-actions[bot]"},
                    "body": json.dumps(ack),
                    "created_at": "2026-09-13T23:00:00Z",
                    "html_url": "https://github.com/fafa33/Project-Hunter/pull/476#issuecomment-99",
                },
            ]
        raise AssertionError(path)

    monkeypatch.setattr(core, "request_json", request)
    observations, error = core.read_pr_pool_review_comments("repo", "token", PR_NUMBER, pool, HEAD)

    assert error is None
    assert len(observations) == 1
    assert observations[0]["agent_id"] == "gemini"


def test_github_actions_ack_rejects_mismatched_trusted_api_trigger_id(monkeypatch):
    document, ack = _request_and_ack()
    ack.update({"reviewer_agent": "gemini", "collector_run_id": 123, "trigger_id": 999, "response_digest": "e" * 64})
    pool = _pool(
        agents=(
            {
                "id": "gemini",
                "priority": 2,
                "enabled": True,
                "exact_head_support": True,
                "timeout_seconds": 300,
                "retryable": False,
                "trigger_method": "api:gemini",
                "evidence_parser": "provider-json.v1",
            },
        )
    )
    result = {
        "schema": "hunter.reviewer-result.v1",
        "head_sha": HEAD,
        "claims_id": document["review_id"],
        "reviewer_agent": "gemini",
        "collector_run_id": 123,
        "trigger_id": 456,
        "verdict": "clear",
        "summary": "Completed the adversarial review of all requested criteria and changed surfaces; no blocking findings remain.",
        "response_digest": "e" * 64,
    }

    def request(_repository, _token, _method, path, *_args):
        if path.startswith("pulls/"):
            return []
        if path.startswith("issues/"):
            return [
                {
                    "id": 98,
                    "user": {"login": "github-actions[bot]"},
                    "body": json.dumps(result),
                    "created_at": "2026-09-13T22:59:59Z",
                    "html_url": "https://github.com/fafa33/Project-Hunter/pull/476#issuecomment-98",
                },
                {
                    "id": 99,
                    "user": {"login": "github-actions[bot]"},
                    "body": json.dumps(ack),
                    "created_at": "2026-09-13T23:00:00Z",
                    "html_url": "https://github.com/fafa33/Project-Hunter/pull/476#issuecomment-99",
                },
            ]
        raise AssertionError(path)

    monkeypatch.setattr(core, "request_json", request)
    observations, error = core.read_pr_pool_review_comments("repo", "token", PR_NUMBER, pool, HEAD)

    assert error is None
    assert observations == []


def test_review_acknowledgement_rejects_contradictory_extra_fields():
    _, ack = _request_and_ack()
    ack["findings"] = [{"severity": "P1", "summary": "A blocking finding remains."}]
    assert core.review_acknowledgement(json.dumps(ack)) is None


def test_review_acknowledgement_accepts_authenticated_codex_view_task_footer():
    _, ack = _request_and_ack()
    body = json.dumps(ack) + "\n\n [View task →](https://chatgpt.com/s/cd_example)"
    assert core.review_acknowledgement(body) == ack


def test_review_acknowledgement_still_rejects_arbitrary_trailing_prose():
    _, ack = _request_and_ack()
    body = json.dumps(ack) + "\n\nLooks good to me."
    assert core.review_acknowledgement(body) is None


def test_a_review_request_cannot_be_verified_locally_as_a_completed_review():
    document, _ = _request_and_ack()
    document["authority"]["head_sha"] = HEAD
    assert not _verify(document).ok


def test_review_request_is_content_bound_without_committed_authority(monkeypatch):
    judgement = {
        "acceptance_criteria": [
            {"id": "AC-1", "criterion": "the gate blocks Ready", "verdict": "satisfied", "evidence": "suite"}
        ],
        "adversarial_dimensions": list(review.REQUIRED_ADVERSARIAL_DIMENSIONS),
        "defect_families": [
            {"family": "DFF-010", "outcome": "clear", "evidence": "swept"},
            {"family": "DFF-013", "outcome": "clear", "evidence": "swept"},
        ],
        "findings": [],
    }
    monkeypatch.setattr(review, "local_changes", lambda *_a, **_k: CANDIDATE_CHANGES)
    document = review.prepare_request(issue="467", base=BASE, head=HEAD, base_ref="main", judgement=judgement)

    assert "authority" not in document
    assert document["review_request"] == {
        "schema": "hunter.review-request.v1",
        "claims_id": document["review_id"],
    }
    assert document["claims"]["review_target"] == [change.document() for change in CANDIDATE_CHANGES]


def _request_judgement(*, families: tuple[str, ...] = ("DFF-010", "DFF-013")) -> dict[str, Any]:
    return {
        "acceptance_criteria": [
            {"id": "AC-1", "criterion": "the gate blocks Ready", "verdict": "satisfied", "evidence": "this suite"}
        ],
        "adversarial_dimensions": list(review.REQUIRED_ADVERSARIAL_DIMENSIONS),
        "defect_families": [{"family": name, "outcome": "clear", "evidence": "swept"} for name in families],
        "findings": [],
    }


def test_a_foreign_review_request_document_is_rejected_for_a_different_candidate(monkeypatch) -> None:
    """Issue #534, root cause 2, live: PR #535's exact failure.

    A `.hunter/pre-ready-hostile-review.json` request left committed by an
    unrelated, already-merged PR (base/content it does not describe) is found
    at the current exact head -- the file's mere presence proves nothing;
    content binding does. `hunter_review_orchestrator.ensure_current` reached
    exactly this verdict for PR #535 and correctly did not dispatch a
    collector cycle: this is the fail-closed behaviour proven here directly,
    not a defect.
    """
    foreign_base = "9" * 40
    foreign_changes = (_change("docs/unrelated-file.md", "8" * 40, "added"),)
    monkeypatch.setattr(review, "local_changes", lambda *_a, **_k: foreign_changes)
    foreign_document = review.prepare_request(
        issue="532", base=foreign_base, head=HEAD, base_ref="main", judgement=_request_judgement(families=())
    )

    verdict = review.verify_review_request(
        foreign_document, base_sha=BASE, changes=CANDIDATE_CHANGES, families=FAMILIES, head_sha=HEAD
    )

    assert verdict.ok is False
    assert verdict.state == "stale"


def test_a_freshly_prepared_review_request_bound_to_the_current_candidate_is_valid(monkeypatch) -> None:
    """The paired positive and the fix: a request prepared for THIS candidate.

    `hunter_pre_ready_review.py --request` -- run once by the contributor
    before the PR reaches Ready -- produces exactly this document shape.
    Once committed at the exact head, the same `verify_review_request` call
    `valid_current_review_request` makes finds it valid, which is what lets
    `ensure_current` proceed to `ensure_collector` instead of no-op'ing.
    """
    monkeypatch.setattr(review, "local_changes", lambda *_a, **_k: CANDIDATE_CHANGES)
    document = review.prepare_request(
        issue="534", base=BASE, head=HEAD, base_ref="main", judgement=_request_judgement()
    )

    verdict = review.verify_review_request(
        document, base_sha=BASE, changes=CANDIDATE_CHANGES, families=FAMILIES, head_sha=HEAD
    )

    assert verdict.ok is True, verdict.reason


def _candidate_request(monkeypatch, *, changes: tuple[Any, ...] = CANDIDATE_CHANGES) -> dict[str, Any]:
    """A request produced by the real ``--request`` writer for THIS candidate."""
    monkeypatch.setattr(review, "local_changes", lambda *_a, **_k: changes)
    return review.prepare_request(issue="591", base=BASE, head=HEAD, base_ref="main", judgement=_request_judgement())


def _rebind_request_identity(document: dict[str, Any]) -> dict[str, Any]:
    """Mutate like a real re-authored document: keep the self-identity honest.

    Editing the claims without recomputing the bound identity only proves the
    identity check fired, not that the review_target itself is validated. A
    re-authoring writer recomputes it, so the adversarial cases below recompute
    it too and reach the content comparison.
    """
    identifier = review.review_id(document["claims"])
    document["review_id"] = identifier
    document["review_request"]["claims_id"] = identifier
    return document


def _verify_candidate_request(document: dict[str, Any]) -> review.ReviewVerdict:
    return review.verify_review_request(
        document, base_sha=BASE, changes=CANDIDATE_CHANGES, families=FAMILIES, head_sha=HEAD
    )


def test_ac03_review_request_rejects_a_validly_signed_document_with_no_target(monkeypatch) -> None:
    """Issue #591 AC-03: an omitted review_target fails closed, not silently.

    The pre-publication request writer runs ``verify_review_request`` on the
    document it is about to commit, so a request that drops the changed-file
    binding never reaches publication as a "current" request.
    """
    document = _candidate_request(monkeypatch)
    del document["claims"]["review_target"]

    verdict = _verify_candidate_request(_rebind_request_identity(document))

    assert verdict.ok is False
    assert verdict.state == "incomplete"
    assert "canonical claim set" in verdict.reason


def test_ac03_review_request_rejects_a_mismatched_target_identity(monkeypatch) -> None:
    """A target entry whose blob does not match the candidate content is stale."""
    document = _candidate_request(monkeypatch)
    document["claims"]["review_target"][0]["blob_sha"] = "f" * 40

    verdict = _verify_candidate_request(_rebind_request_identity(document))

    assert verdict.ok is False
    assert verdict.state == "stale"
    assert "different content" in verdict.reason


def test_ac03_review_request_rejects_an_extra_unbound_target_entry(monkeypatch) -> None:
    """An omitted candidate file is as much a mismatch as an extra fabricated one.

    A review that lists a file the candidate never touched (or omits one it did)
    describes different content and must not be admitted.
    """
    document = _candidate_request(monkeypatch)
    document["claims"]["review_target"].append(
        {"blob_sha": "e" * 40, "path": "docs/never-touched.md", "previous_path": "", "status": "added"}
    )

    verdict = _verify_candidate_request(_rebind_request_identity(document))

    assert verdict.ok is False
    assert verdict.state == "stale"


def test_ac03_review_request_rejects_a_mismatched_base(monkeypatch) -> None:
    """A request authored against a different base is stale for this candidate."""
    document = _candidate_request(monkeypatch)
    document["claims"]["base_sha"] = "9" * 40

    verdict = _verify_candidate_request(_rebind_request_identity(document))

    assert verdict.ok is False
    assert verdict.state == "stale"
    assert "taken against base" in verdict.reason


def test_ac03_review_request_rejects_a_stale_target_digest(monkeypatch) -> None:
    """A recomputed target that still carries an old digest is stale, not current.

    This is the "formatting-after-receipt" case (AC-11): the digest is derived
    from the candidate's content, so any post-authoring byte change invalidates
    it even when the emitted target entries look plausible.
    """
    document = _candidate_request(monkeypatch)
    document["claims"]["review_target_digest"] = "0" * 64

    verdict = _verify_candidate_request(_rebind_request_identity(document))

    assert verdict.ok is False
    assert verdict.state == "stale"
    assert "digest" in verdict.reason


def test_ac03_review_request_identity_must_bind_its_claims(monkeypatch) -> None:
    """A request whose claims_id/review_id do not hash its claims is incomplete.

    This is the stale-head binding: a document recorded for an earlier head and
    then edited without re-binding must not pass as the current request.
    """
    document = _candidate_request(monkeypatch)
    document["review_id"] = "d" * 40

    assert _verify_candidate_request(document).state == "incomplete"


def test_ac03_review_request_rejects_malformed_and_incomplete_evidence(monkeypatch) -> None:
    """Non-object, wrong-schema and claimless evidence all fail closed."""
    document = _candidate_request(monkeypatch)

    assert (
        review.verify_review_request(
            None, base_sha=BASE, changes=CANDIDATE_CHANGES, families=FAMILIES, head_sha=HEAD
        ).state
        == "missing"
    )

    wrong_schema = json.loads(json.dumps(document))
    wrong_schema["schema"] = "hunter.not-the-schema.v1"
    assert _verify_candidate_request(wrong_schema).state == "missing"

    no_claims = json.loads(json.dumps(document))
    no_claims["claims"] = []
    assert _verify_candidate_request(no_claims).state == "incomplete"


def test_ac03_review_request_accepts_the_bound_candidate(monkeypatch) -> None:
    """The paired positive: the real writer output for this candidate is valid."""
    verdict = _verify_candidate_request(_candidate_request(monkeypatch))

    assert verdict.ok is True, verdict.reason


def test_ac03_pre_push_validator_rejects_a_review_recorded_for_an_ancestor_head(monkeypatch) -> None:
    """The pre-push validator refuses a review bound to a different exact head.

    ``hunter_pre_push.report_pre_ready_review_state`` calls ``review.verify_local``;
    a document whose authority records an ancestor head must never legitimise the
    current candidate.
    """
    monkeypatch.setattr(review, "load_families", lambda: (FAMILIES, ""))
    monkeypatch.setattr(review, "local_changes", lambda _b, _h, **_k: CANDIDATE_CHANGES)
    monkeypatch.setattr(
        review, "read_review_document", lambda: _review_document(authority=_authority(head_sha="b" * 40))
    )

    verdict = review.verify_local(BASE, HEAD)

    assert verdict.ok is False
    assert verdict.state == "stale"
    assert "exact head" in verdict.reason


def test_ac03_pre_push_validator_rejects_drifted_review_target_content(monkeypatch) -> None:
    """A review describing different content than the candidate is stale here too."""
    drifted = (_change("docs/other-file.md", "7" * 40, "added"),)
    monkeypatch.setattr(review, "load_families", lambda: (FAMILIES, ""))
    monkeypatch.setattr(review, "local_changes", lambda _b, _h, **_k: CANDIDATE_CHANGES)
    monkeypatch.setattr(review, "read_review_document", lambda: _review_document(changes=drifted))

    verdict = review.verify_local(BASE, HEAD)

    assert verdict.ok is False
    assert verdict.state == "stale"
    assert "different content" in verdict.reason


def test_ac03_pre_push_validator_accepts_the_exact_candidate_review(monkeypatch) -> None:
    """The paired positive: a review bound to this exact content/head is valid."""
    monkeypatch.setattr(review, "load_families", lambda: (FAMILIES, ""))
    monkeypatch.setattr(review, "local_changes", lambda _b, _h, **_k: CANDIDATE_CHANGES)
    monkeypatch.setattr(review, "read_review_document", lambda: _review_document())

    verdict = review.verify_local(BASE, HEAD)

    assert verdict.ok is True, verdict.reason


def _fallback_pool(login: str = "fafa33") -> dict[str, Any]:
    return {**_pool(), "last_resort_github_login": login}


def _fallback_ack() -> dict[str, Any]:
    document, ack = _request_and_ack()
    ack["collector_run_id"] = 123
    return {"document": document, "ack": ack}


def test_owner_authored_json_cannot_create_fallback_authority(monkeypatch):
    evidence = _fallback_ack()

    def request(_repository, _token, _method, path, *_args):
        if path.startswith("pulls/"):
            return []
        if path.startswith("issues/"):
            return [
                {
                    "id": 41,
                    "user": {"login": "fafa33"},
                    "body": json.dumps(evidence["ack"]),
                    "created_at": "2026-09-13T23:30:00Z",
                    "html_url": "https://github.com/fafa33/Project-Hunter/pull/469#issuecomment-41",
                }
            ]
        raise AssertionError(path)

    monkeypatch.setattr(core, "request_json", request)
    observations, error = core.read_pr_pool_review_comments("repo", "token", PR_NUMBER, _fallback_pool(), HEAD)

    assert error is None
    assert observations == []


def test_reviewer_pool_without_verifiable_fallback_identity_stays_disabled():
    policy = json.loads(review.CODE_WRITE_POLICY_PATH.read_text())
    policy["review_progression"]["review_authority"]["reviewer_pool"].pop("last_resort_github_login", None)
    pool, error = review.load_reviewer_pool(policy)

    assert error == ""
    assert pool is not None
    assert pool["last_resort_github_login"] == ""


def test_mismatched_login_cannot_map_to_opencode(monkeypatch):
    evidence = _fallback_ack()

    def request(_repository, _token, _method, path, *_args):
        if path.startswith("pulls/"):
            return []
        if path.startswith("issues/"):
            return [{"id": 42, "user": {"login": "someone-else"}, "body": json.dumps(evidence["ack"])}]
        raise AssertionError(path)

    monkeypatch.setattr(core, "request_json", request)
    observations, error = core.read_pr_pool_review_comments("repo", "token", PR_NUMBER, _fallback_pool(), HEAD)

    assert error is None
    assert observations == []


def test_unverified_opencode_fallback_is_rejected_even_after_codex_exhaustion(monkeypatch):
    monkeypatch.setattr(
        core,
        "pending_review_authority_state",
        lambda *_a: ("failure", "MISSING_REVIEW_AUTHORITY: terminal reviewer exhaustion"),
    )
    evidence = _fallback_ack()
    observation = {
        "id": 43,
        "agent_id": "opencode",
        "login": "fafa33",
        "commit_id": HEAD,
        "state": "COMMENTED",
        "source_kind": "issue_comment",
        "submitted_at": "2026-09-13T23:30:00Z",
        "html_url": "https://github.com/fafa33/Project-Hunter/pull/469#issuecomment-43",
        "body": json.dumps(evidence["ack"]),
    }
    _install_governance(monkeypatch, document=evidence["document"], comments=(observation,))
    monkeypatch.setattr(review, "load_reviewer_pool", lambda *_a, **_k: (_pool(), ""))
    monkeypatch.setattr(core, "read_unresolved_review_threads", lambda *_a: ((), None))
    monkeypatch.setattr(core, "check_reviewer_dispositions", lambda: (True, ""))
    monkeypatch.setattr(
        "hunter_reviewer_collector.load_exhaustion",
        lambda *_a: {
            "reviewer_attempts": [_attempt()],
            "collector_run_id": 123,
            "fallback_reason": "trusted collector exhausted Codex",
            "unresolved_thread_count": 0,
            "governance_state": "success",
            "trusted_preflight_state": "success",
            "structured_evidence_status": "complete",
        },
    )

    assert core.verify_pre_ready_hostile_review("repo", "token", HEAD, PR_NUMBER)[0] == "failure"


def test_missing_fallback_identity_leaves_request_blocked_not_ready(monkeypatch):
    monkeypatch.setattr(
        core,
        "pending_review_authority_state",
        lambda *_a: ("failure", "MISSING_REVIEW_AUTHORITY: terminal reviewer exhaustion"),
    )
    document, _ = _request_and_ack()
    _install_governance(monkeypatch, document=document, comments=())
    monkeypatch.setattr(review, "load_reviewer_pool", lambda *_a, **_k: (_pool(), ""))

    state, message = core.verify_pre_ready_hostile_review("repo", "token", HEAD, PR_NUMBER)

    assert state == "failure"
    assert "MISSING_REVIEW_AUTHORITY" in message


def test_inherited_base_review_artifact_is_not_candidate_review(monkeypatch) -> None:
    """A review inherited unchanged from main must not be attributed to a new PR."""
    inherited = _review_document()
    monkeypatch.setattr(core, "read_pr_refs", lambda *_args: (True, "connector/issue-461-next-slice", "main", None))
    monkeypatch.setattr(core, "read_merge_base", lambda *_args: (True, BASE, None))
    monkeypatch.setattr(
        core,
        "read_pr_changed_files",
        lambda *_args: (
            True,
            (core.PullRequestFile("modified", "src/hunter/example.py", "", "3" * 40),),
            None,
        ),
    )
    monkeypatch.setattr(core, "read_head_pre_ready_review", lambda *_args: ("present", inherited, None))
    monkeypatch.setattr(core.pre_ready, "load_families", lambda *_args, **_kwargs: ((), ""))
    monkeypatch.setattr(core, "read_pr_pool_review_comments", lambda *_args: ((), None))

    state, description = core.verify_pre_ready_hostile_review("repo", "token", HEAD, 471)

    assert state == "failure"
    assert "MISSING_REVIEW_AUTHORITY" in description
    assert "claims Issue #467" not in description


def test_inherited_same_issue_review_artifact_is_still_historical(monkeypatch) -> None:
    """Unchanged base evidence is historical even when the new slice binds the same Issue."""
    inherited = _review_document(
        changes=(_change("src/hunter/old_slice.py", "4" * 40),),
        families=(),
    )
    _install_governance(monkeypatch, document=inherited, artifact_changed=False)

    state, description = core.verify_pre_ready_hostile_review("repo", "token", HEAD, PR_NUMBER)

    assert state == "failure"
    assert "MISSING_REVIEW_AUTHORITY" in description
    assert "STALE_REVIEW" not in description
    assert "MALFORMED_REVIEW" not in description


def test_current_exact_review_with_inherited_artifact_waits_for_structured_authority(monkeypatch) -> None:
    """A current review beside inherited evidence must fail closed, never crash or synthesize authority."""
    inherited = _review_document()
    monkeypatch.setattr(core, "read_pr_refs", lambda *_args: (True, "connector/issue-461-next-slice", "main", None))
    monkeypatch.setattr(core, "read_merge_base", lambda *_args: (True, BASE, None))
    monkeypatch.setattr(
        core,
        "read_pr_changed_files",
        lambda *_args: (
            True,
            (core.PullRequestFile("modified", "src/hunter/example.py", "", "3" * 40),),
            None,
        ),
    )
    monkeypatch.setattr(core, "read_head_pre_ready_review", lambda *_args: ("present", inherited, None))
    monkeypatch.setattr(core.pre_ready, "load_families", lambda *_args, **_kwargs: ((), ""))
    monkeypatch.setattr(
        core,
        "read_issue_acceptance_criteria",
        lambda *_args: ("present", ("the live slice remains fail-closed",), ""),
    )
    monkeypatch.setattr(core, "read_pr_pool_review_comments", lambda *_args: ((_trusted_review(),), None))

    state, description = core.verify_pre_ready_hostile_review("repo", "token", HEAD, 472)

    assert state == "failure"
    assert "MISSING_REVIEW_AUTHORITY" in description


def test_native_codex_clear_parser_rejects_trailing_blocker():
    body = (
        "Codex Review: Didn't find any major issues.\n\n"
        "**Reviewed commit:** `aaaaaaaaaa`\n"
        "Blocking finding: exact-head authority can be bypassed"
    )
    assert not core.native_codex_clear_review(body, "a" * 40)


def test_reviewer_result_observation_rejects_blank_summary():
    payload = {
        "schema": "hunter.reviewer-result.v1",
        "head_sha": HEAD,
        "claims_id": "d" * 64,
        "reviewer_agent": "gemini",
        "collector_run_id": 123,
        "trigger_id": 77,
        "verdict": "clear",
        "summary": "   ",
        "response_digest": "e" * 64,
    }
    assert core.review_result_observation(json.dumps(payload)) is None


def test_api_ack_with_matching_result_still_requires_verified_collector_evidence(monkeypatch):
    """Bot comments alone are not authority; the trusted collector must bind the invocation."""
    monkeypatch.setattr(
        core,
        "pending_review_authority_state",
        lambda *_a: ("failure", "MISSING_REVIEW_AUTHORITY: terminal reviewer exhaustion"),
    )
    document, ack = _request_and_ack()
    ack.update({"reviewer_agent": "gemini", "collector_run_id": 123, "trigger_id": 456, "response_digest": "e" * 64})
    result = {
        "schema": "hunter.reviewer-result.v1",
        "head_sha": HEAD,
        "claims_id": document["review_id"],
        "reviewer_agent": "gemini",
        "collector_run_id": 123,
        "trigger_id": 456,
        "verdict": "clear",
        "summary": "Completed the adversarial review; no blocking findings remain.",
        "response_digest": "e" * 64,
    }
    pool = _pool(
        agents=(
            {
                "id": "gemini",
                "priority": 2,
                "enabled": True,
                "exact_head_support": True,
                "timeout_seconds": 300,
                "retryable": False,
                "trigger_method": "api:gemini",
                "evidence_parser": "provider-json.v1",
            },
        )
    )
    monkeypatch.setattr(review, "load_reviewer_pool", lambda *_a, **_k: (pool, ""))
    monkeypatch.setattr(core, "read_pr_refs", lambda *_a: (True, "issue-467-reviewer-pool-failover", "main", None))
    monkeypatch.setattr(core, "read_merge_base", lambda *_a: (True, BASE, None))
    monkeypatch.setattr(
        core,
        "read_pr_changed_files",
        lambda *_a: (
            True,
            tuple(core.PullRequestFile(c.status, c.path, c.previous_path, c.blob_sha) for c in CANDIDATE_CHANGES)
            + (core.PullRequestFile("modified", review.REVIEW_RELATIVE_PATH, "", "9" * 40),),
            None,
        ),
    )
    monkeypatch.setattr(core, "read_head_pre_ready_review", lambda *_a: ("present", document, None))
    monkeypatch.setattr(core.pre_ready, "load_families", lambda *_a, **_k: (FAMILIES, ""))
    monkeypatch.setattr(core, "read_issue_acceptance_criteria", lambda *_a: ("present", (), ""))
    monkeypatch.setattr(core, "read_pr_commits", lambda *_a: (True, ({"sha": HEAD},), None))
    monkeypatch.setattr(core, "read_unresolved_review_threads", lambda *_a: ((), None))
    monkeypatch.setattr(core, "check_reviewer_dispositions", lambda: (True, ""))

    def request(_repo, _token, _method, path, *_args):
        if path.startswith("pulls/"):
            return []
        if path.startswith("issues/"):
            return [
                {
                    "id": 98,
                    "user": {"login": "github-actions[bot]"},
                    "body": json.dumps(result),
                    "created_at": "2026-09-17T20:00:00Z",
                    "html_url": "result",
                },
                {
                    "id": 99,
                    "user": {"login": "github-actions[bot]"},
                    "body": json.dumps(ack),
                    "created_at": "2026-09-17T20:00:01Z",
                    "html_url": "ack",
                },
            ]
        raise AssertionError(path)

    monkeypatch.setattr(core, "request_json", request)
    monkeypatch.setattr(
        "hunter_reviewer_collector.load_exhaustion",
        lambda *_a, **_k: (_ for _ in ()).throw(ValueError("unverified collector")),
    )

    state, message = core.verify_pre_ready_hostile_review("repo", "token", HEAD, PR_NUMBER)
    assert state == "failure"
    assert "MISSING_REVIEW_AUTHORITY" in message


def test_trusted_collector_trigger_rejects_unrelated_actions_bot_run(monkeypatch):
    trigger = {"collector_run_id": 123, "collector_run_attempt": 1}
    monkeypatch.setattr(
        core,
        "request_json",
        lambda *_a, **_k: (
            {"default_branch": "main"}
            if _a[3] == ""
            else {
                "id": 123,
                "run_attempt": 1,
                "head_branch": "feature",
                "head_sha": HEAD,
                "path": "other.yml",
                "event": "pull_request_target",
                "status": "completed",
                "conclusion": "success",
            }
        ),
    )
    assert not core.trusted_collector_run("repo", "token", trigger)


def test_merge_readiness_waits_while_bounded_review_opportunity_is_live() -> None:
    observation = readiness.StaticReadinessObservation(
        review_authority=("pending", "WAITING_FOR_REVIEWER: bounded exact-head opportunity is live"),
        candidate_admission=("success", "deterministic candidate admission verified"),
        check_runs=(
            {"name": "Quality Gates", "status": "completed", "conclusion": "success"},
            {"name": "dependency-review", "status": "completed", "conclusion": "success"},
            {"name": "CodeQL", "status": "completed", "conclusion": "success"},
        ),
        knowledge_receipt=("success", ""),
    )
    assert readiness.evaluate(observation).state == "success"


def test_merge_readiness_external_reviewer_unavailability_does_not_block_verified_head() -> None:
    observation = readiness.StaticReadinessObservation(
        review_authority=("success", "REVIEWER_UNAVAILABLE: bounded exact-head opportunity ended without review"),
        candidate_admission=("success", "deterministic candidate admission verified"),
        check_runs=(
            {"name": "Quality Gates", "status": "completed", "conclusion": "success"},
            {"name": "dependency-review", "status": "completed", "conclusion": "success"},
            {"name": "CodeQL", "status": "completed", "conclusion": "success"},
        ),
        knowledge_receipt=("success", ""),
    )
    assert readiness.evaluate(observation).state == "success"


def test_merge_readiness_existing_blocking_review_finding_still_blocks_without_provider_authority() -> None:
    observation = readiness.StaticReadinessObservation(
        changes_requested=("authenticated-reviewer",),
        review_authority=("pending", "WAITING_FOR_REVIEWER"),
    )
    decision = readiness.evaluate(observation)
    assert decision.state == "failure"
    assert "Changes requested" in decision.description


def test_agent_judgement_path_cannot_escape_checkout(tmp_path, monkeypatch):
    import hunter_pre_ready_review as review

    checkout = tmp_path / "checkout"
    checkout.mkdir()
    inside = checkout / "judgement.json"
    inside.write_text("{}")
    outside = tmp_path / "secret.json"
    outside.write_text("{}")
    monkeypatch.chdir(checkout)
    assert review._trusted_judgement_path(str(inside)) == inside
    with pytest.raises(ValueError, match="authorized checkout"):
        review._trusted_judgement_path(str(outside))
    (checkout / "symlink.json").symlink_to(outside)
    with pytest.raises(ValueError, match="authorized checkout"):
        review._trusted_judgement_path("symlink.json")


def test_writer_finalizer_idempotent_and_content_bound(tmp_path, monkeypatch):
    """A writer must not rewrite unchanged evidence or accept a stale family scope."""
    from pathlib import Path

    changes = (_change("src/hunter/worker.py"),)
    monkeypatch.setattr(review, "local_changes", lambda *_args, **_kwargs: changes)
    monkeypatch.setattr(review, "load_families", lambda *_args, **_kwargs: ([], ""))
    monkeypatch.setattr(review, "applicable_family_ids", lambda *_args, **_kwargs: ())
    monkeypatch.setattr(review, "prepare_request", lambda **_kwargs: {"review_id": "id", "claims": {}})
    monkeypatch.setattr(review, "verify_review_request", lambda *_args, **_kwargs: review.ReviewVerdict("valid", "ok"))
    kwargs = dict(
        issue="532",
        base=BASE,
        head=HEAD,
        base_ref="main",
        cwd=tmp_path,
        issue_criteria=(),
        judgement={"defect_families": []},
    )
    assert review.finalize_writer_review_request(**kwargs)
    assert not review.finalize_writer_review_request(**kwargs)
    kwargs["judgement"] = {"defect_families": [{"family": "unexpected"}]}
    with pytest.raises(ValueError, match="applicable defect families"):
        review.finalize_writer_review_request(**kwargs)
    assert (Path(tmp_path) / review.REVIEW_RELATIVE_PATH).is_file()


def test_writer_finalizer_rejects_unverified_issue_criteria(tmp_path):
    with pytest.raises(ValueError, match="verified Issue criteria"):
        review.finalize_writer_review_request(
            issue="532",
            base=BASE,
            head=HEAD,
            base_ref="main",
            cwd=tmp_path,
            issue_criteria=("Required acceptance criterion",),
            judgement={"acceptance_criteria": [], "defect_families": []},
        )


def test_writer_finalizer_rejects_symlink_destination(tmp_path, monkeypatch):
    outside = tmp_path / "outside.json"
    outside.write_text("unchanged")
    path = tmp_path / review.REVIEW_RELATIVE_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    path.symlink_to(outside)
    monkeypatch.setattr(review, "local_changes", lambda *_args, **_kwargs: ())
    monkeypatch.setattr(review, "load_families", lambda *_args, **_kwargs: ([], ""))
    monkeypatch.setattr(review, "applicable_family_ids", lambda *_args, **_kwargs: ())
    monkeypatch.setattr(review, "prepare_request", lambda **_kwargs: {"review_id": "id"})
    monkeypatch.setattr(review, "verify_review_request", lambda *_args, **_kwargs: review.ReviewVerdict("valid", "ok"))
    with pytest.raises(ValueError, match="symlink"):
        review.finalize_writer_review_request(
            issue="532",
            base=BASE,
            head=HEAD,
            base_ref="main",
            cwd=tmp_path,
            issue_criteria=(),
            judgement={"defect_families": []},
        )
    assert outside.read_text() == "unchanged"
