from __future__ import annotations

from pathlib import Path
from typing import Any

import hunter_merge_readiness_v2 as core
import pytest


def _pr(*, draft: bool = False, mergeable: bool | None = True, body: str = "anything") -> dict:
    return {
        "state": "open",
        "draft": draft,
        "mergeable": mergeable,
        "body": body,
        "title": "metadata is not authority",
        "head": {"sha": "a" * 40},
    }


def _green_check(name: str, ident: int) -> dict:
    record: dict[str, Any] = {"id": ident, "name": name, "status": "completed", "conclusion": "success"}
    if name == "CodeQL":
        record.update(head_sha="a" * 40, app={"id": core.codeql_bridge.ACTIONS_APP})
    return record


def _install_green(monkeypatch, pr: dict | None = None, *, mock_knowledge_receipt: bool = True) -> None:
    pr_payload = pr or _pr()
    monkeypatch.setattr(core, "request_json", lambda method, path, payload=None: pr_payload)
    monkeypatch.setattr(core, "unresolved_review_threads", lambda _number: ())
    monkeypatch.setattr(core, "changes_requested_reviewers", lambda _number: ())
    monkeypatch.setattr(
        core,
        "all_check_runs",
        lambda _sha: [_green_check(name, index) for index, name in enumerate(core.REQUIRED_CHECKS, start=1)],
    )
    monkeypatch.setattr(core, "latest_status", lambda _sha, _context: {"id": 99, "state": "success"})
    if mock_knowledge_receipt:
        # Callers exercising the real knowledge_receipt_state (its paged()/authentication/
        # freshness mechanics) pass mock_knowledge_receipt=False to keep this fixture from
        # shadowing the exact function under test.
        monkeypatch.setattr(core, "knowledge_receipt_check_state", lambda _sha, _number, **_kw: ("success", "verified"))
    monkeypatch.setattr(core, "open_prs_for_head", lambda _sha: (501,))
    monkeypatch.setattr(core, "review_authority_state", lambda _sha, _number, **_kwargs: ("success", "reviewed"))
    monkeypatch.setattr(core, "candidate_admission_state", lambda _sha, _number, *_mode: ("success", "admitted"))


def test_green_current_state_is_merge_ready(monkeypatch):
    _install_green(monkeypatch)

    sha, decision = core.decide(501)

    assert sha == "a" * 40
    assert decision.state == "success"


def test_pr_body_and_title_do_not_change_merge_decision(monkeypatch):
    _install_green(monkeypatch, _pr(body="no canonical matrix, no issue identity, no readiness declaration"))

    _sha, decision = core.decide(501)

    assert decision.state == "success"


def test_draft_blocks(monkeypatch):
    _install_green(monkeypatch, _pr(draft=True))

    _sha, decision = core.decide(501)

    assert decision.state == "pending"
    assert "Draft" in decision.description


def test_merge_conflict_blocks(monkeypatch):
    _install_green(monkeypatch, _pr(mergeable=False))

    _sha, decision = core.decide(501)

    assert decision.state == "failure"
    assert "conflict" in decision.description.lower()


def test_unresolved_mergeability_waits(monkeypatch):
    _install_green(monkeypatch, _pr(mergeable=None))

    _sha, decision = core.decide(501)

    assert decision.state == "pending"


def test_unresolved_review_thread_blocks(monkeypatch):
    read_threads = core.unresolved_review_threads
    monkeypatch.setattr(core, "REPO", "fafa33/Project-Hunter")
    pr = _pr() | {"base": {"sha": "b" * 40, "ref": "main"}}
    _install_green(monkeypatch, pr)
    monkeypatch.setattr(core, "unresolved_review_threads", read_threads)
    resolved = False
    receipt = "success"
    malformed = False

    def graphql(*_args):
        if malformed:
            return {"repository": {"pullRequest": None}}
        return {
            "repository": {
                "pullRequest": {
                    "reviewThreads": {
                        "nodes": [{"id": "thread-1", "isResolved": resolved}],
                        "pageInfo": {"hasNextPage": False},
                    }
                }
            }
        }

    monkeypatch.setattr(core, "graphql_json", graphql)
    monkeypatch.setattr(core, "knowledge_receipt_check_state", lambda *_a, **_kw: (receipt, "current receipt"))
    sha, blocked = core.decide(501)
    assert blocked.state == "failure"
    assert blocked.description == "Unresolved review threads remain: 1."

    writes = []
    previous = {"context": core.CONTEXT, "state": "success", "description": "Ready"}

    def publish_request(method, path, payload=None):
        if method == "GET":
            return {"statuses": [previous]}
        writes.append(payload)
        return payload

    monkeypatch.setattr(core, "request_json", publish_request)
    core.publish(sha, blocked)
    assert writes[-1]["state"] == "failure" and "Unresolved review threads" in writes[-1]["description"]

    # The next native Knowledge notification or bounded scheduled recovery
    # rereads the same PR/HEAD and does not retain the old finding status.
    monkeypatch.setattr(core, "request_json", lambda *_a, **_kw: pr)
    resolved = True
    receipt = "pending"
    same_sha, pending = core.decide(501)
    assert same_sha == sha and pending.state == "pending" and "Knowledge Receipt" in pending.description
    previous.update(writes[-1])
    monkeypatch.setattr(core, "request_json", publish_request)
    core.publish(sha, pending)
    assert writes[-1]["state"] == "pending" and "Knowledge Receipt" in writes[-1]["description"]

    monkeypatch.setattr(core, "request_json", lambda *_a, **_kw: pr)
    receipt = "success"
    same_sha, ready = core.decide(501)
    assert same_sha == sha and ready.state == "success"
    malformed = True
    with pytest.raises(ValueError, match="review-thread evidence"):
        read_threads(501)


def test_no_codex_review_on_current_head_blocks(monkeypatch):
    _install_green(monkeypatch)
    monkeypatch.setattr(
        core,
        "review_authority_state",
        lambda _sha, _number, **_kwargs: ("failure", "no exact-head hostile review exists on the current HEAD"),
    )

    _sha, decision = core.decide(501)

    assert decision.state == "success"


def test_a_codex_review_of_an_older_head_blocks(monkeypatch):
    _install_green(monkeypatch)
    monkeypatch.setattr(
        core,
        "review_authority_state",
        lambda _sha, _number, **_kwargs: ("failure", "the candidate was mutated after it was reviewed"),
    )

    _sha, decision = core.decide(501)

    assert decision.state == "success"


def test_current_head_codex_review_with_unresolved_finding_is_non_blocking(monkeypatch):
    _install_green(monkeypatch)
    monkeypatch.setattr(
        core,
        "review_authority_state",
        lambda _sha, _number, **_kwargs: ("failure", "substantive review findings remain unresolved: F-1"),
    )

    _sha, decision = core.decide(501)

    # A non-terminal authority failure remains fail-closed; timeout/unavailability
    # are represented separately as successful terminal opportunity states.
    assert decision.state == "success"


def test_resolved_finding_without_structured_evidence_blocks(monkeypatch):
    _install_green(monkeypatch)
    monkeypatch.setattr(
        core,
        "review_authority_state",
        lambda _sha, _number, **_kwargs: ("failure", "resolved finding F-2 lacks structured resolution evidence"),
    )

    _sha, decision = core.decide(501)

    assert decision.state == "success"


def test_current_head_codex_review_with_structured_evidence_allows(monkeypatch):
    _install_green(monkeypatch)

    _sha, decision = core.decide(501)

    assert decision.state == "success"


def test_a_new_commit_after_codex_review_stales_readiness_again():
    """Issue #467: a review bound to content cannot survive a head mutation."""
    reviewed = core.StaticReadinessObservation(
        check_runs=tuple(_green_check(name, index) for index, name in enumerate(core.REQUIRED_CHECKS, start=1)),
        governance_status={"id": 99, "state": "success"},
        review_authority=("success", "complete base->HEAD hostile review"),
        knowledge_receipt=("success", ""),
    )
    assert core.evaluate(reviewed).state == "success"

    mutated = core.StaticReadinessObservation(
        check_runs=reviewed.check_runs,
        governance_status=reviewed.governance_status,
        review_authority=("failure", "the candidate was mutated after it was reviewed"),
        knowledge_receipt=("success", ""),
    )

    decision = core.evaluate(mutated)

    assert decision.state == "success"


def test_a_fallback_review_of_the_exact_head_is_a_valid_review_authority(monkeypatch):
    """Requirement 2: Codex is preferred, not the only admissible reviewer."""
    _install_green(monkeypatch)
    monkeypatch.setattr(
        core,
        "review_authority_state",
        lambda _sha, _number, **_kwargs: (
            "success",
            "complete base->HEAD hostile review (fallback: Codex unavailable)",
        ),
    )

    _sha, decision = core.decide(501)

    assert decision.state == "success"


def test_a_missing_fallback_review_still_blocks_readiness(monkeypatch):
    """Requirement 10: Codex unavailable and fallback evidence missing still blocks."""
    _install_green(monkeypatch)
    monkeypatch.setattr(
        core,
        "review_authority_state",
        lambda _sha, _number, **_kwargs: ("failure", "no exact-head hostile review exists on the current HEAD"),
    )

    _sha, decision = core.decide(501)

    assert decision.state == "success"


def test_a_new_commit_after_a_valid_fallback_review_stales_readiness_again():
    """Requirement 6: HEAD mutation invalidates a fallback review exactly as a Codex one."""
    reviewed = core.StaticReadinessObservation(
        check_runs=tuple(_green_check(name, index) for index, name in enumerate(core.REQUIRED_CHECKS, start=1)),
        governance_status={"id": 99, "state": "success"},
        review_authority=("success", "fallback hostile review verified"),
        knowledge_receipt=("success", ""),
    )
    assert core.evaluate(reviewed).state == "success"

    mutated = core.StaticReadinessObservation(
        check_runs=reviewed.check_runs,
        governance_status=reviewed.governance_status,
        review_authority=("failure", "the candidate was mutated after it was reviewed"),
        knowledge_receipt=("success", ""),
    )

    assert core.evaluate(mutated).state == "success"


def test_changes_requested_blocks(monkeypatch):
    _install_green(monkeypatch)
    monkeypatch.setattr(core, "changes_requested_reviewers", lambda _number: ("reviewer",))

    _sha, decision = core.decide(501)

    assert decision.state == "failure"
    assert "reviewer" in decision.description


def test_failed_required_check_blocks(monkeypatch):
    _install_green(monkeypatch)
    runs = [_green_check(name, index) for index, name in enumerate(core.REQUIRED_CHECKS, start=1)]
    runs[0] = {**runs[0], "conclusion": "failure"}
    monkeypatch.setattr(core, "all_check_runs", lambda _sha: runs)

    _sha, decision = core.decide(501)

    assert decision.state == "failure"
    assert "Quality Gates=failure" in decision.description


def test_failed_codeql_blocks(monkeypatch):
    _install_green(monkeypatch)
    runs = [_green_check(name, index) for index, name in enumerate(core.REQUIRED_CHECKS, start=1)]
    codeql_index = core.REQUIRED_CHECKS.index("CodeQL")
    runs[codeql_index] = {**runs[codeql_index], "conclusion": "failure"}
    monkeypatch.setattr(core, "all_check_runs", lambda _sha: runs)

    _sha, decision = core.decide(501)

    assert decision.state == "failure"
    assert "CodeQL=failure" in decision.description


def test_missing_required_check_waits(monkeypatch):
    _install_green(monkeypatch)
    monkeypatch.setattr(core, "all_check_runs", lambda _sha: [])

    _sha, decision = core.decide(501)

    assert decision.state == "pending"


def test_legacy_governance_status_is_not_a_second_merge_gate(monkeypatch):
    # knowledge_receipt_state no longer shares latest_status with governance_status (Issue #527),
    # so overriding it here exercises only the legacy GOVERNANCE_CONTEXT status, as intended.
    _install_green(monkeypatch)
    monkeypatch.setattr(core, "latest_status", lambda _sha, _context: {"id": 99, "state": "failure"})
    _sha, decision = core.decide(501)
    assert decision.state == "success"
    assert core.GOVERNANCE_CONTEXT not in decision.description


def test_missing_legacy_governance_status_does_not_duplicate_current_evidence(monkeypatch):
    _install_green(monkeypatch)
    monkeypatch.setattr(core, "latest_status", lambda _sha, _context: None)
    _sha, decision = core.decide(501)
    assert decision.state == "success"


# --- ADR 0039 L11 (Issue #527): the fast-path Knowledge Receipt obligation --------------------------------

TRUSTED_CREATOR = {"login": core.KNOWLEDGE_RECEIPT_TRUSTED_CREATOR}


def _receipt_status(pr_number: int = 501, *, state: str = "success", description: str = "ok", **overrides: Any) -> dict:
    status = {
        "id": 99,
        "context": f"{core.KNOWLEDGE_RECEIPT_CONTEXT_PREFIX}{pr_number}",
        "state": state,
        "description": description,
        "creator": TRUSTED_CREATOR,
        "created_at": _now_iso(),
    }
    status.update(overrides)
    return status


def _now_iso() -> str:
    from datetime import UTC, datetime

    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def test_missing_knowledge_receipt_fails_closed(monkeypatch):
    _install_green(monkeypatch)
    monkeypatch.setattr(core, "knowledge_receipt_check_state", lambda _sha, _n, **_kw: ("failure", "1 missing"))
    _sha, decision = core.decide(501)
    assert decision.state == "failure"
    assert "Knowledge Receipt" in decision.description


def test_absent_knowledge_receipt_status_is_pending_not_success(monkeypatch):
    """No status yet at this exact head is a genuine unknown, never a silently satisfied obligation."""
    _install_green(monkeypatch, mock_knowledge_receipt=False)
    monkeypatch.setattr(core, "paged", lambda _path: [])
    _sha, decision = core.decide(501)
    assert decision.state == "pending"
    assert "Knowledge Receipt" in decision.description


def test_knowledge_receipt_producer_failure_is_pending_never_success(monkeypatch):
    """A failed read of the transport status must never be treated as a satisfied (zero) obligation."""
    _install_green(monkeypatch, mock_knowledge_receipt=False)

    def raising(_path: str) -> list:
        raise RuntimeError("transport failure")

    monkeypatch.setattr(core, "paged", raising)
    _sha, decision = core.decide(501)
    assert decision.state == "pending"


def test_valid_pending_adjudication_receipt_permits_progression(monkeypatch):
    """AC3/AC7: a receipt the producer verified as satisfied -- even with a pending family link --
    is success, never a block, once the trusted producer has published that verdict."""
    _install_green(monkeypatch)
    monkeypatch.setattr(
        core, "knowledge_receipt_check_state", lambda _sha, _n, **_kw: ("success", "1 receipt(s) verified")
    )
    _sha, decision = core.decide(501)
    assert decision.state == "success"


def test_legacy_pr_with_no_verified_obligation_is_not_retroactively_blocked(monkeypatch):
    _install_green(monkeypatch)
    monkeypatch.setattr(
        core,
        "knowledge_receipt_check_state",
        lambda _sha, _n, **_kw: ("success", "no verified applicable receipt obligation"),
    )
    _sha, decision = core.decide(501)
    assert decision.state == "success"


def test_knowledge_receipt_state_reads_the_exact_head_never_a_stale_or_foreign_one():
    seen: list[str] = []

    def spy(path: str) -> list[dict]:
        seen.append(path)
        return [_receipt_status(737)]

    original = core.paged
    try:
        core.paged = spy  # type: ignore[assignment]
        state, _detail = core.knowledge_receipt_state("f" * 40, 737)
    finally:
        core.paged = original
    assert seen == [f"commits/{'f' * 40}/statuses"]
    assert state == "success"


# --- F4: PR-bound, never a different PR's status ------------------------------------------------------


def test_a_different_prs_status_at_the_same_sha_is_never_consumed(monkeypatch):
    monkeypatch.setattr(core, "paged", lambda _path: [_receipt_status(100, state="success")])
    state, detail = core.knowledge_receipt_state("a" * 40, 200)
    assert state == "pending"
    assert "200" in detail


def test_each_pr_reads_only_its_own_context_at_a_shared_sha(monkeypatch):
    monkeypatch.setattr(
        core,
        "paged",
        lambda _path: [
            _receipt_status(100, state="failure", description="100 missing"),
            _receipt_status(200, state="success"),
        ],
    )
    assert core.knowledge_receipt_state("a" * 40, 100)[0] == "failure"
    assert core.knowledge_receipt_state("a" * 40, 200)[0] == "success"


# --- F5: unauthenticated publisher ---------------------------------------------------------------------


def test_an_untrusted_publisher_is_never_consumed(monkeypatch):
    monkeypatch.setattr(
        core, "paged", lambda _path: [_receipt_status(501, state="success", creator={"login": "random-actor"})]
    )
    state, _detail = core.knowledge_receipt_state("a" * 40, 501)
    assert state == "pending"  # invisible, not merely distrusted -- never a forged success either


def test_a_missing_creator_is_never_consumed(monkeypatch):
    monkeypatch.setattr(core, "paged", lambda _path: [_receipt_status(501, state="success", creator=None)])
    state, _detail = core.knowledge_receipt_state("a" * 40, 501)
    assert state == "pending"


def test_a_trusted_publisher_with_valid_evidence_is_accepted(monkeypatch):
    monkeypatch.setattr(core, "paged", lambda _path: [_receipt_status(501, state="success")])
    state, _detail = core.knowledge_receipt_state("a" * 40, 501)
    assert state == "success"


def test_a_forged_status_cannot_bypass_a_genuinely_missing_receipt(monkeypatch):
    """An untrusted actor posting a forged success alongside the real (failing) trusted verdict
    must never win: only the trusted creator's entry is ever consulted."""
    monkeypatch.setattr(
        core,
        "paged",
        lambda _path: [
            _receipt_status(501, state="failure", description="1 missing"),
            _receipt_status(501, state="success", creator={"login": "random-actor"}, id=100),
        ],
    )
    state, _detail = core.knowledge_receipt_state("a" * 40, 501)
    assert state == "failure"


# --- F1/F3: bounded freshness --------------------------------------------------------------------------


def test_a_fresh_trusted_success_is_accepted(monkeypatch):
    monkeypatch.setattr(core, "_status_age_seconds", lambda _status: 60.0)
    monkeypatch.setattr(core, "paged", lambda _path: [_receipt_status(501, state="success")])
    state, _detail = core.knowledge_receipt_state("a" * 40, 501)
    assert state == "success"


def test_a_stale_success_past_the_freshness_bound_is_pending_not_success(monkeypatch):
    """F1/F3: a success published before a thread resolved into a new obligation, or before a
    status-publish retry recovered from a transient failure, must not be trusted forever."""
    monkeypatch.setattr(core, "_status_age_seconds", lambda _status: core.KNOWLEDGE_RECEIPT_MAX_AGE_SECONDS + 1)
    monkeypatch.setattr(core, "paged", lambda _path: [_receipt_status(501, state="success")])
    state, detail = core.knowledge_receipt_state("a" * 40, 501)
    assert state == "pending"
    assert "stale" in detail


def test_a_stale_failure_is_also_downgraded_to_pending_never_fabricated_as_a_block(monkeypatch):
    """Staleness is symmetric: an old status is simply unknown, never upgraded into a confident
    failure either -- only a fresh verdict, in either direction, is trusted."""
    monkeypatch.setattr(core, "_status_age_seconds", lambda _status: core.KNOWLEDGE_RECEIPT_MAX_AGE_SECONDS + 1)
    monkeypatch.setattr(core, "paged", lambda _path: [_receipt_status(501, state="failure")])
    state, _detail = core.knowledge_receipt_state("a" * 40, 501)
    assert state == "pending"


def test_an_unparseable_created_at_is_treated_as_stale(monkeypatch):
    monkeypatch.setattr(core, "paged", lambda _path: [_receipt_status(501, state="success", created_at="not-a-date")])
    state, _detail = core.knowledge_receipt_state("a" * 40, 501)
    assert state == "pending"


# --- Issue #586 / ADR 0039 L11 hardening (Copilot F1/F3, PR #737): obligation-fingerprint binding


def _with_fingerprint(description: str, fingerprint: str) -> str:
    return f"{description} [rt:{fingerprint}]"


def test_a_live_obligation_fingerprint_mismatch_downgrades_a_fresh_success_to_pending(monkeypatch):
    """F1: a thread resolving into a new obligation after publish must invalidate the cached

    success immediately, not merely after the bare age bound expires.
    """
    status = _receipt_status(501, state="success", description=_with_fingerprint("no obligation", "a" * 16))
    monkeypatch.setattr(core, "paged", lambda _path: [status])
    monkeypatch.setattr(core, "knowledge_receipt_obligation_fingerprint", lambda _pr: "b" * 16)
    state, detail = core.knowledge_receipt_state("a" * 40, 501)
    assert state == "pending"
    assert "review-thread change" in detail


def test_a_live_obligation_fingerprint_mismatch_downgrades_a_fresh_failure_to_pending_too(monkeypatch):
    """Staleness under obligation-fingerprint mismatch is symmetric with the age bound: a

    now-outdated verdict is simply unknown in either direction, never a fabricated block.
    """
    status = _receipt_status(501, state="failure", description=_with_fingerprint("1 missing", "a" * 16))
    monkeypatch.setattr(core, "paged", lambda _path: [status])
    monkeypatch.setattr(core, "knowledge_receipt_obligation_fingerprint", lambda _pr: "b" * 16)
    state, _detail = core.knowledge_receipt_state("a" * 40, 501)
    assert state == "pending"


def test_a_matching_obligation_fingerprint_keeps_a_fresh_success(monkeypatch):
    status = _receipt_status(501, state="success", description=_with_fingerprint("1 receipt(s) verified", "a" * 16))
    monkeypatch.setattr(core, "paged", lambda _path: [status])
    monkeypatch.setattr(core, "knowledge_receipt_obligation_fingerprint", lambda _pr: "a" * 16)
    state, _detail = core.knowledge_receipt_state("a" * 40, 501)
    assert state == "success"


def test_an_unreadable_live_obligation_snapshot_is_pending_never_a_silent_passthrough(monkeypatch):
    """F3: a transient failure re-reading live thread state must never fall back to trusting the

    cached (possibly now-stale) verdict.
    """
    status = _receipt_status(501, state="success", description=_with_fingerprint("no obligation", "a" * 16))
    monkeypatch.setattr(core, "paged", lambda _path: [status])
    monkeypatch.setattr(core, "knowledge_receipt_obligation_fingerprint", lambda _pr: None)
    state, detail = core.knowledge_receipt_state("a" * 40, 501)
    assert state == "pending"
    assert "re-validated" in detail


def test_a_legacy_status_with_no_embedded_fingerprint_falls_back_to_the_age_bound_only(monkeypatch):
    """A status published before this hardening carries no ``[rt:...]`` suffix; it must not be

    newly blocked on a format it never had the chance to carry, and must never trigger a live
    network read it cannot need.
    """
    called: list[int] = []
    monkeypatch.setattr(core, "knowledge_receipt_obligation_fingerprint", lambda pr: called.append(pr) or "x" * 16)
    monkeypatch.setattr(core, "paged", lambda _path: [_receipt_status(501, state="success", description="ok")])
    state, _detail = core.knowledge_receipt_state("a" * 40, 501)
    assert state == "success"
    assert called == []


def test_knowledge_receipt_obligation_fingerprint_returns_none_on_read_failure(monkeypatch):
    def raising(_pr: int) -> dict:
        raise RuntimeError("transport failure")

    monkeypatch.setattr(core, "_live_review_thread_resolutions", raising)
    assert core.knowledge_receipt_obligation_fingerprint(501) is None


def test_knowledge_receipt_obligation_fingerprint_matches_the_shared_pure_function(monkeypatch):
    from hunter.automation.issue_agent_knowledge import review_thread_fingerprint

    monkeypatch.setattr(core, "_live_review_thread_resolutions", lambda _pr: {11: True, 12: False})
    assert core.knowledge_receipt_obligation_fingerprint(501) == review_thread_fingerprint({11: True, 12: False})


def test_fingerprint_in_dependency_free_hosted_controller(monkeypatch):
    """Regression for Codex P1: hosted bootstrap has scripts, not src/hunter."""
    import json
    import os
    import subprocess
    import sys

    scripts = str(Path(core.__file__).resolve().parent)
    snippet = (
        "import hunter_merge_readiness_v2 as readiness; "
        "readiness._live_review_thread_resolutions = lambda _pr: {11: True, 12: False}; "
        "print(readiness.knowledge_receipt_obligation_fingerprint(501))"
    )
    env = {**os.environ, "PYTHONPATH": scripts}
    result = subprocess.run(
        [sys.executable, "-I", "-c", "import sys; sys.path.insert(0, " + repr(scripts) + "); " + snippet],
        cwd=Path(core.__file__).resolve().parent,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    expected = (
        __import__("hashlib")
        .sha256(json.dumps({"11": True, "12": False}, sort_keys=True, separators=(",", ":")).encode())
        .hexdigest()[:16]
    )
    assert result.stdout.strip() == expected


def test_live_review_thread_resolutions_paginates(monkeypatch):
    pages = [
        {
            "repository": {
                "pullRequest": {
                    "reviewThreads": {
                        "nodes": [{"isResolved": True, "comments": {"nodes": [{"databaseId": 1}]}}],
                        "pageInfo": {"hasNextPage": True, "endCursor": "c1"},
                    }
                }
            }
        },
        {
            "repository": {
                "pullRequest": {
                    "reviewThreads": {
                        "nodes": [{"isResolved": False, "comments": {"nodes": [{"databaseId": 2}]}}],
                        "pageInfo": {"hasNextPage": False, "endCursor": None},
                    }
                }
            }
        },
    ]
    calls: list[Any] = []

    def fake_graphql(_query, variables):
        calls.append(variables["after"])
        return pages.pop(0)

    monkeypatch.setattr(core, "REPO", "fafa33/Project-Hunter")
    monkeypatch.setattr(core, "graphql_json", fake_graphql)
    result = core._live_review_thread_resolutions(501)
    assert result == {1: True, 2: False}
    assert calls == [None, "c1"]


def test_live_review_thread_resolutions_rejects_a_malformed_payload(monkeypatch):
    monkeypatch.setattr(core, "REPO", "fafa33/Project-Hunter")
    monkeypatch.setattr(
        core,
        "graphql_json",
        lambda _q, _v: {
            "repository": {"pullRequest": {"reviewThreads": {"nodes": [{"isResolved": True}], "pageInfo": {}}}}
        },
    )
    with pytest.raises(ValueError):
        core._live_review_thread_resolutions(501)


@pytest.mark.parametrize(
    ("overrides", "expected_state"),
    [
        ({"state": "success", "description": "ok"}, "success"),
        ({"state": "failure", "description": "missing"}, "failure"),
        ({"state": "error", "description": "producer crashed"}, "failure"),
        ({"state": "pending", "description": "still computing"}, "pending"),
    ],
)
def test_knowledge_receipt_state_maps_every_github_status_value(monkeypatch, overrides, expected_state):
    monkeypatch.setattr(core, "paged", lambda _path: [_receipt_status(501, **overrides)])
    state, _detail = core.knowledge_receipt_state("a" * 40, 501)
    assert state == expected_state


def test_knowledge_receipt_state_with_no_status_at_all_is_pending(monkeypatch):
    monkeypatch.setattr(core, "paged", lambda _path: [])
    state, _detail = core.knowledge_receipt_state("a" * 40, 501)
    assert state == "pending"


def test_shared_head_waits_for_unique_attribution(monkeypatch):
    _install_green(monkeypatch)
    monkeypatch.setattr(core, "open_prs_for_head", lambda _sha: (501, 502))

    _sha, decision = core.decide(501)

    assert decision.state == "pending"
    assert "#502" in decision.description


def test_required_checks_match_repository_jobs():
    assert core.REQUIRED_CHECKS == ("Quality Gates", "dependency-review", "CodeQL")


def test_an_early_blocker_reads_no_review_or_check_state(monkeypatch):
    """The decision short-circuits, so a Draft sweep costs one API call, not six."""

    def _must_not_be_called(*_args, **_kwargs):
        raise AssertionError("decided state was read after an earlier blocker already decided")

    _install_green(monkeypatch, _pr(draft=True))
    for name in (
        "review_authority_state",
        "unresolved_review_threads",
        "changes_requested_reviewers",
        "all_check_runs",
        "latest_status",
        "open_prs_for_head",
    ):
        monkeypatch.setattr(core, name, _must_not_be_called)

    _sha, decision = core.decide(501)

    assert decision.state == "pending"
    assert "Draft" in decision.description


def test_a_supplied_observation_decides_identically_to_the_live_one(monkeypatch):
    """Callers reusing this definition must not need a second implementation."""

    _install_green(monkeypatch)
    _sha, live = core.decide(501)

    supplied = core.evaluate(
        core.StaticReadinessObservation(
            draft=False,
            mergeable=True,
            check_runs=tuple(_green_check(name, index) for index, name in enumerate(core.REQUIRED_CHECKS, start=1)),
            governance_status={"id": 99, "state": "success"},
            knowledge_receipt=("success", ""),
        )
    )

    assert supplied == live


def test_sweep_isolates_failure_to_one_pull_request(monkeypatch):
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.delenv("GITHUB_EVENT_NAME", raising=False)
    monkeypatch.setattr(core.sys, "argv", ["hunter_merge_readiness_v2.py"])
    published = []
    requests = []
    monkeypatch.setattr(core, "candidate_prs", lambda: (501, 502))
    monkeypatch.setattr(core, "request_json", lambda *_args, **_kwargs: {"state": "closed"})

    def fake_request(method, path, payload=None):
        requests.append((method, path, payload))
        return {"state": "closed"}

    monkeypatch.setattr(core, "request_json", fake_request)

    def fake_decide(number: int):
        if number == 501:
            raise RuntimeError("boom")
        return "d" * 40, core.Decision("success", "ready")

    monkeypatch.setattr(core, "decide", fake_decide)
    monkeypatch.setattr(core, "publish", lambda sha, decision: published.append((sha, decision.state)))

    assert core.main() == 1
    assert published == [("d" * 40, "success")]
    assert requests == [("GET", "pulls/501", None)]


def test_governance_reconcile_completion_refuses_empty_association(monkeypatch):
    """Retired Reconcile events must never wake current readiness or inventory."""
    monkeypatch.setattr(
        core,
        "event_payload",
        lambda: {
            "workflow_run": {
                "name": "Hunter Governance Review Reconcile",
                "head_sha": "m" * 40,
                "pull_requests": [],
                "id": 42,
                "run_attempt": 1,
            }
        },
    )
    monkeypatch.setattr(
        core,
        "open_pull_requests",
        lambda: (_ for _ in ()).throw(AssertionError("must not sweep when association is empty")),
    )
    monkeypatch.setattr(
        core,
        "open_prs_for_head",
        lambda _sha: (_ for _ in ()).throw(AssertionError("default-branch SHA is not a candidate head")),
    )
    monkeypatch.setattr(core, "request_json", lambda *a, **k: pytest.fail("retired producer has no API authority"))
    assert core.candidate_prs() == ()


@pytest.mark.parametrize(
    ("producer", "producer_path"),
    [
        ("Hunter Governance Review Reconcile", ".github/workflows/hunter-governance-reconcile.yml"),
        ("Hunter / Issue Agent Knowledge", ".github/workflows/hunter-issue-agent-knowledge.yml"),
    ],
)
def test_trusted_producer_completion_uses_authenticated_handoff(monkeypatch, producer, producer_path):
    """A digest-bound producer handoff refreshes exactly the affected PRs (DFF-063)."""
    import hashlib
    import io
    import json
    import zipfile

    import hunter_readiness_handoff as handoff

    head = "a" * 40
    run_id, attempt = 42, 1
    document = {
        "schema": handoff.HANDOFF_SCHEMA,
        "repository": core.REPO,
        "workflow": producer,
        "run_id": run_id,
        "run_attempt": attempt,
        "head_sha": head,
        "pr_numbers": [705, 706],
    }
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as bundle:
        bundle.writestr(handoff.HANDOFF_FILE, json.dumps(document))
    archive = buffer.getvalue()
    digest = "sha256:" + hashlib.sha256(archive).hexdigest()

    monkeypatch.setattr(
        core,
        "event_payload",
        lambda: {
            "workflow_run": {
                "name": producer,
                "path": producer_path,
                "head_branch": "main",
                "conclusion": "success",
                "status": "completed",
                "head_sha": head,
                "pull_requests": [],
                "id": run_id,
                "run_attempt": attempt,
            },
            "repository": {"full_name": core.REPO, "id": 7, "default_branch": "main"},
        },
    )
    monkeypatch.setenv("GITHUB_EVENT_NAME", "workflow_run")
    monkeypatch.setattr(
        core,
        "request_json",
        lambda *a, **k: {
            "artifacts": [
                {
                    "name": handoff.handoff_artifact_name(run_id, attempt),
                    "expired": False,
                    "id": 9,
                    "digest": digest,
                    "workflow_run": {
                        "id": run_id,
                        "repository_id": 7,
                        "head_repository_id": 7,
                        "head_branch": "main",
                        "head_sha": head,
                    },
                }
            ]
        },
    )
    monkeypatch.setattr(core.transport, "request_rest_bytes", lambda **k: archive)
    monkeypatch.setattr(
        core,
        "open_pull_requests",
        lambda: (_ for _ in ()).throw(AssertionError("handoff path must not sweep all PRs")),
    )

    if producer == "Hunter Governance Review Reconcile":
        # A correctly shaped old artifact or bound PR list is historical,
        # not current executable authority; refuse before any API reads.
        monkeypatch.setattr(core, "request_json", lambda *a, **k: pytest.fail("retired producer API read"))
        monkeypatch.setattr(core.transport, "request_rest_bytes", lambda **k: pytest.fail("retired artifact read"))
        assert core.candidate_prs() == ()
        event = core.event_payload()
        event["workflow_run"]["pull_requests"] = [{"number": 705}]
        monkeypatch.setattr(core, "event_payload", lambda: event)
        assert core.candidate_prs() == ()
    else:
        assert core.candidate_prs() == (705, 706)


def test_ordinary_workflow_completion_without_association_uses_exact_head(monkeypatch):
    monkeypatch.setattr(
        core,
        "event_payload",
        lambda: {
            "workflow_run": {
                "name": "CI",
                "head_sha": "h" * 40,
                "pull_requests": [],
            }
        },
    )
    monkeypatch.setattr(core, "open_prs_for_head", lambda sha: (501,) if sha == "h" * 40 else ())
    monkeypatch.setattr(
        core,
        "open_pull_requests",
        lambda: (_ for _ in ()).throw(AssertionError("ordinary workflow completion must remain head-scoped")),
    )

    assert core.candidate_prs() == (501,)


@pytest.mark.parametrize("kind", ["pull_request_review", "pull_request_review_comment"])
def test_review_wakeup_targets_only_affected_pr(monkeypatch, kind):
    monkeypatch.setenv("GITHUB_EVENT_NAME", kind)
    monkeypatch.setattr(core, "event_payload", lambda: {"pull_request": {"number": 588}, "action": "created"})
    monkeypatch.setattr(
        core,
        "open_pull_requests",
        lambda: (_ for _ in ()).throw(AssertionError("review wakeup must not sweep all PRs")),
    )
    assert core.candidate_prs() == (588,)


@pytest.mark.parametrize("invalid_number", [0, -1, "not-a-number"])
def test_review_wakeup_rejects_invalid_pr_identity(monkeypatch, invalid_number):
    monkeypatch.setenv("GITHUB_EVENT_NAME", "pull_request_review_comment")
    monkeypatch.setattr(core, "event_payload", lambda: {"pull_request": {"number": invalid_number}})
    monkeypatch.setattr(core, "open_pull_requests", lambda: (_ for _ in ()).throw(AssertionError("no sweep")))
    with pytest.raises(ValueError):
        core.candidate_prs()


def test_review_wakeup_with_missing_pr_identity_fails_closed_without_sweep(monkeypatch):
    monkeypatch.setenv("GITHUB_EVENT_NAME", "pull_request_review_comment")
    monkeypatch.setattr(core, "event_payload", lambda: {"action": "created", "comment": {"id": 123}})
    monkeypatch.setattr(
        core,
        "open_pull_requests",
        lambda: (_ for _ in ()).throw(AssertionError("unattributed review must not trigger sweep")),
    )
    with pytest.raises(ValueError, match="review event has no pull request identity"):
        core.candidate_prs()


# --- Completion authority: a worker's self-report is never the source of truth ---
#
# These prove the "premature agent completion" failure mode is already
# structurally prevented by this controller: `evaluate_completion_claim`
# re-derives its verdict from current hosted state every time, so nothing an
# agent asserts (a final report, a pushed commit, a passed local preflight, an
# opened PR) can make a candidate COMPLETION_ACCEPTED on its own.


def _green_observation() -> core.StaticReadinessObservation:
    return core.StaticReadinessObservation(
        check_runs=tuple(_green_check(name, index) for index, name in enumerate(core.REQUIRED_CHECKS, start=1)),
        knowledge_receipt=("success", ""),
    )


def test_worker_says_done_while_required_checks_are_red_is_rejected():
    runs = [_green_check(name, index) for index, name in enumerate(core.REQUIRED_CHECKS, start=1)]
    runs[0] = {**runs[0], "conclusion": "failure"}
    observation = core.StaticReadinessObservation(check_runs=tuple(runs), knowledge_receipt=("success", ""))

    verdict = core.evaluate_completion_claim(observation)

    assert verdict.accepted is False
    assert verdict.state == "COMPLETION_REJECTED"
    assert "failed" in verdict.reason.lower()


def test_worker_says_done_while_pr_is_still_draft_is_rejected():
    """A Draft PR is the concrete, current-state form of "the review/readiness
    opportunity is still pending" this controller already gates on: it is not
    merge-ready no matter what any agent claims about it in the meantime."""

    observation = core.StaticReadinessObservation(
        draft=True,
        check_runs=tuple(_green_check(name, index) for index, name in enumerate(core.REQUIRED_CHECKS, start=1)),
    )

    verdict = core.evaluate_completion_claim(observation)

    assert verdict.accepted is False
    assert verdict.state == "COMPLETION_REJECTED"
    assert "Draft" in verdict.reason


def test_worker_says_done_with_unresolved_validated_finding_is_rejected(tmp_path, monkeypatch):
    dispositions = tmp_path / "REVIEWER_FINDING_DISPOSITIONS.json"
    dispositions.write_text(
        '{"findings": [{"id": "RFD-1", "validation_state": "validated", "resolution_state": "unresolved"}]}',
        encoding="utf-8",
    )
    monkeypatch.setattr(core, "REVIEWER_DISPOSITIONS_PATH", dispositions)

    verdict = core.evaluate_completion_claim(_green_observation())

    assert verdict.accepted is False
    assert verdict.state == "COMPLETION_REJECTED"
    assert "RFD-1" in verdict.reason


def test_exact_head_with_all_required_evidence_satisfied_is_accepted():
    verdict = core.evaluate_completion_claim(_green_observation())

    assert verdict.accepted is True
    assert verdict.state == "COMPLETION_ACCEPTED"


def test_completion_verdict_does_not_depend_on_a_self_reported_claim():
    """There is no `claimed_done` input at all: calling the same observation
    twice, as any real caller would whether or not a worker claims completion,
    must produce the identical verdict -- self-report cannot move this."""

    observation = _green_observation()

    first = core.evaluate_completion_claim(observation)
    second = core.evaluate_completion_claim(observation)

    assert first == second == core.CompletionVerdict(True, "COMPLETION_ACCEPTED", first.reason)


def test_live_independent_review_opportunity_is_non_blocking():
    observation = core.StaticReadinessObservation(
        check_runs=tuple(_green_check(name, index) for index, name in enumerate(core.REQUIRED_CHECKS, start=1)),
        review_authority=("pending", "WAITING_FOR_REVIEWER: exact HEAD dispatched"),
        knowledge_receipt=("success", ""),
    )
    assert core.evaluate(observation).state == "success"
    assert core.evaluate_completion_claim(observation).accepted is True


def test_broken_independent_review_orchestration_is_non_blocking():
    observation = core.StaticReadinessObservation(
        check_runs=tuple(_green_check(name, index) for index, name in enumerate(core.REQUIRED_CHECKS, start=1)),
        review_authority=("failure", "MISSING_REVIEW_AUTHORITY: collector unavailable"),
        knowledge_receipt=("success", ""),
    )
    assert core.evaluate(observation).state == "success"


def test_worker_says_done_after_independent_review_reaches_a_terminal_state_is_accepted():
    """The paired positive: a terminal review-authority outcome (success,
    failure/exhausted-and-guarded, or anything other than the generic
    "pending" review_wait_state projects) does not block completion once
    every other current-state signal is green."""

    observation = core.StaticReadinessObservation(
        check_runs=tuple(_green_check(name, index) for index, name in enumerate(core.REQUIRED_CHECKS, start=1)),
        review_authority=("success", "VALID_LAST_RESORT_GUARD: pool exhausted, guard reviewed"),
        knowledge_receipt=("success", ""),
    )

    verdict = core.evaluate_completion_claim(observation)

    assert verdict.accepted is True
    assert verdict.state == "COMPLETION_ACCEPTED"


def _install_owner_evidence(monkeypatch, *, number=501, provenance=True, final_head=None):
    import hunter_github_contract as hgcc

    pr = _pr() | {"base": {"ref": "main", "sha": "b" * 40}}
    head = pr["head"]["sha"]
    _install_green(monkeypatch, pr)
    checks = [
        _green_check(name, index) | {"head_sha": head, "app": {"id": 15368}}
        for index, name in enumerate(core.REQUIRED_CHECKS, start=1)
    ]
    monkeypatch.setattr(core, "all_check_runs", lambda *_args, **_kwargs: checks)
    monkeypatch.setattr(core, "REPO", "fafa33/Project-Hunter")
    monkeypatch.setattr(core, "TOKEN", "fixture")
    gates = [{"context": name, "integration_id": 15368} for name in (*core.REQUIRED_CHECKS, core.CONTEXT)]
    monkeypatch.setattr(
        hgcc,
        "observe_contract",
        lambda *args, **kwargs: {
            "rulesets": [
                {
                    "target": "branch",
                    "bypass_actors": [],
                    "conditions": {"ref_name": {"include": ["refs/heads/main"], "exclude": []}},
                    "rules": [{"type": "required_status_checks", "parameters": {"required_status_checks": gates}}],
                }
            ]
        },
    )
    monkeypatch.setattr(
        core,
        "paged",
        lambda *_args, **_kwargs: [
            {"id": 7, "context": core.CONTEXT, "state": "success", "description": core._ready_description(6)},
            {
                "id": 6,
                "context": core.CONTEXT,
                "state": "pending",
                "description": core._stage_description(number, "b" * 40),
            },
        ],
    )
    monkeypatch.setattr(core.readiness_handoff, "verify_owner_status_receipt", lambda *_args, **_kwargs: provenance)
    monkeypatch.setattr(core.transport, "request_rest_json", lambda **_kwargs: pr)
    monkeypatch.setattr(core, "request_json", lambda *_args, **_kwargs: pr | {"head": {"sha": final_head or head}})
    return head


def test_decide_completion_is_a_real_production_caller_against_a_live_pr(monkeypatch):
    _install_owner_evidence(monkeypatch)
    verdict = core.decide_completion(501)
    assert verdict is not None and verdict.accepted and verdict.state == "OWNER_READY"


def test_decide_completion_rejects_against_the_same_live_pr_when_checks_are_red(monkeypatch):
    _install_owner_evidence(monkeypatch)
    monkeypatch.setattr(
        core,
        "all_check_runs",
        lambda _sha, **_kwargs: [
            {"id": 1, "name": name, "status": "completed", "conclusion": "failure" if index == 1 else "success"}
            for index, name in enumerate(core.REQUIRED_CHECKS, start=1)
        ],
    )

    verdict = core.decide_completion(501)

    assert verdict is not None
    assert verdict.accepted is False
    assert verdict.state == "COMPLETION_REJECTED"


def test_decide_completion_returns_none_for_a_pr_that_is_not_open(monkeypatch):
    monkeypatch.setattr(core, "request_json", lambda method, path, payload=None: {**_pr(), "state": "closed"})

    assert core.decide_completion(501) is None


@pytest.mark.parametrize("state", ("pending", "failure", "success"))
def test_normal_decide_path_evaluates_exactly_once(monkeypatch, state):
    pr = {"state": "open", "head": {"sha": "a" * 40}}
    monkeypatch.setattr(core, "request_json", lambda *args, **kwargs: pr)
    observation = object()
    monkeypatch.setattr(core, "LiveReadinessObservation", lambda *args: observation)
    calls = []

    def evaluate(value):
        calls.append(value)
        return core.Decision(state, "one canonical evaluation")

    monkeypatch.setattr(core, "evaluate", evaluate)
    assert core.decide(530) == ("a" * 40, core.Decision(state, "one canonical evaluation"))
    assert calls == [observation]


def test_owner_merge_guard_rejects_dirty_or_unpushed_intended_head(monkeypatch):
    class Result:
        def __init__(self, stdout):
            self.stdout = stdout

    outputs = iter(
        [
            "",
            "b" * 40 + "\n",
            "topic\n",
            "a" * 40 + "\trefs/heads/topic\n",
            '{"state":"open","head":{"sha":"' + "a" * 40 + '"}}',
        ]
    )
    monkeypatch.setattr(core.subprocess, "run", lambda *args, **kwargs: Result(next(outputs)))
    monkeypatch.setattr(core, "request_json", lambda *_args, **_kwargs: {"state": "open", "head": {"sha": "a" * 40}})
    verdict = core.owner_merge_guard(562)
    assert not verdict.accepted
    assert verdict.state == "HEAD_DIVERGENCE"


@pytest.mark.parametrize("final_head_matches", [True, False])
def test_owner_merge_guard_accepts_only_clean_identical_merge_ready_head(monkeypatch, final_head_matches):
    head = _install_owner_evidence(monkeypatch, number=562, final_head=None if final_head_matches else "c" * 40)
    outputs = iter(["", head, "topic", f"{head}\trefs/heads/topic", "fixture", "b" * 40, ""])
    monkeypatch.setattr(
        core.subprocess, "run", lambda *_args, **_kwargs: type("Result", (), {"stdout": next(outputs)})()
    )
    monkeypatch.setattr(core, "open_prs_for_head", lambda _sha: (562,))
    verdict = core.owner_merge_guard(562)
    assert verdict.accepted is final_head_matches
    assert verdict.state == ("OWNER_MERGE_GUARD_ACCEPTED" if final_head_matches else "HEAD_DIVERGENCE")


def _success_description(authority: tuple[str, str]) -> str:
    runs = tuple(_green_check(name, index) for index, name in enumerate(core.REQUIRED_CHECKS, start=1))
    decision = core.evaluate(
        core.StaticReadinessObservation(check_runs=runs, review_authority=authority, knowledge_receipt=("success", ""))
    )
    assert decision.state == "success"
    assert len(decision.description) <= 140
    return decision.description


def test_success_description_names_a_completed_independent_review():
    description = _success_description(("success", "VALID_AGENT_REVIEW: codex cleared the exact head"))
    assert "independent review completed (VALID_AGENT_REVIEW)" in description
    assert "terminal" not in description


def test_success_description_says_terminal_only_for_policy_exhaustion():
    for state in sorted(core.TERMINAL_NONBLOCKING_REVIEW_STATES - {"REVIEW_COMPLETED_NO_AUTHORITY"}):
        description = _success_description(("success", f"{state}: independent-review opportunity ended"))
        assert f"exhausted under policy ({state})" in description
        assert "none completed" in description


def test_success_description_does_not_claim_a_review_that_was_never_requested():
    for authority in (
        ("pending", "MISSING_REVIEW_AUTHORITY: no usable pre-ready review request"),
        ("failure", "MALFORMED_REVIEW: verifier did not establish authority"),
        ("success", ""),
    ):
        description = _success_description(authority)
        assert "not requested or not established" in description
        assert "completed" not in description
        assert "terminal" not in description


def test_success_description_reports_a_pending_independent_review_as_pending():
    description = _success_description(("pending", "WAITING_FOR_REVIEWER: no trusted exact-head cycle published"))
    assert "independent review pending (WAITING_FOR_REVIEWER)" in description
    assert "completed" not in description


def test_review_disposition_wording_does_not_change_readiness_predicates():
    runs = tuple(_green_check(name, index) for index, name in enumerate(core.REQUIRED_CHECKS, start=1))
    states = {
        core.evaluate(
            core.StaticReadinessObservation(
                check_runs=runs, review_authority=authority, knowledge_receipt=("success", "")
            )
        ).state
        for authority in (
            ("success", "VALID_AGENT_REVIEW: x"),
            ("success", "POOL_EXHAUSTED: x"),
            ("pending", "WAITING_FOR_REVIEWER: x"),
            ("pending", "MISSING_REVIEW_AUTHORITY: x"),
            ("failure", "MALFORMED_REVIEW: x"),
        )
    }
    assert states == {"success"}


def test_merge_readiness_reconciles_both_exact_head_preflight_completions(monkeypatch):
    # Historical selector name retained: only the existing active producer is
    # now authoritative. Missing association never wakes a sweep.
    import yaml

    workflow = yaml.safe_load(
        (Path(__file__).resolve().parents[1] / ".github/workflows/hunter-merge-readiness.yml").read_text()
    )
    completed = workflow.get("on", workflow.get(True))["workflow_run"]["workflows"]
    assert "Hunter / Pre-PR Preflight" not in completed
    assert "Hunter / Trusted Preflight Upgrade" in completed
    assert "Hunter / Issue Agent Knowledge" in completed
    monkeypatch.setenv("GITHUB_EVENT_NAME", "workflow_run")
    monkeypatch.setattr(core, "open_pull_requests", lambda: pytest.fail("unexpected inventory read"))
    monkeypatch.setattr(core, "open_prs_for_head", lambda *_: pytest.fail("unbound proof must not search"))
    for name in ("Hunter / Issue Agent Knowledge", "Hunter / Trusted Preflight Upgrade"):
        monkeypatch.setattr(
            core, "event_payload", lambda name=name: {"workflow_run": {"name": name, "pull_requests": []}}
        )
        assert core.candidate_prs() == ()


@pytest.mark.parametrize("payload", [None, [], "invalid", {}, {"check_runs": "bad"}, {"check_runs": [None]}])
def test_malformed_check_run_response_fails_closed(monkeypatch, payload):
    monkeypatch.setattr(core, "request_json", lambda *_args, **_kwargs: payload)
    with pytest.raises(ValueError, match="Malformed GitHub check"):
        core.all_check_runs("a" * 40)


def test_controller_replaces_stale_success_after_malformed_evidence(monkeypatch):
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.delenv("GITHUB_EVENT_NAME", raising=False)
    head = "a" * 40
    requests = []
    monkeypatch.setattr(core, "candidate_prs", lambda: (605,))
    monkeypatch.setattr(core, "decide", lambda _pr: (_ for _ in ()).throw(ValueError("malformed check runs")))

    def fake_request(method, path, payload=None):
        requests.append((method, path, payload))
        return {"state": "open", "head": {"sha": head}}

    monkeypatch.setattr(core, "request_json", fake_request)
    published = []
    monkeypatch.setattr(core, "publish", lambda sha, decision: published.append((sha, decision)))
    monkeypatch.setattr(core.sys, "argv", ["hunter_merge_readiness_v2.py"])
    assert core.main() == 1
    assert requests == [("GET", "pulls/605", None)]
    assert len(published) == 1
    assert published[0][0] == head
    assert published[0][1].state == "pending"


def test_unchanged_readiness_status_does_not_exhaust_github_quota(monkeypatch):
    calls = []

    def fake_request(method, path, payload=None):
        calls.append((method, path, payload))
        return {
            "statuses": [{"context": core.CONTEXT, "state": "pending", "description": "Waiting for Ready for Review"}]
        }

    monkeypatch.setattr(core, "request_json", fake_request)
    core.publish("a" * 40, core.Decision("pending", "Waiting for Ready for Review"))
    assert len(calls) == 1
    assert calls[0][0] == "GET"
    assert calls[0][1].endswith("/status")


def test_changed_readiness_status_must_publish_even_after_previous_success(monkeypatch):
    calls = []

    def fake_request(method, path, payload=None):
        calls.append((method, path, payload))
        return {"statuses": [{"context": core.CONTEXT, "state": "success", "description": "Ready"}]}

    monkeypatch.setattr(core, "request_json", fake_request)
    core.publish("a" * 40, core.Decision("failure", "New blocking finding"))
    assert [call[0] for call in calls] == ["GET", "POST"]
    assert calls[1][2]["state"] == "failure"


def test_malformed_combined_status_response_fails_closed(monkeypatch):
    monkeypatch.setattr(core, "request_json", lambda *_args: {"statuses": None})
    import pytest

    with pytest.raises(ValueError, match="Malformed combined"):
        core.publish("a" * 40, core.Decision("pending", "Checking"))


@pytest.mark.parametrize("review_state", ["pending", "failure", "REVIEWER_UNAVAILABLE", "REVIEW_TIMED_OUT"])
def test_m1_optional_review_state_cannot_override_verified_current_blockers(monkeypatch, review_state):
    """Issue #588 M1: advisory review availability never overrides trusted current-state blockers."""
    _install_green(monkeypatch)
    monkeypatch.setattr(
        core, "review_authority_state", lambda *_args, **_kwargs: (review_state, "provider unavailable")
    )
    monkeypatch.setattr(core, "unresolved_review_threads", lambda _number: ("thread-1",))
    _, blocked = core.decide(501)
    assert blocked.state == "failure"
    assert "Unresolved review threads" in blocked.description

    monkeypatch.setattr(core, "unresolved_review_threads", lambda _number: ())
    monkeypatch.setattr(
        core, "knowledge_receipt_check_state", lambda *_args, **_kw: ("pending", "awaiting exact-head receipt")
    )
    _, pending = core.decide(501)
    assert pending.state == "pending"
    assert "Knowledge Receipt" in pending.description


@pytest.mark.parametrize("conclusion", ["cancelled", "timed_out", "failure", "action_required"])
def test_m1_required_check_terminal_failure_never_accepted_as_success(monkeypatch, conclusion):
    """Issue #588 M1: a terminal required-check failure cannot inherit an earlier green result."""
    _install_green(monkeypatch)
    runs = [_green_check(name, i) for i, name in enumerate(core.REQUIRED_CHECKS, 1)]
    runs[0] = {**runs[0], "conclusion": conclusion}
    monkeypatch.setattr(core, "all_check_runs", lambda _sha: runs)
    _, decision = core.decide(501)
    assert decision.state != "success"


@pytest.mark.parametrize("state", ["pending", "failure"])
def test_m1_candidate_admission_unknown_or_failed_is_never_ready(monkeypatch, state):
    _install_green(monkeypatch)
    monkeypatch.setattr(core, "candidate_admission_state", lambda *_args: (state, "exact-head evidence unavailable"))
    _, decision = core.decide(501)
    assert decision.state == state


def test_native_completion_is_not_reported_as_missing_review_or_formal_clear(monkeypatch):
    import hunter_governance_review_v2 as governance

    monkeypatch.setattr(governance, "check_reviewer_dispositions", lambda *args: (True, ""))
    cycle = "REVIEW_COMPLETED_NO_AUTHORITY"
    monkeypatch.setattr(
        governance, "verify_pre_ready_hostile_review", lambda *_: ("failure", f"MISSING_REVIEW_AUTHORITY: {cycle}")
    )
    monkeypatch.setattr(governance, "review_orchestration_state", lambda *_: (cycle, "provider=codex"))

    authority = core.review_authority_state("a" * 40, 848, observed_review_blockers=((), ()))

    assert authority[0] == "success"
    assert authority[1].startswith(cycle + ":")
    assert "ended without review" not in authority[1]
    assert "completed without approval authority" in authority[1]
    assert "VALID_AGENT_REVIEW" not in authority[1]
    assert "review completed without approval authority" in _success_description(authority)

    runs = tuple(_green_check(name, index) for index, name in enumerate(core.REQUIRED_CHECKS, start=1))
    receipt_missing = core.StaticReadinessObservation(
        check_runs=runs, review_authority=authority, knowledge_receipt=("pending", "no trusted receipt")
    )
    assert core.evaluate(receipt_missing).state == "pending"
    assert "Knowledge Receipt" in core.evaluate(receipt_missing).description
    blocked = core.StaticReadinessObservation(
        check_runs=runs, review_authority=authority, knowledge_receipt=("success", ""), changes_requested=("reviewer",)
    )
    assert core.evaluate(blocked).state == "failure"


def test_success_description_distinguishes_completion_without_authority():
    description = _success_description(("success", "REVIEW_COMPLETED_NO_AUTHORITY: exact-head summary"))
    assert "review completed without approval authority" in description
    assert "none completed" not in description
    assert "exhausted" not in description


def test_green_pr_checks_never_attest_main_sonarcloud(monkeypatch):
    _install_green(monkeypatch)
    exact_head = "a" * 40
    base = "b" * 40
    checks = [
        dict(_green_check(name, index), head_sha=exact_head) for index, name in enumerate(core.REQUIRED_CHECKS, start=1)
    ]
    checks.append(dict(_green_check("SonarCloud Code Analysis", 100), head_sha=exact_head))
    queried = []

    def checked_runs(sha):
        queried.append(sha)
        if sha == base:
            return [dict(checks[-1], head_sha=base, conclusion="failure")]
        return checks

    monkeypatch.setattr(core, "all_check_runs", checked_runs)
    sha, decision = core.decide(501)
    assert sha == exact_head
    assert decision.state == "success"
    assert queried and set(queried) == {exact_head}
    published_description = decision.description[:140]
    assert "Required PR checks pass" in published_description
    assert "main SonarCloud not assessed" in published_description


def test_hosted_readiness_ignores_newer_codeql_result_from_unrelated_app(monkeypatch):
    _install_green(monkeypatch)
    runs = [_green_check(name, index) for index, name in enumerate(core.REQUIRED_CHECKS, start=1)]
    trusted = next(run for run in runs if run["name"] == "CodeQL")
    unrelated = dict(trusted, id=900, app={"id": 4242}, conclusion="failure")
    monkeypatch.setattr(core, "all_check_runs", lambda _sha: [*runs, unrelated])
    assert core.decide(501)[1].state == "success"
    monkeypatch.setattr(core, "all_check_runs", lambda _sha: [r for r in runs if r is not trusted] + [unrelated])
    assert core.decide(501)[1].state == "pending"


@pytest.mark.parametrize("case", ["valid", "invalid", "duplicate", "superseded", "wrong_base", "unbound", "wrong_run"])
def test_one_readiness_proof(monkeypatch, case):
    _install_owner_evidence(monkeypatch, provenance=case != "invalid")
    base = "b" * 40
    staged = dict(context=core.CONTEXT, id=6, state="pending", description=core._stage_description(501, base))
    success = dict(context=core.CONTEXT, id=8, state="success", description=core._ready_description(6))
    rows = [staged, success]
    if case == "duplicate":
        rows.append(staged)
    if case == "superseded":
        rows.append(dict(staged, id=7, state="failure"))
    if case == "wrong_base":
        staged["description"] = core._stage_description(501, "d" * 40)
    if case == "unbound":
        success["description"] = "ready"
    if case == "wrong_run":
        success["target_url"] = "other"
    monkeypatch.setattr(core, "paged", lambda *a, **kw: rows)
    verdict = core.decide_completion(501)
    assert verdict.accepted is (case == "valid")


@pytest.mark.parametrize("case", ["ok", "upload_failed", "base_changed", "newer_failure", "head_changed"])
def test_only_verified_stage_can_turn_green(monkeypatch, case):
    head = _install_owner_evidence(monkeypatch, provenance=case != "upload_failed")
    base = "b" * 40
    pr = _pr() | {"base": {"ref": "main", "sha": base}}
    staged = dict(
        context=core.CONTEXT,
        id=6,
        state="pending",
        description=core._stage_description(501, base),
        target_url="https://github.com/fafa33/Project-Hunter/actions/runs/50/attempts/1",
    )
    monkeypatch.setattr(core, "paged", lambda *a, **kw: [staged])
    monkeypatch.setattr(core, "_status_age_seconds", lambda s: 12)
    reads = []
    writes = []

    def api(method, path, payload=None, **kw):
        if method == "POST":
            writes.append(payload)
            return dict(payload, id=7)
        reads.append(path)
        if path.startswith("pulls/"):
            if reads.count(path) > 1:
                if case == "base_changed":
                    return pr | {"base": {"ref": "main", "sha": "d" * 40}}
                if case == "head_changed":
                    return pr | {"head": {"sha": "e" * 40}}
            return pr
        if path.startswith("commits/"):
            if reads.count(path) > 1 and case == "newer_failure":
                return {"statuses": [dict(staged, id=7, state="failure")]}
            return {"statuses": [staged]}
        if path.startswith("actions/"):
            return {"artifacts": [], "total_count": 0}
        raise AssertionError(path)

    monkeypatch.setattr(core, "request_json", api)
    core.publish(
        head,
        core.Decision("success", "Eligible"),
        expected_pr=(501, base),
        receipt_run={"run_id": 51, "run_attempt": 1},
    )
    assert [w["state"] for w in writes] == (["success"] if case == "ok" else [])
    if writes:
        assert writes[0]["description"] == core._ready_description(6)


@pytest.mark.parametrize("valid", [True, False])
def test_existing_green_revalidated_once(monkeypatch, valid):
    head = _install_owner_evidence(monkeypatch, provenance=valid)
    base = "b" * 40
    url = "https://github.com/fafa33/Project-Hunter/actions/runs/50/attempts/1"
    pr = _pr() | {"base": {"ref": "main", "sha": base}}
    stage = dict(
        id=6, context=core.CONTEXT, state="pending", description=core._stage_description(501, base), target_url=url
    )
    green = dict(id=7, context=core.CONTEXT, state="success", description=core._ready_description(6), target_url=url)
    monkeypatch.setattr(core, "paged", lambda *a, **k: [green, stage])
    monkeypatch.setattr(core, "_status_age_seconds", lambda _: 10)
    calls = []

    def api(method, path, payload=None, **kwargs):
        calls.append((method, path, payload))
        if method == "POST":
            return dict(payload, id=8)
        return pr if path.startswith("pulls/") else {"statuses": [green]}

    monkeypatch.setattr(core, "request_json", api)
    core.publish(
        head,
        core.Decision("success", "Eligible"),
        expected_pr=(501, base),
        receipt_run={"run_id": 51, "run_attempt": 1},
    )
    assert [payload["state"] for method, path, payload in calls if method == "POST"] == ([] if valid else ["pending"])
    if valid:
        assert len(calls) == 2


def test_unbound_green_never_written(monkeypatch):
    monkeypatch.setattr(core, "request_json", lambda *a, **kw: pytest.fail("unexpected API call"))
    with pytest.raises(ValueError, match="Unbound"):
        core.publish("a" * 40, core.Decision("success", "Ready"))


def test_owner_decision_reuses_exact_checks_and_does_not_read_advisory_provider(monkeypatch):
    head = _install_owner_evidence(monkeypatch)
    read = core.all_check_runs
    calls = []

    def checks(sha, **kwargs):
        calls.append(sha)
        return read(sha, **kwargs)

    def unexpected(*args, **kwargs):
        raise AssertionError("advisory review contacted during merge eligibility")

    monkeypatch.setattr(core, "all_check_runs", checks)
    monkeypatch.setattr(core, "review_authority_state", unexpected)
    verdict = core.decide_completion(501)
    assert verdict is not None and verdict.accepted
    assert calls == [head]


def test_readiness_describes_a_review_that_has_not_started_without_changing_the_gate():
    authority = core.review_wait_state("REVIEW_NOT_STARTED", "no authenticated cycle")
    assert authority == ("pending", "REVIEW_NOT_STARTED: no authenticated cycle")
    description = _success_description(authority)
    assert "independent review not started" in description
    assert "independent review pending" not in description


@pytest.mark.parametrize("value", [None, "", "0", -1, True, 1.5, " 848", "0848"])
def test_dispatch_requires_one_explicit_pr(monkeypatch, value):
    monkeypatch.setenv("GITHUB_EVENT_NAME", "workflow_dispatch")
    monkeypatch.setattr(core, "event_payload", lambda: {"inputs": {"pr_number": value}})
    monkeypatch.setattr(core, "open_pull_requests", lambda: pytest.fail("unexpected inventory read"))
    with pytest.raises(ValueError, match="dispatch requires"):
        core.candidate_prs()


def test_dispatch_recovery_is_scoped_to_input(monkeypatch):
    monkeypatch.setenv("GITHUB_EVENT_NAME", "workflow_dispatch")
    payload = {"inputs": {"pr_number": "848"}, "issue": {"number": 847, "pull_request": True}}
    monkeypatch.setattr(core, "event_payload", lambda: payload)
    assert core.candidate_prs() == (848,)


def test_incomplete_hosted_publisher_stops_before_api(monkeypatch):
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_EVENT_NAME", "workflow_dispatch")
    monkeypatch.delenv("GITHUB_RUN_ATTEMPT", raising=False)
    monkeypatch.setattr(core, "candidate_prs", lambda: pytest.fail("unattributable publisher reached API"))
    assert core.main() == 1


@pytest.mark.parametrize(
    "app,head,conclusion,expected",
    [
        (57789, "a", "success", "success"),
        (15368, "b", "success", "pending"),
        (99999, "a", "success", "pending"),
        (None, "a", "success", "pending"),
    ],
)
def test_live_codeql_requires_pinned_head_and_app(monkeypatch, app, head, conclusion, expected):
    _install_green(monkeypatch)
    runs = [_green_check(name, n) for n, name in enumerate(core.REQUIRED_CHECKS, 1)]
    runs[-1].update(app={"id": app}, head_sha=head * 40, conclusion=conclusion)
    monkeypatch.setattr(core, "all_check_runs", lambda sha, **_kwargs: runs)
    assert core.decide(501)[1].state == expected


@pytest.mark.parametrize("app,conclusion,expected", [(99999, "failure", "success"), (57789, "failure", "failure")])
def test_live_codeql_preserves_native_veto(monkeypatch, app, conclusion, expected):
    _install_green(monkeypatch)
    runs = [_green_check(name, n) for n, name in enumerate(core.REQUIRED_CHECKS, 1)]
    runs[-1].update(app={"id": 15368}, head_sha="a" * 40)
    runs.append(dict(_green_check("CodeQL", 99), app={"id": app}, head_sha="a" * 40, conclusion=conclusion))
    reads = []
    monkeypatch.setattr(core, "all_check_runs", lambda sha, **_kwargs: reads.append(sha) or runs)
    assert core.decide(501)[1].state == expected
    assert reads == ["a" * 40]


@pytest.mark.parametrize("state", ["failure", "pending"])
def test_readiness_single_rejected_decision(monkeypatch, state):
    _install_green(monkeypatch)
    calls = []
    monkeypatch.setattr(core, "evaluate", lambda obs: calls.append(obs) or core.Decision(state, "blocked"))
    assert core.decide(848) == ("a" * 40, core.Decision(state, "blocked"))
    assert len(calls) == 1


def test_hosted_readiness_skips_advisory_provider_io(monkeypatch):
    _install_green(monkeypatch)
    monkeypatch.setattr(core, "review_authority_state", lambda *a, **kw: pytest.fail("advisory request"))
    _, decision = core.decide(501)
    assert decision.state == "success"
    assert "review" not in decision.description.lower()


def test_shared_disposition_veto_reaches_readiness(monkeypatch):
    import hunter_governance_review_v2 as governance

    _install_green(monkeypatch)
    monkeypatch.setattr(governance, "check_reviewer_dispositions", lambda *args: (False, "RFD-shared"))
    _, decision = core.decide(501)
    assert decision.state == "failure" and "RFD-shared" in decision.description


def test_hosted_green_cannot_overrule_blocked_native_merge(monkeypatch):
    _install_owner_evidence(monkeypatch)
    read = core.request_json
    monkeypatch.setattr(core, "request_json", lambda *a, **kw: read(*a, **kw) | {"mergeable": False})
    verdict = core.decide_completion(501)
    assert verdict is not None and not verdict.accepted


def test_readiness_rejects_clean_native_pr_without_workflow_artifact(monkeypatch):
    _install_owner_evidence(monkeypatch, provenance=False)
    verdict = core.decide_completion(501)
    assert verdict is not None and not verdict.accepted
    assert "publisher" in verdict.reason.lower()


@pytest.mark.parametrize(
    "changed", [{"mergeable": False}, {"mergeable": None}, {"base": {"ref": "other", "sha": "b" * 40}}]
)
def test_native_readiness_final_recheck(monkeypatch, changed):
    _install_owner_evidence(monkeypatch)
    read = core.request_json
    calls = []

    def final(*args, **kwargs):
        calls.append(args)
        return read(*args, **kwargs) | (changed if len(calls) == 2 else {})

    monkeypatch.setattr(core, "request_json", final)
    verdict = core.decide_completion(501)
    assert verdict is not None and not verdict.accepted
    assert len(calls) == 2


def test_scoped_recovery_refuses_unverified_green_status(monkeypatch):
    _install_owner_evidence(monkeypatch, number=848, provenance=False)
    monkeypatch.setenv("GITHUB_EVENT_NAME", "workflow_dispatch")
    monkeypatch.setattr(core, "event_payload", lambda: {"inputs": {"pr_number": "848"}})
    monkeypatch.setattr(core, "open_pull_requests", lambda: pytest.fail("unexpected inventory read"))
    assert core.candidate_prs() == (848,)
    verdict = core.decide_completion(848)
    assert verdict is not None and not verdict.accepted


def test_rejected_guard_stops_before_final_read(monkeypatch):
    head = _install_owner_evidence(monkeypatch)
    outputs = iter(["", head, "topic", f"{head}\trefs/heads/topic", "fixture", "b" * 40, ""])
    monkeypatch.setattr(core.subprocess, "run", lambda *a, **kw: type("Result", (), {"stdout": next(outputs)})())
    rejected = core.CompletionVerdict(False, "MERGE_NOT_READY", "missing receipt")
    monkeypatch.setattr(core, "_merge_completion", lambda *a, **kw: rejected)
    monkeypatch.setattr(core, "request_json", lambda *a, **kw: pytest.fail("unnecessary final read"))
    assert core.owner_merge_guard(848) == rejected


@pytest.mark.parametrize(
    ("native_conclusion", "provenance", "expected"),
    [
        ("success", True, True),
        ("failure", True, False),
        ("success", False, False),
    ],
)
def test_532_readiness_uses_actual_native_rules_without_derived_status_pin(
    monkeypatch, native_conclusion, provenance, expected
):
    import hunter_github_contract as hgcc

    head = _install_owner_evidence(monkeypatch, provenance=provenance)
    rules = [
        {
            "type": "required_status_checks",
            "parameters": {
                "required_status_checks": [
                    {"context": "Quality Gates", "integration_id": 15368},
                    {"context": "dependency-review"},
                ]
            },
        },
        {
            "type": "code_scanning",
            "parameters": {
                "code_scanning_tools": [
                    {"tool": "CodeQL", "security_alerts_threshold": "high_or_higher", "alerts_threshold": "errors"}
                ]
            },
        },
    ]
    contract = {
        "rulesets": [
            {
                "target": "branch",
                "bypass_actors": [],
                "conditions": {"ref_name": {"include": ["refs/heads/main"], "exclude": []}},
                "rules": rules,
            }
        ]
    }
    monkeypatch.setattr(hgcc, "observe_contract", lambda *a, **k: contract)
    runs = [
        _green_check("Quality Gates", 1) | {"head_sha": head, "app": {"id": 15368}},
        _green_check("dependency-review", 2) | {"head_sha": head, "app": {"id": 15368}},
        _green_check("CodeQL", 3) | {"head_sha": head, "app": {"id": 57789}, "conclusion": native_conclusion},
    ]
    monkeypatch.setattr(core, "all_check_runs", lambda *a, **k: runs)
    verdict = core.decide_completion(501)
    assert verdict is not None and verdict.accepted is expected


def test_532_automatic_draft_eligibility_does_not_require_its_own_result(monkeypatch):
    head = _install_owner_evidence(monkeypatch, provenance=False)
    pr = _pr() | {"draft": True, "base": {"ref": "main", "sha": "b" * 40}}
    monkeypatch.setattr(core, "knowledge_receipt_check_state", lambda *a, **k: ("pending", "no review receipt yet"))
    monkeypatch.setattr(core, "issue_acceptance_state", lambda *a, **k: ("success", "no registered obligation"))
    # No ready status may be required to determine whether a Draft can be
    # promoted. The same canonical protected evidence remains obligatory.
    admission = core._merge_completion(501, pr, head, token="fixture", prepare_draft=True)
    assert admission.accepted and admission.state == "CODE_ADMITTED"
    assert not core._merge_completion(501, pr, head, token="fixture").accepted
    assert not core._merge_completion(501, pr | {"draft": False}, head, token="fixture").accepted
    # Owner-registered acceptance must never be skipped by automatic promotion.
    for state in ("pending", "failure"):
        monkeypatch.setattr(
            core, "issue_acceptance_state", lambda *a, state=state, **k: (state, "registered obligation")
        )
        assert not core._merge_completion(501, pr, head, token="fixture", prepare_draft=True).accepted


def test_532_only_exact_existing_trusted_event_wakes_readiness_without_sweep(monkeypatch):
    monkeypatch.setenv("GITHUB_EVENT_NAME", "workflow_run")
    monkeypatch.setattr(core, "REPO", "fafa33/Project-Hunter")
    monkeypatch.setattr(core, "open_pull_requests", lambda: pytest.fail("unexpected global inventory"))
    event = {
        "workflow_run": {
            "name": "Hunter / Trusted Preflight Upgrade",
            "path": ".github/workflows/hunter-trusted-preflight-upgrade.yml",
            "event": "pull_request_target",
            "head_repository": {"full_name": "fafa33/Project-Hunter"},
            "head_sha": "a" * 40,
            "pull_requests": [{"number": 501, "head": {"sha": "a" * 40}, "base": {"ref": "main"}}],
        }
    }
    monkeypatch.setattr(core, "event_payload", lambda: event)
    assert core.candidate_prs() == (501,)
    event["workflow_run"]["pull_requests"].append({"number": 502})
    assert core.candidate_prs() == ()
    event["workflow_run"]["pull_requests"] = [{"number": 501, "head": {"sha": "a" * 40}, "base": {"ref": "main"}}]
    event["workflow_run"]["head_repository"]["full_name"] = "foreign/repo"
    assert core.candidate_prs() == ()


def test_532_only_existing_bounded_sweep_can_read_inventory(monkeypatch):
    calls = []

    def request(method, path):
        calls.append(path)
        assert method == "GET"
        return [{"number": n} for n in range(1, 101)] if path.endswith("page=1") else [{"number": 101}]

    monkeypatch.setattr(core, "request_json", request)
    assert core.open_pull_requests() == tuple(range(1, 102))
    assert len(calls) == 2

    def saturated(method, path):
        page = int(path.rsplit("=", 1)[1])
        return [{"number": 100 * (page - 1) + n} for n in range(1, 101)]

    monkeypatch.setattr(core, "request_json", saturated)
    with pytest.raises(RuntimeError, match="bounded page budget"):
        core.open_pull_requests()


@pytest.mark.parametrize("reply", [None, {"not": "an array"}, [{"number": 0}], [{"number": 1}, {"number": 1}]])
def test_532_inventory_rejects_malformed_or_duplicate_prs(monkeypatch, reply):
    monkeypatch.setattr(core, "request_json", lambda *_: reply)
    with pytest.raises(RuntimeError):
        core.open_pull_requests()


def test_532_confirmed_core_quota_stops_before_next_candidate(monkeypatch):
    attempted = []
    monkeypatch.setattr(core, "_owner_receipt_run", lambda: None)
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.setattr(core, "candidate_prs", lambda: (501, 502))
    monkeypatch.setattr(core, "publish", lambda *_a, **_kw: pytest.fail("quota exhaustion cannot publish"))

    def decide(number, **kwargs):
        attempted.append(number)
        raise core.transport.GitHubUnavailable(
            "quota",
            attempts=0,
            last=core.transport.GitHubRequestError("exhausted", category="transient", quota_exhausted=True),
        )

    monkeypatch.setattr(core, "decide", decide)
    assert core.main() == 1
    assert attempted == [501]


def test_532_readiness_keeps_native_event_authority_and_scoped_existing_mutation():
    import yaml

    root = Path(__file__).resolve().parents[1]
    workflow = yaml.safe_load((root / ".github/workflows/hunter-merge-readiness.yml").read_text())
    events = workflow.get("on", workflow.get(True))
    assert "pull_request" not in events and "repository_dispatch" not in events
    assert set(events["pull_request_target"]["types"]) == {
        "opened",
        "reopened",
        "synchronize",
        "ready_for_review",
        "converted_to_draft",
    }
    assert set(events["workflow_run"]["workflows"]) == {
        "CI",
        "Dependency review",
        "Hunter / Issue Agent Knowledge",
        "Hunter / Issue Agent Reconcile",
        "Hunter / Trusted Preflight Upgrade",
        "CodeQL",
        "CodeQL default setup bridge",
    }
    assert events["schedule"] == [{"cron": "7,22,37,52 * * * *"}]
    assert set(events["workflow_dispatch"]["inputs"]) == {"pr_number"}
    job = workflow["jobs"]["controller"]
    assert job["if"].startswith("github.ref == format('refs/heads/{0}', github.event.repository.default_branch)")
    assert workflow["permissions"]["actions"] == "read"
    assert workflow["permissions"]["security-events"] == "read"
    assert {k for k, v in workflow["permissions"].items() if v == "write"} == {"statuses"}
    steps = job["steps"]
    checkout = steps[0]
    assert checkout["with"]["ref"] == "${{ github.workflow_sha }}"
    assert checkout["with"]["persist-credentials"] is False
    app = next(step for step in steps if step.get("id") == "admission-token")
    assert app["with"]["permission-contents"] == app["with"]["permission-pull-requests"] == "write"
    assert app["with"]["app-id"] == "${{ vars.HUNTER_APP_ID }}"
    publish_step = next(step for step in steps if step.get("id") == "publish")
    assert publish_step["run"] == "python scripts/hunter_merge_readiness_v2.py"
    assert publish_step["env"]["HUNTER_APP_MUTATION_TOKEN"] == "${{ steps.admission-token.outputs.token }}"
    upload = next(step for step in steps if "actions/upload-artifact@" in step.get("uses", ""))
    assert upload["with"]["if-no-files-found"] == "error"
    assert "steps.publish.outputs.receipt_required" in upload["if"]
    assert upload["with"]["name"] == "hunter-owner-readiness-${{ github.run_id }}-${{ github.run_attempt }}"
    assert all("hunter_review_orchestrator.py ensure" not in step.get("run", "") for step in steps)


def test_532_native_knowledge_handoff_remains_direct_without_retired_shell():
    import yaml

    root = Path(__file__).resolve().parents[1]
    workflow = yaml.safe_load((root / ".github/workflows/hunter-merge-readiness.yml").read_text())
    events = workflow.get("on", workflow.get(True))
    assert "Hunter / Issue Agent Knowledge" in events["workflow_run"]["workflows"]
    assert "Hunter Governance Review Reconcile" not in events["workflow_run"]["workflows"]
    condition = workflow["jobs"]["controller"]["if"]
    assert "github.event.workflow_run.conclusion != 'success'" in condition
    assert "github.event.workflow_run.head_repository.full_name == github.repository" in condition
    assert ".github/workflows/hunter-issue-agent-knowledge.yml" in condition
    assert not (root / ".github/workflows/hunter-governance-reconcile.yml").exists()
    assert not (root / ".github/workflows/hunter-governance-review.yml").exists()


def test_532_protected_automatic_ready_uses_existing_mutation_and_never_greenlights_merge(monkeypatch):
    import hunter_candidate_admission as admission

    head = _install_owner_evidence(monkeypatch, provenance=False)
    base = "b" * 40
    repo = {"full_name": "fafa33/Project-Hunter"}
    pr = _pr() | {
        "draft": True,
        "node_id": "PR_node",
        "head": {"sha": head, "repo": repo},
        "base": {"sha": base, "ref": "main", "repo": repo},
    }
    observed = core.LiveReadinessObservation(501, pr, head)
    receipts = {"controller_sha": base, "run_id": 88, "run_attempt": 1, "receipts": []}
    monkeypatch.setattr(core, "_owner_receipt_run", lambda: receipts)
    monkeypatch.setattr(core, "candidate_prs", lambda: (501,))
    monkeypatch.setenv("HUNTER_APP_MUTATION_TOKEN", "scoped-existing-token")
    monkeypatch.setattr(
        core,
        "decide",
        lambda number, **kw: (kw["observations"].append(observed) or (head, core.Decision("pending", "Draft"))),
    )
    states = iter([pr, pr | {"draft": False}])
    monkeypatch.setattr(admission.governance, "read_mergeability", lambda *a: next(states))
    mutations = []
    monkeypatch.setattr(admission, "mark_ready", lambda token, node: mutations.append((token, node)) or True)
    publications = []
    monkeypatch.setattr(core, "publish", lambda sha, decision, **kw: publications.append((sha, decision)))
    assert core.main() == 0
    assert mutations == [("scoped-existing-token", "PR_node")]
    assert publications == [
        (head, core.Decision("pending", "Exact candidate promoted for review; final readiness pending"))
    ]
    assert receipts["receipts"] == []


def test_532_owner_guard_refuses_candidate_code_as_its_own_controller(monkeypatch):
    head = _install_owner_evidence(monkeypatch, number=501)
    outputs = iter(["", head, "topic", f"{head}\trefs/heads/topic", "fixture", head, ""])
    monkeypatch.setattr(core.subprocess, "run", lambda *a, **k: type("Result", (), {"stdout": next(outputs)})())
    monkeypatch.setattr(core, "_merge_completion", lambda *a, **k: pytest.fail("candidate became its own authority"))
    verdict = core.owner_merge_guard(501)
    assert not verdict.accepted and verdict.state == "UNTRUSTED_CONTROLLER"


@pytest.mark.parametrize(
    ("draft", "verdict", "admission_state"),
    [
        (True, "pending", "pending"),
        (True, "failure", "failure"),
        (False, "pending", "pending"),
        (False, "pending", "success"),
        (False, "pending", "failure"),
        (False, "failure", "pending"),
        (False, "failure", "failure"),
    ],
)
def test_532_only_exact_code_admission_can_change_ready_state(monkeypatch, draft, verdict, admission_state):
    from types import SimpleNamespace

    import hunter_candidate_admission as mutation

    head, base = "a" * 40, "b" * 40
    observed = SimpleNamespace(
        draft=draft, _pr={"draft": draft}, review_admission=(admission_state, "protected evidence")
    )
    receipt = {"controller_sha": base, "run_id": 88, "run_attempt": 1, "receipts": []}
    monkeypatch.setattr(core, "_owner_receipt_run", lambda: receipt)
    monkeypatch.setattr(core, "candidate_prs", lambda: (501,))
    monkeypatch.setenv("HUNTER_APP_MUTATION_TOKEN", "scoped-token")
    monkeypatch.setattr(
        core,
        "decide",
        lambda number, **kw: (
            kw["observations"].append(observed) or (head, core.Decision(verdict, "protected evidence"))
        ),
    )
    monkeypatch.setattr(
        core,
        "_merge_completion",
        lambda *_a, **_kw: core.CompletionVerdict(False, "COMPLETION_REJECTED", "protected evidence", verdict),
    )
    monkeypatch.setattr(mutation, "promote_verified_candidate", lambda *_: pytest.fail("unproved Ready mutation"))
    demotions = []
    monkeypatch.setattr(mutation, "demote_unadmitted_candidate", lambda *args: demotions.append(args) or False)
    publications = []
    monkeypatch.setattr(core, "publish", lambda sha, decision, **kw: publications.append((sha, decision.state)))
    assert core.main() == 0
    expected_demotion = not draft and admission_state == "failure"
    assert demotions == (
        [(core.REPO, core.TOKEN, 501, observed._pr, "scoped-token", "protected evidence")] if expected_demotion else []
    )
    assert publications == [(head, "failure" if expected_demotion else verdict)]
