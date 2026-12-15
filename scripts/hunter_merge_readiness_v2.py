"""Low-friction Hunter Merge Readiness controller.

This controller intentionally evaluates only current merge risk. Process history,
PR prose, branch naming, top-level comments, reactions, and metadata edits are
not merge authority.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
from contextlib import AbstractContextManager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import cached_property
from pathlib import Path
from typing import Any, Protocol

import hunter_codeql_bridge as codeql_bridge
import hunter_github_transport as transport
import hunter_readiness_handoff as readiness_handoff

ROOT = Path(__file__).resolve().parents[1] if "__file__" in globals() else Path(".")
REVIEWER_DISPOSITIONS_PATH = ROOT / "docs" / "REVIEWER_FINDING_DISPOSITIONS.json"

CONTEXT = "Hunter Merge Readiness"
GOVERNANCE_CONTEXT = "Hunter Governance Review"
GOVERNANCE_RECONCILE_WORKFLOW = "Hunter Governance Review Reconcile"
#: ADR 0039 L11 (Issue #527): a commit-status transport of the fast-path Knowledge Receipt verdict
#: the trusted "Hunter / Issue Agent Knowledge" workflow derives from the signed knowledge ledger.
#: This controller only ever reads it at the exact head under evaluation; it is never an
#: independent proof authority and never reads the ledger itself. The context is PR-scoped (Copilot
#: F4, PR #737): a bare SHA-scoped context has no PR dimension, so two open PRs sharing one head
#: could otherwise read or overwrite each other's verdict.
KNOWLEDGE_RECEIPT_CONTEXT_PREFIX = "Hunter Knowledge Receipt / PR #"
#: The only identity this controller trusts to have published a Knowledge Receipt status (Copilot
#: F5): the same convention hunter_review_orchestrator.py's own trusted-status consumers use.
KNOWLEDGE_RECEIPT_TRUSTED_CREATOR = "github-actions[bot]"
#: Comfortably wider than the producer's own ~30-minute scheduled cadence (Copilot F1/F3): bounds,
#: without eliminating, how long a cached verdict may be trusted before a fresher one is required.
KNOWLEDGE_RECEIPT_MAX_AGE_SECONDS = 45 * 60
REQUIRED_CHECKS = ("Quality Gates", "dependency-review", "CodeQL")
HARD_FAILURES = {"failure", "timed_out", "action_required", "startup_failure"}

REPO = os.environ.get("GH_REPO") or os.environ.get("GITHUB_REPOSITORY") or ""
TOKEN = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or ""
_OWNER_EVIDENCE_TOKEN: ContextVar[str | None] = ContextVar("hunter_owner_evidence_token", default=None)
RUN_URL = os.environ.get("RUN_URL") or ""


@dataclass(frozen=True)
class Decision:
    state: str
    description: str
    canonical_proof: dict[str, Any] | None = None


# Explicit authority states consumed by the merge-readiness resolver.
# Only VALID_AGENT_REVIEW and VALID_LAST_RESORT_GUARD are merge-admissible.
REVIEW_AUTHORITY_STATES = (
    "MISSING_REVIEW_AUTHORITY",
    "VALID_AGENT_REVIEW",
    "VALID_LAST_RESORT_GUARD",
    "VALID_SCOPED_CORRECTION",
    "STALE_REVIEW",
    "MALFORMED_REVIEW",
    "BLOCKING_FINDINGS",
    "POOL_NOT_EXHAUSTED",
    "EXHAUSTION_UNPROVEN",
)

NON_RED_REVIEW_STATES = frozenset(
    {
        "WAITING_FOR_REVIEWER",
        "REVIEW_IN_PROGRESS",
        "FAILOVER_IN_PROGRESS",
    }
)

TERMINAL_NONBLOCKING_REVIEW_STATES = frozenset(
    {
        "REVIEW_TIMED_OUT",
        "REVIEWER_UNAVAILABLE",
        "POOL_EXHAUSTED",
        "REVIEW_COMPLETED_NO_AUTHORITY",
    }
)


def review_wait_state(orchestration_state: str, detail: str) -> tuple[str, str] | None:
    """Project reviewer availability states as blocked/pending, never red."""
    if orchestration_state in NON_RED_REVIEW_STATES:
        suffix = f": {detail}" if detail else ""
        return "pending", f"{orchestration_state}{suffix}"
    return None


@dataclass(frozen=True)
class ReviewAuthorityVerdict:
    state: str
    detail: str


#: Not one of REVIEW_AUTHORITY_STATES on purpose: it is never matched by the
#: prefix loop below, and the caller's fall-through to the orchestration-state
#: check (which already exists for exactly this purpose) is what actually
#: resolves it, so it never needs to appear in the merge-admissible or
#: hard-failure sets a caller branches on.
PENDING_VERIFICATION = "PENDING_VERIFICATION"


#: GitHub truncates a status description at 140 characters, so every phrase below is short and the composed success
#: description is asserted to fit.
_COMPLETED_REVIEW_STATES = ("VALID_AGENT_REVIEW", "VALID_LAST_RESORT_GUARD", "VALID_SCOPED_CORRECTION")
_PENDING_REVIEW_STATES = (*sorted(NON_RED_REVIEW_STATES), PENDING_VERIFICATION)


def review_disposition_phrase(authority_state: str, authority_detail: str) -> str:
    """What the independent-review lane actually did, for the success description only.

    Readiness never gates on this (orchestration is advisory); the description just must not claim more than the
    observed state. "Terminal" is said only for a completed review or an exhaustion recorded under the approved policy.
    """

    detail = authority_detail.strip()

    def token_of(candidates: tuple[str, ...]) -> str | None:
        return next((name for name in candidates if detail.startswith(name)), None)

    if authority_state == "success":
        completed = token_of(_COMPLETED_REVIEW_STATES)
        if completed is not None:
            return f"independent review completed ({completed})"
        if token_of(("REVIEW_COMPLETED_NO_AUTHORITY",)) is not None:
            return "review completed without approval authority"
        exhausted = token_of(tuple(sorted(TERMINAL_NONBLOCKING_REVIEW_STATES)))
        if exhausted is not None:
            return f"review exhausted under policy ({exhausted}), none completed"
    if authority_state == "pending":
        pending = token_of(tuple(_PENDING_REVIEW_STATES))
        if pending is not None:
            return f"independent review pending ({pending})"
    return "independent review not requested or not established"


def resolve_review_authority(verification: tuple[str, str]) -> ReviewAuthorityVerdict:
    """Classify the shared verifier's result; raw comments cannot establish authority."""
    status, detail = verification
    valid_states = {"VALID_AGENT_REVIEW", "VALID_LAST_RESORT_GUARD", "VALID_SCOPED_CORRECTION"}
    if status == "success":
        for state in valid_states:
            if detail.startswith(state + ":"):
                return ReviewAuthorityVerdict(state, detail)
        return ReviewAuthorityVerdict("MALFORMED_REVIEW", "Verifier did not establish positive review authority.")
    if status == "pending":
        # The verifier's own tri-state already says "not yet resolved, retry
        # later" -- never a hard failure. A pending detail can legitimately
        # carry an orchestration-cycle state name (e.g. "WAITING_FOR_REVIEWER")
        # that happens to share no prefix with any REVIEW_AUTHORITY_STATES
        # entry, so pending must be recognised here, before the prefix-match
        # loop below runs, or it silently falls through to MALFORMED_REVIEW --
        # turning a benign wait into a hard merge-readiness failure.
        return ReviewAuthorityVerdict(PENDING_VERIFICATION, detail)
    for state in REVIEW_AUTHORITY_STATES:
        if state not in valid_states and state + ":" in detail:
            return ReviewAuthorityVerdict(state, detail)
    return ReviewAuthorityVerdict("MALFORMED_REVIEW", detail)


def request_json(method: str, path: str, payload: dict[str, Any] | None = None, *, token: str | None = None) -> Any:
    if not REPO:
        raise RuntimeError("GH_REPO or GITHUB_REPOSITORY is required")
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    return transport.request_rest_json(
        url=f"https://api.github.com/repos/{REPO}/{path}",
        method=method,
        headers={},
        data=data,
        token=(_OWNER_EVIDENCE_TOKEN.get() or TOKEN) if token is None else token,
        what=f"{method} {path}",
        policy=transport.DEFAULT_RETRY_POLICY if method in {"GET", "HEAD"} else transport.RetryPolicy(attempts=1),
    )


def graphql_json(query: str, variables: dict[str, Any]) -> Any:
    return transport.request_graphql_json(
        url="https://api.github.com/graphql",
        headers={},
        query=query,
        variables=variables,
        token=_OWNER_EVIDENCE_TOKEN.get() or TOKEN,
        what="GraphQL query",
    )


def paged(path: str, *, token: str | None = None) -> list[Any]:
    items: list[Any] = []
    page = 1
    while True:
        separator = "&" if "?" in path else "?"
        batch = request_json(
            "GET", f"{path}{separator}per_page=100&page={page}", **({"token": token} if token is not None else {})
        )
        if not isinstance(batch, list):
            raise RuntimeError(f"Expected a list from {path}")
        items.extend(batch)
        if len(batch) < 100:
            return items
        page += 1


def all_check_runs(sha: str, *, token: str | None = None) -> list[dict[str, Any]]:
    runs: list[dict[str, Any]] = []
    page = 1
    while True:
        payload = request_json(
            "GET",
            f"commits/{sha}/check-runs?per_page=100&page={page}&filter=all",
            **({"token": token} if token is not None else {}),
        )
        if not isinstance(payload, dict) or not isinstance(payload.get("check_runs"), list):
            raise ValueError("Malformed GitHub check-runs payload")
        batch = payload["check_runs"]
        if not all(isinstance(run, dict) for run in batch):
            raise ValueError("Malformed GitHub check-run entry")
        runs.extend(batch)
        if len(batch) < 100:
            return runs
        page += 1


def latest_check(runs: list[dict[str, Any]], name: str) -> dict[str, Any] | None:
    matches = [run for run in runs if run.get("name") == name]
    if not matches:
        return None
    return max(matches, key=lambda run: int(run.get("id") or 0))


def latest_status(sha: str, context: str) -> dict[str, Any] | None:
    statuses = paged(f"commits/{sha}/statuses")
    matches = [status for status in statuses if isinstance(status, dict) and status.get("context") == context]
    if not matches:
        return None
    return max(matches, key=lambda status: int(status.get("id") or 0))


def _status_age_seconds(status: dict[str, Any]) -> float | None:
    """Seconds since a commit status's ``created_at``, or ``None`` when it cannot be parsed.

    An unparseable timestamp is never treated as fresh -- the caller's own ``is None`` check
    routes it to the same stale/pending outcome as a too-old one.
    """

    raw = status.get("created_at")
    if not isinstance(raw, str):
        return None
    try:
        created_at = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    return (datetime.now(UTC) - created_at).total_seconds()


def _trusted_receipt_status(statuses: list[Any], pr_number: int) -> dict[str, Any] | None:
    """The single, authenticated, PR-bound Knowledge Receipt status, or ``None`` when absent."""

    context = f"{KNOWLEDGE_RECEIPT_CONTEXT_PREFIX}{pr_number}"
    matches = [
        status
        for status in statuses
        if isinstance(status, dict)
        and status.get("context") == context
        and str((status.get("creator") or {}).get("login") or "") == KNOWLEDGE_RECEIPT_TRUSTED_CREATOR
    ]
    if not matches:
        return None
    return max(matches, key=lambda entry: int(entry.get("id") or 0))


def knowledge_receipt_verdict_from_checks(checks: list[Any], pr_number: int, head_sha: str) -> tuple[str, str]:
    """Authenticated, PR/head-scoped, bounded-freshness mutable receipt transport."""
    name = f"{KNOWLEDGE_RECEIPT_CONTEXT_PREFIX}{pr_number}"
    external_id = f"knowledge-receipt:v1:{pr_number}:{head_sha}"
    matches = [
        c
        for c in checks
        if isinstance(c, dict)
        and c.get("name") == name
        and c.get("external_id") == external_id
        and c.get("head_sha") == head_sha
        and (c.get("app") or {}).get("slug") == "github-actions"
    ]
    if len(matches) != 1:
        return "pending", f"Missing or ambiguous authenticated Knowledge Receipt check for PR #{pr_number}"
    check = matches[0]
    if check.get("status") != "completed":
        return "pending", "Knowledge Receipt check not completed"
    age = _status_age_seconds({"created_at": check.get("completed_at")})
    if age is None or age < 0 or age > KNOWLEDGE_RECEIPT_MAX_AGE_SECONDS:
        return "pending", "Knowledge Receipt check completion is stale or malformed"
    detail = str((check.get("output") or {}).get("summary") or "")
    if not detail:
        return "pending", "Knowledge Receipt check verdict is missing"
    conclusion = check.get("conclusion")
    state = "success" if conclusion == "success" else "failure" if conclusion == "failure" else "pending"
    return state, detail


def knowledge_receipt_check_bound(checks: list[Any], pr_number: int, head_sha: str) -> tuple[str, str]:
    state, detail = knowledge_receipt_verdict_from_checks(checks, pr_number, head_sha)
    if state == "pending":
        return state, detail
    name = f"{KNOWLEDGE_RECEIPT_CONTEXT_PREFIX}{pr_number}"
    matching = [
        c
        for c in checks
        if isinstance(c, dict)
        and c.get("name") == name
        and c.get("external_id") == f"knowledge-receipt:v1:{pr_number}:{head_sha}"
        and (c.get("app") or {}).get("slug") == "github-actions"
    ]
    if len(matching) != 1:
        return "pending", "Knowledge Receipt check ambiguous"
    match = _OBLIGATION_FINGERPRINT_PATTERN.search(str((matching[0].get("output") or {}).get("summary") or ""))
    if not match:
        return "pending", "Knowledge Receipt review-thread fingerprint missing"
    live = knowledge_receipt_obligation_fingerprint(pr_number)
    if live is None or live != match.group(1):
        return "pending", "Knowledge Receipt review-thread evidence changed or unavailable"
    return state, detail


def knowledge_receipt_verdict_from_statuses(statuses: list[Any], pr_number: int) -> tuple[str, str]:
    """ADR 0039 L11 (Issue #527): the fast-path Knowledge Receipt obligation, from an already-fetched

    commit-status list (the status *list* endpoint, never the combined one, which reports
    ``creator: null`` for every status including trusted workflow posts). Pure and network-free, so
    a caller that already fetched this PR's statuses for another reason (``hunter_candidate_admission
    .ready_checks``) reuses them instead of a duplicate request -- and this is never an independent
    proof authority, only a reader of a verdict the trusted producer already derived. Four hardening
    properties close the gaps an independent review found in the first version (Copilot, PR #737):

    - **PR-bound context (F4).** The context embeds ``pr_number``, so two open PRs that happen to
      share one head SHA can never read or overwrite each other's verdict -- unlike a single
      SHA-scoped context, which the commit-status API has no PR dimension for at all.
    - **Authenticated publisher (F5).** Requires an exact creator match against
      ``KNOWLEDGE_RECEIPT_TRUSTED_CREATOR`` -- the same pattern ``hunter_review_orchestrator.py``'s
      ``_parse_cycle``/``read_collector_completion`` already use for their own trusted statuses. Any
      other actor's status is invisible here, never merely distrusted.
    - **Bounded freshness (F1/F3).** GitHub Actions has no "review thread resolved" trigger, so the
      producer's own scheduled cadence (``hunter-issue-agent-knowledge.yml``, a 5-minute recovery cron) is
      the only thing that can ever notice a thread resolving into a new obligation, or recover from
      a transient status-publish failure. Relying on that cadence *indefinitely* would let an old
      ``success`` posted before an obligation existed outlive its truth. A status older than
      ``KNOWLEDGE_RECEIPT_MAX_AGE_SECONDS`` (comfortably wider than that cadence) is downgraded to
      ``pending`` rather than trusted forever -- bounding, not eliminating, the reliance on
      catch-up, and never fabricating a ``failure`` verdict for a stale status either. This bare
      age bound is narrowed further, but never replaced, by ``knowledge_receipt_verdict_bound``.
    - **Fail-closed absence (F6).** No status, an unauthenticated one, or a read failure is
      ``pending`` -- never treated as a satisfied (``success``) obligation.
    """

    status = _trusted_receipt_status(statuses, pr_number)
    if status is None:
        return "pending", f"Waiting for an authenticated Knowledge Receipt verdict for PR #{pr_number}"
    age_seconds = _status_age_seconds(status)
    if age_seconds is None or age_seconds > KNOWLEDGE_RECEIPT_MAX_AGE_SECONDS:
        return (
            "pending",
            f"Knowledge Receipt verdict for PR #{pr_number} is stale (age "
            f"{'unknown' if age_seconds is None else f'{int(age_seconds)}s'}); waiting for a fresher one",
        )
    github_state = str(status.get("state") or "")
    description = str(status.get("description") or "")
    if github_state == "success":
        return "success", description
    if github_state in {"failure", "error"}:
        return "failure", description or "Knowledge Receipt obligation not satisfied"
    return "pending", description or "Knowledge Receipt verdict pending"


#: Matches the ``[rt:<16 hex>]`` suffix ``hunter_issue_agent_lifecycle._publish_knowledge_receipt_status``
#: appends to the verdict description (ADR 0039 L11 hardening, Copilot F1/F3, PR #737; Issue #586).
_OBLIGATION_FINGERPRINT_PATTERN = re.compile(r"\[rt:([0-9a-f]{16})\]\s*$")


def _embedded_obligation_fingerprint(statuses: list[Any], pr_number: int) -> str | None:
    """The review-thread resolution fingerprint the trusted verdict was derived from, if any."""

    status = _trusted_receipt_status(statuses, pr_number)
    if status is None:
        return None
    match = _OBLIGATION_FINGERPRINT_PATTERN.search(str(status.get("description") or ""))
    return match.group(1) if match else None


_REVIEW_THREAD_RESOLUTION_QUERY = """
query($owner: String!, $name: String!, $number: Int!, $after: String) {
  repository(owner: $owner, name: $name) {
    pullRequest(number: $number) {
      reviewThreads(first: 100, after: $after) {
        nodes { isResolved comments(first: 1) { nodes { databaseId } } }
        pageInfo { hasNextPage endCursor }
      }
    }
  }
}
"""


def _live_review_thread_resolutions(pr_number: int) -> dict[int, bool]:
    """The live ``{opening comment id: isResolved}`` map for *pr_number* -- the exact shape

    ``hunter_collect_learning_observations._review_threads`` fetches, so both sides fingerprint
    the identical facts (ADR 0039 L11 hardening, Copilot F1/F3, PR #737; Issue #586).
    """

    owner, name = REPO.split("/", 1)
    cursor: str | None = None
    result: dict[int, bool] = {}
    while True:
        data = graphql_json(
            _REVIEW_THREAD_RESOLUTION_QUERY,
            {"owner": owner, "name": name, "number": int(pr_number), "after": cursor},
        )
        threads = (((data or {}).get("repository") or {}).get("pullRequest") or {}).get("reviewThreads") or {}
        nodes = threads.get("nodes")
        info = threads.get("pageInfo") or {}
        if not isinstance(nodes, list):
            raise ValueError("review thread payload is malformed")
        for node in nodes:
            if not isinstance(node, dict) or not isinstance(node.get("isResolved"), bool):
                raise ValueError("review thread evidence is malformed")
            comments = (node.get("comments") or {}).get("nodes") if isinstance(node.get("comments"), dict) else None
            if not isinstance(comments, list) or not comments or not isinstance(comments[0], dict):
                raise ValueError("review thread opening comment is malformed")
            comment_id = comments[0].get("databaseId")
            if not isinstance(comment_id, int):
                raise ValueError("review thread opening comment id is malformed")
            result[comment_id] = node["isResolved"]
        if not info.get("hasNextPage"):
            return result
        cursor = info.get("endCursor")
        if not isinstance(cursor, str) or not cursor:
            raise ValueError("review thread pagination cursor is malformed")


def knowledge_receipt_obligation_fingerprint(pr_number: int) -> str | None:
    """The live obligation fingerprint for *pr_number*, or ``None`` on any read failure.

    Never a second obligation authority: only enough raw, authenticated, already-public
    review-thread facts (never comment content, never a classification) to detect that the
    landscape a cached Knowledge Receipt verdict was derived against has moved. ``None`` must be
    treated exactly like any other unavailable evidence -- never as a match.
    """

    try:
        resolutions = _live_review_thread_resolutions(pr_number)
        # Same documented canonical wire contract as the trusted producer, using only
        # stdlib: hosted bootstrap controllers deliberately do not install `hunter`.
        canon = {str(comment_id): bool(resolved) for comment_id, resolved in resolutions.items()}
        payload = json.dumps(canon, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
        return hashlib.sha256(payload).hexdigest()[:16]
    except Exception:
        return None


def knowledge_receipt_verdict_bound(statuses: list[Any], pr_number: int) -> tuple[str, str]:
    """``knowledge_receipt_verdict_from_statuses`` plus a live re-validation against the exact

    review-thread snapshot the verdict was derived from (ADR 0039 L11 hardening, Copilot F1/F3,
    PR #737; Issue #586). The bare age bound only narrows how long a thread that resolves (or a
    publish retry that recovers) after publication can outlive its truth; this closes the window
    for that exact case, immediately, regardless of age: a ``success`` or ``failure`` whose
    embedded snapshot no longer matches the live one is downgraded to ``pending``, never upgraded,
    and a transient failure to re-read live thread state is treated the same way -- never as a
    silent pass-through to the (possibly now-stale) cached verdict. A verdict with no embedded
    snapshot (every status published before this hardening) falls back to the unchanged
    age-bounded result unmodified, so a legacy status is never blocked on a format it never had
    the chance to carry; the very next producer pass republishes with the snapshot attached
    (ADR 0039 L11's existing ~30-minute cadence), after which this check is live for that PR.

    **Residual boundary (documented, not eliminated; owner decision required to close further).**
    The fingerprint hashes only ``(opening comment id, isResolved)``: it detects a thread
    resolving, or any thread appearing or disappearing, but not a disposition *reply* added to a
    thread that was already resolved before this verdict was computed (no further resolve action
    occurs, so ``isResolved`` never changes). That ordering still falls back to the bare
    ``KNOWLEDGE_RECEIPT_MAX_AGE_SECONDS`` bound alone, exactly as before this hardening.

    A second window remains even when every fingerprint matches: the live check above and the
    human merge action it informs are two separate moments (TOCTOU). This is tighter than it
    looks, but not eliminated -- verified against live infrastructure, not assumed:
    ``hunter-merge-readiness.yml`` reconciles *every* open PR on a ``*/5 * * * *`` cron (plus PR
    lifecycle and upstream-workflow-completion events), and each reconciliation re-runs this exact
    live fingerprint check, so the ``Hunter Merge Readiness`` status itself self-corrects to
    ``pending`` within at most one 5-minute tick of a thread resolving -- not the knowledge-receipt
    producer's own ~30-minute cadence. However, the live ``Protect main`` branch-protection ruleset
    (id 20523851, checked 2026-11-13) requires only ``Quality Gates``, ``dependency-review``,
    ``CodeQL`` and ``Hunter Pre-PR Preflight`` as GitHub-native required status checks; it does
    **not** include ``Hunter Governance Review`` or ``Hunter Merge Readiness``. GitHub's own
    ``required_review_thread_resolution`` rule blocks the merge button live, at click time, while
    any thread is unresolved -- but has no knowledge of the Knowledge Receipt obligation once a
    thread is already resolved. So the 5-minute bound above holds on Hunter's own side, but nothing
    on GitHub's side mechanically forces a human to wait for it before clicking Merge for these two
    contexts specifically: that enforcement is procedural today (the owner observing the status, and
    Hunter's own Candidate Admission controller gating Draft-to-Ready on it), not a platform-level
    block. Adding these two contexts to the branch-protection ruleset would close that specific gap;
    it is a distinct, repository-wide branch-protection policy change and is reported here for the
    owner to decide, not applied unilaterally by this fix.
    """

    state_value, detail = knowledge_receipt_verdict_from_statuses(statuses, pr_number)
    if state_value == "pending":
        return state_value, detail
    embedded = _embedded_obligation_fingerprint(statuses, pr_number)
    if embedded is None:
        return state_value, detail
    live_fingerprint = knowledge_receipt_obligation_fingerprint(pr_number)
    if live_fingerprint is None:
        return (
            "pending",
            f"Knowledge Receipt verdict for PR #{pr_number} could not be re-validated against live "
            "review-thread state; waiting for readable evidence",
        )
    if live_fingerprint != embedded:
        return (
            "pending",
            f"Knowledge Receipt verdict for PR #{pr_number} predates a review-thread change since "
            "it was published; waiting for a refreshed verdict",
        )
    return state_value, detail


def knowledge_receipt_state(head_sha: str, pr_number: int) -> tuple[str, str]:
    """I/O wrapper: fetch this exact head's commit statuses and derive the Knowledge Receipt verdict."""

    try:
        statuses = paged(f"commits/{head_sha}/statuses")
    except Exception as exc:
        return "pending", f"Knowledge Receipt evidence unavailable: {type(exc).__name__}: {exc}"
    return knowledge_receipt_verdict_bound(statuses, pr_number)


def knowledge_receipt_check_state(head_sha: str, pr_number: int) -> tuple[str, str]:
    """Read the one authenticated mutable receipt Check Run for this exact PR/head."""
    try:
        return knowledge_receipt_check_bound(all_check_runs(head_sha), pr_number, head_sha)
    except Exception as exc:
        return "pending", f"Knowledge Receipt evidence unavailable: {type(exc).__name__}: {exc}"


_REVIEW_THREADS_QUERY = """
query($owner: String!, $name: String!, $number: Int!, $after: String) {
  repository(owner: $owner, name: $name) {
    pullRequest(number: $number) {
      reviewThreads(first: 100, after: $after) {
        nodes { id isResolved }
        pageInfo { hasNextPage endCursor }
      }
    }
  }
}
"""


def unresolved_review_threads(pr_number: int) -> tuple[str, ...]:
    owner, name = REPO.split("/", 1)
    cursor = None
    unresolved: list[str] = []
    while True:
        data = graphql_json(
            _REVIEW_THREADS_QUERY,
            {"owner": owner, "name": name, "number": int(pr_number), "after": cursor},
        )
        threads = (((data or {}).get("repository") or {}).get("pullRequest") or {}).get("reviewThreads") or {}
        for index, node in enumerate(threads.get("nodes") or []):
            if not node.get("isResolved"):
                unresolved.append(str(node.get("id") or f"thread:{index}"))
        page_info = threads.get("pageInfo") or {}
        if not page_info.get("hasNextPage"):
            return tuple(unresolved)
        cursor = page_info.get("endCursor")


def changes_requested_reviewers(pr_number: int) -> tuple[str, ...]:
    latest: dict[str, dict[str, Any]] = {}
    for review in paged(f"pulls/{pr_number}/reviews"):
        if not isinstance(review, dict):
            continue
        login = str((review.get("user") or {}).get("login") or "").strip()
        state = str(review.get("state") or "").upper()
        if not login or state not in {"APPROVED", "CHANGES_REQUESTED", "DISMISSED"}:
            continue
        previous = latest.get(login)
        if previous is None or int(review.get("id") or 0) > int(previous.get("id") or 0):
            latest[login] = review
    return tuple(
        sorted(
            login for login, review in latest.items() if str(review.get("state") or "").upper() == "CHANGES_REQUESTED"
        )
    )


def open_prs_for_head(sha: str) -> tuple[int, ...]:
    if not sha:
        return ()
    numbers = []
    for pr in paged(f"commits/{sha}/pulls"):
        if not isinstance(pr, dict):
            continue
        if str(pr.get("state") or "") != "open":
            continue
        if str((pr.get("head") or {}).get("sha") or "") != sha:
            continue
        numbers.append(int(pr["number"]))
    return tuple(sorted(set(numbers)))


def candidate_admission_state(head_sha: str, pr_number: int) -> tuple[str, str]:
    """Read canonical candidate-admission proof directly, without a derived status hop."""
    import hunter_governance_review_v2 as governance

    try:
        return governance.candidate_admission(REPO, TOKEN, head_sha, pr_number)
    except Exception as exc:
        return "pending", f"Candidate admission evidence unavailable: {type(exc).__name__}: {exc}"


def issue_acceptance_state(head_sha: str, pr_number: int) -> tuple[str, str]:
    """Registered-Issue acceptance, evaluated by the governance path (single implementation).

    Unregistered change sets are ``success`` without any read. Evidence that cannot be read is ``pending``, never
    success.
    """

    import hunter_governance_review_v2 as governance

    try:
        return governance.issue_acceptance_state(REPO, TOKEN, head_sha, pr_number)
    except Exception as exc:
        return "pending", f"ACCEPTANCE_UNRESOLVED: acceptance evidence unavailable: {type(exc).__name__}: {exc}"


def review_authority_state(
    head_sha: str,
    pr_number: int,
    *,
    observed_review_blockers: tuple[tuple[str, ...], tuple[str, ...]] | None = None,
) -> tuple[str, str]:
    """Fail-closed exact-head review prerequisite for merge readiness.

    Merge Readiness is the final current-state controller, so it must itself
    establish that the candidate has been adversarially reviewed as it stands
    right now -- it cannot take another controller's earlier word for it. The
    canonical pre-ready hostile review is content-bound state, so it must exist
    at the exact PR head and verify against trusted PR evidence. Verification
    reuses the governance controller's single implementation, so readiness and
    candidate admission cannot drift. A missing, stale, incomplete, or still
    contested review is a hard merge blocker, never a warning.

    Issue #467: the review authority is recorded at document level beside the
    canonical claims (never as a claim, so the claims stay exactly the canonical
    claim set the trusted controller verifies). The authority is an ordered
    reviewer pool: Codex is preferred, approved agent reviewers are Tier 2, and
    the canonical OpenCode hostile review is the last-resort guard -- admissible
    only when it records machine-checkable evidence that every higher-priority
    enabled reviewer was exhausted within the bounded timeout policy, and (for
    the guard) that every snapshot gate it relied on was green. The state
    reported here is the verified review state any way a reviewer reached it.

    This function now uses the pure `resolve_review_authority` resolver so the
    authority logic is shared and testable without network calls.
    """

    # Imported here rather than at module scope: hunter_workflow_state imports
    # this module, and governance pulls in hunter_pre_ready_review which imports
    # hunter_workflow_state, so a module-level import would be a three-way cycle.
    import hunter_governance_review_v2 as governance

    try:
        if observed_review_blockers is None:
            blockers = unresolved_review_threads(pr_number) or changes_requested_reviewers(pr_number)
        else:
            # Reuse the required checks from this same live, PR-scoped decision
            # only for the advisory diagnostic. Standalone callers still read
            # fresh state; neither mutation nor final merge checks use a cache.
            blockers = observed_review_blockers[0] or observed_review_blockers[1]
        if blockers:
            return "failure", "BLOCKING_FINDINGS: unresolved review threads or changes requested"
        ok, problem = governance.check_reviewer_dispositions()
        if not ok:
            return "failure", f"BLOCKING_FINDINGS: {problem}"
        verdict = resolve_review_authority(governance.verify_pre_ready_hostile_review(REPO, TOKEN, head_sha, pr_number))
        if verdict.state in {"VALID_AGENT_REVIEW", "VALID_LAST_RESORT_GUARD", "VALID_SCOPED_CORRECTION"}:
            return "success", f"{verdict.state}: {verdict.detail}"
        if verdict.state in {"BLOCKING_FINDINGS", "MALFORMED_REVIEW"}:
            return "failure", f"{verdict.state}: {verdict.detail}"
        try:
            orchestration_state, orchestration_detail = governance.review_orchestration_state(
                REPO, TOKEN, pr_number, head_sha
            )
        except Exception as exc:
            return (
                "pending",
                f"{verdict.state}: {verdict.detail}; review orchestration unavailable: {type(exc).__name__}: {exc}",
            )
        waiting = review_wait_state(orchestration_state, orchestration_detail)
        if waiting is not None:
            return waiting
        if orchestration_state in TERMINAL_NONBLOCKING_REVIEW_STATES:
            return (
                "success",
                f"{orchestration_state}: independent-review opportunity ended without review; "
                f"{orchestration_detail}",
            )
        return "pending", f"{verdict.state}: {verdict.detail}"
    except Exception as exc:
        return "pending", f"Review authority evidence unavailable: {type(exc).__name__}: {exc}"


class ReadinessObservation(Protocol):
    """Current GitHub state for one open PR.

    Separating the observation from the decision keeps a single merge-readiness
    definition: any other consumer evaluates the same `evaluate()` below against
    its own observation instead of restating the rules.

    `evaluate()` reads these in blocker order and returns at the first one that
    decides, so a lazy implementation performs only the reads that decision
    actually needed.
    """

    @property
    def draft(self) -> bool: ...

    @property
    def mergeable(self) -> bool | None: ...

    @property
    def unresolved_review_threads(self) -> tuple[str, ...]: ...

    @property
    def changes_requested(self) -> tuple[str, ...]: ...

    @property
    def knowledge_receipt(self) -> tuple[str, str]: ...

    @property
    def review_authority(self) -> tuple[str, str]: ...

    @property
    def candidate_admission(self) -> tuple[str, str]: ...

    @property
    def issue_acceptance(self) -> tuple[str, str]: ...

    @property
    def check_runs(self) -> tuple[dict[str, Any], ...]: ...

    @property
    def codeql_evidence(self) -> tuple[str, str] | None: ...

    @property
    def governance_status(self) -> dict[str, Any] | None: ...

    @property
    def shared_open_prs(self) -> tuple[int, ...]: ...


@dataclass(frozen=True)
class StaticReadinessObservation:
    """Eagerly supplied observation, for callers that already hold the state."""

    draft: bool = False
    mergeable: bool | None = True
    unresolved_review_threads: tuple[str, ...] = ()
    changes_requested: tuple[str, ...] = ()
    # Deliberately not "success" (Copilot F6, PR #737): a caller that omits this field must never
    # silently admit a head with no Knowledge Receipt evidence at all. Every production caller
    # supplies it explicitly via knowledge_receipt_state(); legacy/no-obligation PRs still read as
    # success, but only because that trusted function itself says so, never because of this default.
    knowledge_receipt: tuple[str, str] = ("pending", "no Knowledge Receipt evidence supplied")
    review_authority: tuple[str, str] = ("success", "")
    candidate_admission: tuple[str, str] = ("success", "")
    issue_acceptance: tuple[str, str] = ("success", "")
    check_runs: tuple[dict[str, Any], ...] = ()
    codeql_evidence: tuple[str, str] | None = None
    governance_status: dict[str, Any] | None = None
    shared_open_prs: tuple[int, ...] = ()


class LiveReadinessObservation:
    """Observation that reads each signal from GitHub only when consulted."""

    def __init__(self, pr_number: int, pr: dict[str, Any], head_sha: str) -> None:
        self._pr_number = int(pr_number)
        self._pr = pr
        self._head_sha = head_sha

    @property
    def draft(self) -> bool:
        return bool(self._pr.get("draft"))

    @property
    def mergeable(self) -> bool | None:
        return self._pr.get("mergeable")

    @cached_property
    def unresolved_review_threads(self) -> tuple[str, ...]:
        return unresolved_review_threads(self._pr_number)

    @cached_property
    def changes_requested(self) -> tuple[str, ...]:
        return changes_requested_reviewers(self._pr_number)

    @cached_property
    def knowledge_receipt(self) -> tuple[str, str]:
        return knowledge_receipt_check_state(self._head_sha, self._pr_number)

    @cached_property
    def review_authority(self) -> tuple[str, str]:
        return review_authority_state(
            self._head_sha,
            self._pr_number,
            observed_review_blockers=(self.unresolved_review_threads, self.changes_requested),
        )

    @cached_property
    def candidate_admission(self) -> tuple[str, str]:
        return candidate_admission_state(self._head_sha, self._pr_number)

    @cached_property
    def issue_acceptance(self) -> tuple[str, str]:
        return issue_acceptance_state(self._head_sha, self._pr_number)

    @cached_property
    def check_runs(self) -> tuple[dict[str, Any], ...]:
        return tuple(all_check_runs(self._head_sha))

    @cached_property
    def codeql_evidence(self) -> tuple[str, str] | None:
        checks = list(self.check_runs)
        native = codeql_bridge._latest(checks, codeql_bridge.NATIVE_APP, self._head_sha)
        bridge = codeql_bridge._latest(checks, codeql_bridge.ACTIONS_APP, self._head_sha)
        if native:
            state, detail = codeql_bridge.native_verdict(native)
            if state != "success":
                return state, detail
        if not bridge or bridge.get("conclusion") != "failure":
            return None

        def api(method: str, path: str, body: dict[str, Any] | None = None) -> Any:
            if method == "GET" and path == f"commits/{self._head_sha}/check-runs?per_page=100&filter=latest":
                return {"total_count": len(checks), "check_runs": checks}
            return request_json(method, path, body)

        evidence = codeql_bridge.observe(api, self._pr_number, repository=REPO, expected_head=self._head_sha)
        if evidence.state == "failure":
            return "failure", evidence.detail
        if codeql_bridge.pending_bridge(api, REPO, evidence):
            return "pending", "Awaiting processed CodeQL evidence or bounded bridge reconciliation"
        return None

    @cached_property
    def governance_status(self) -> dict[str, Any] | None:
        return latest_status(self._head_sha, GOVERNANCE_CONTEXT)

    @cached_property
    def shared_open_prs(self) -> tuple[int, ...]:
        return tuple(number for number in open_prs_for_head(self._head_sha) if number != self._pr_number)


def evaluate(observation: ReadinessObservation) -> Decision:
    """Canonical merge-readiness decision over current GitHub state.

    This is the only merge-readiness definition in the repository. It consumes
    current state only: no process history, PR prose, or agent-supplied claim is
    an input.
    """

    if observation.draft:
        return Decision("pending", "Waiting for Ready for Review (PR is Draft).")

    mergeable = observation.mergeable
    if mergeable is False:
        return Decision("failure", "Merge conflict detected; update or resolve the branch.")
    if mergeable is None:
        return Decision("pending", "Waiting for GitHub to resolve current mergeability.")

    # Check canonical reviewer dispositions
    if REVIEWER_DISPOSITIONS_PATH.is_file():
        try:
            data = json.loads(REVIEWER_DISPOSITIONS_PATH.read_text(encoding="utf-8"))
            findings = data.get("findings", [])
            unresolved = [
                f.get("id")
                for f in findings
                if isinstance(f, dict)
                and f.get("validation_state") == "validated"
                and f.get("resolution_state") == "unresolved"
            ]
            if unresolved:
                return Decision("failure", f"Unresolved validated reviewer findings: {', '.join(unresolved)}.")
        except Exception as exc:
            return Decision("failure", f"Failed to check reviewer dispositions: {exc}")

    if observation.unresolved_review_threads:
        return Decision("failure", f"Unresolved review threads remain: {len(observation.unresolved_review_threads)}.")

    if observation.changes_requested:
        return Decision("failure", "Changes requested by: " + ", ".join(observation.changes_requested))

    # ADR 0039 L11 (Issue #527): the fast-path Knowledge Receipt obligation. A confirmed finding
    # whose thread was resolved without ever producing a receipt fails closed here; a legacy PR or
    # one with no verified applicable obligation is "success" because the trusted producer itself
    # published that verdict -- this consumer never invents or re-derives it.
    receipt_state, receipt_detail = observation.knowledge_receipt
    if receipt_state == "pending":
        return Decision("pending", "Waiting for the Knowledge Receipt verdict: " + receipt_detail)
    if receipt_state != "success":
        return Decision("failure", "Knowledge Receipt obligation not satisfied: " + receipt_detail)

    # Independent-review orchestration is advisory defense-in-depth, not merge
    # authority. Provider silence, timeout, quota, or orchestration defects must
    # never park an otherwise-ready PR. Authenticated reviewer findings remain
    # fail-closed above through unresolved threads / CHANGES_REQUESTED state.
    # Observe the state for diagnostics, but deliberately do not gate readiness.
    _authority_state, _authority_detail = observation.review_authority

    admission_state, admission_detail = observation.candidate_admission
    if admission_state == "pending":
        return Decision("pending", "Waiting for candidate admission: " + admission_detail)
    if admission_state != "success":
        return Decision("failure", "Candidate admission prerequisite not met: " + admission_detail)

    # Registered-Issue acceptance (owner-registered Issues only; unregistered changes are unaffected). The evaluation
    # lives in the governance path; this is only its consumed result. A missing, stale, ambiguous or unresolved
    # result never yields a positive decision, and a production-only exception is never reported as completion.
    acceptance_state, acceptance_detail = observation.issue_acceptance
    if acceptance_state == "pending":
        return Decision("pending", "Waiting for Issue acceptance evidence: " + acceptance_detail)
    if acceptance_state != "success":
        return Decision("failure", "Issue acceptance prerequisite not met: " + acceptance_detail)

    codeql_state = observation.codeql_evidence
    if codeql_state is not None and codeql_state[0] == "failure":
        return Decision("failure", codeql_state[1])
    runs = list(observation.check_runs)
    missing: list[str] = []
    pending: list[str] = []
    failed: list[str] = []
    for name in REQUIRED_CHECKS:
        if name == "CodeQL" and codeql_state is not None and codeql_state[0] == "pending":
            pending.append(name)
            continue
        run = latest_check(runs, name)
        if run is None:
            missing.append(name)
            continue
        if run.get("status") != "completed":
            pending.append(name)
            continue
        conclusion = str(run.get("conclusion") or "")
        if conclusion == "success":
            continue
        if conclusion in HARD_FAILURES:
            failed.append(f"{name}={conclusion}")
        else:
            pending.append(name)

    # Authority consolidation: Merge Readiness directly observes every current
    # blocker formerly summarized by the lightweight Governance Review status.
    # Consuming that derived status here duplicated authority and amplified one
    # defect into multiple red checks. The legacy status remains publishable
    # during cutover, but is no longer an input to the readiness decision.

    if failed:
        return Decision("failure", "Merge prerequisite failed: " + ", ".join(failed))
    if missing or pending:
        return Decision("pending", "Waiting for current-head checks: " + ", ".join(missing + pending))

    if observation.shared_open_prs:
        others = ", ".join(f"#{number}" for number in observation.shared_open_prs)
        return Decision("pending", f"Head is shared with open PR {others}; waiting for unique attribution.")

    if acceptance_detail.startswith("ACCEPTANCE_PRODUCTION_ONLY_PENDING"):
        # GitHub truncates a status description at 140 characters (see publish), so the distinction this exception
        # exists to preserve comes FIRST and must never be the part that is cut.
        return Decision(
            "success",
            "Issue acceptance NOT complete (production-only exception); "
            "required PR checks pass; main SonarCloud not assessed.",
        )
    # The required GitHub checks attest PR eligibility only. SonarCloud's target-branch
    # New Code baseline is a different scope, even when the candidate and merge trees match.
    return Decision(
        "success",
        "Required PR checks pass; main SonarCloud not assessed; "
        + review_disposition_phrase(_authority_state, _authority_detail)
        + ".",
    )


@dataclass(frozen=True)
class CompletionVerdict:
    """The authoritative answer to "is this candidate actually done".

    A worker session's own narrative -- a final report declaring success, a
    pushed commit, an opened PR, a passed local preflight -- carries no
    completion authority by itself. This function is that authority: it
    always re-derives the verdict from current hosted state via the same
    `evaluate()` Merge Readiness already uses, so a worker cannot make a
    mission "done" merely by asserting it, and repeating the assertion changes
    nothing about the verdict. There is deliberately no `claimed_done`
    parameter: completion cannot depend on self-report, so accepting one as
    an input this function then ignores would invite exactly the confusion
    this exists to prevent.
    """

    accepted: bool
    state: str
    reason: str


def evaluate_completion_claim(observation: ReadinessObservation) -> CompletionVerdict:
    """Evaluate completion from the same deterministic merge authority.

    Independent-review orchestration is advisory and cannot create a second,
    hidden completion gate. Authenticated findings remain enforced by the
    canonical unresolved-thread / CHANGES_REQUESTED checks in ``evaluate``.
    """

    decision = evaluate(observation)
    if decision.state != "success":
        return CompletionVerdict(False, "COMPLETION_REJECTED", decision.description)
    return CompletionVerdict(True, "COMPLETION_ACCEPTED", decision.description)


def decide(pr_number: int) -> tuple[str, Decision] | None:
    pr = request_json("GET", f"pulls/{pr_number}")
    if not isinstance(pr, dict) or pr.get("state") != "open":
        return None

    head_sha = str((pr.get("head") or {}).get("sha") or "").strip()
    if not head_sha:
        return "", Decision("pending", "Waiting: current PR head SHA is unavailable.")

    observation = LiveReadinessObservation(pr_number, pr, head_sha)
    verdict = evaluate_completion_claim(observation)
    if verdict.accepted:
        proof = None
        if os.environ.get("HUNTER_GOVERNANCE_CUTOVER_STATE"):
            import hunter_governance_review_v2 as governance

            proof = governance.read_bound_trusted_outcome(REPO, TOKEN, head_sha, pr_number)
        return head_sha, Decision("success", verdict.reason, canonical_proof=proof)
    decision = evaluate(observation)
    return head_sha, Decision(decision.state, verdict.reason)


def decide_completion(pr_number: int) -> CompletionVerdict | None:
    """The real, PR-scoped counterpart to `evaluate_completion_claim`.

    Codex P1 (PR #530): a repo-wide search found no production caller of
    `evaluate_completion_claim` -- only the unit tests exercised it, so it
    could not actually reject any real worker's completion claim. This is
    that caller: it builds the same live observation `decide()` uses against
    a real GitHub PR and asks the completion question against it, so a
    worker (or a CI step) can run
    `python scripts/hunter_merge_readiness_v2.py completion <pr>` and get an
    answer that depends on nothing it asserted about its own work.
    """

    pr = request_json("GET", f"pulls/{pr_number}")
    if not isinstance(pr, dict) or pr.get("state") != "open":
        return None
    head_sha = str((pr.get("head") or {}).get("sha") or "").strip()
    if not head_sha:
        return CompletionVerdict(False, "COMPLETION_REJECTED", "current PR head SHA is unavailable")
    completion = evaluate_completion_claim(LiveReadinessObservation(pr_number, pr, head_sha))
    return completion


def _publication_guard() -> AbstractContextManager[Any]:
    """Consume the existing cutover authority at the actual status boundary.

    No configuration means the existing legacy deployment. Partial or unknown
    configuration fails closed. Successor activation is deliberately withheld:
    isolated publisher custody and canonical proof/nonce transport are not yet
    provisioned, and environment assertions cannot substitute for them.
    """
    from hunter.governance_cutover import CutoverAuthority, PublicationOwner

    state = os.environ.get("HUNTER_GOVERNANCE_CUTOVER_STATE", "")
    owner = os.environ.get("HUNTER_GOVERNANCE_CUTOVER_OWNER", "legacy")
    generation = os.environ.get("HUNTER_GOVERNANCE_CUTOVER_GENERATION", "")
    if not state:
        if owner != "legacy" or generation:
            raise ValueError("publication authority configuration is incomplete")
        return nullcontext()
    if owner != "legacy":
        raise ValueError("successor publication custody and canonical proof transport are not provisioned")
    if not re.fullmatch(r"[1-9][0-9]*", generation):
        raise ValueError("publication generation is missing or malformed")
    path = Path(state)
    if not path.is_absolute() or path.resolve() != path or not path.is_file():
        raise ValueError("publication authority path is unavailable or untrusted")
    details = path.stat()
    parent = path.parent.stat()
    if (
        details.st_uid != os.geteuid()
        or details.st_mode & 0o077
        or parent.st_uid != os.geteuid()
        or parent.st_mode & 0o022
    ):
        raise ValueError("publication authority custody is untrusted")
    return CutoverAuthority(path).publication_guard(PublicationOwner.LEGACY, int(generation))


def publish(sha: str, decision: Decision) -> None:
    if not sha:
        return
    with _publication_guard() as publication:
        _publish_status(sha, decision, publication=publication)


def _publish_status(sha: str, decision: Decision, *, publication: Any = None) -> None:
    if not sha:
        return
    if publication is not None:
        _publish_with_intent(sha, decision, publication, request_json, RUN_URL)
        return
    description = decision.description[:140]
    # GitHub caps statuses per SHA/context at 1000. A workflow run URL is
    # diagnostic metadata, not a reason to republish an unchanged verdict.
    # Never suppress a changed state or description: doing so could leave
    # stale success in place after a newly detected failure.
    # The combined-status endpoint returns only the latest entry per context,
    # avoiding full history pagination on long-lived heads.
    combined = request_json("GET", f"commits/{sha}/status")
    if not isinstance(combined, dict) or not isinstance(combined.get("statuses"), list):
        raise ValueError("Malformed combined commit status response")
    previous = next(
        (entry for entry in combined["statuses"] if isinstance(entry, dict) and entry.get("context") == CONTEXT),
        None,
    )
    if previous is not None and previous.get("state") == decision.state and previous.get("description") == description:
        print(f"{sha[:10]} {CONTEXT}: unchanged {decision.state} — publication skipped")
        return
    request_json(
        "POST",
        f"statuses/{sha}",
        {
            "state": decision.state,
            "context": CONTEXT,
            "description": description,
            "target_url": RUN_URL,
        },
    )
    print(f"{sha[:10]} {CONTEXT}: {decision.state} — {description}")


def _publish_with_intent(sha: str, decision: Decision, publication: Any, request: Any, run_url: str) -> None:
    """One existing status publisher; the Cutover record journals transport only."""

    def acknowledgement(row: Any, intent: Any) -> int | None:
        if not isinstance(row, dict):
            return None
        creator = row.get("creator") or {}
        if (
            not isinstance(creator, dict)
            or creator.get("login") != "github-actions[bot]"
            or creator.get("type") != "Bot"
            or any(row.get(name) != getattr(intent, name) for name in ("context", "state", "description", "target_url"))
            or type(row.get("id")) is not int
            or row["id"] < 1
        ):
            return None
        return row["id"]

    def readback(intent: Any) -> int | None:
        found: set[int] = set()
        for page in range(1, 11):
            rows = request("GET", f"commits/{intent.sha}/statuses?per_page=100&page={page}")
            if not isinstance(rows, list) or len(rows) > 100:
                raise ValueError("malformed publication readback")
            for row in rows:
                status_id = acknowledgement(row, intent)
                if status_id is not None:
                    found.add(status_id)
            if len(rows) < 100:
                if len(found) > 1:
                    raise ValueError("ambiguous publication readback")
                return next(iter(found)) if found else None
        raise ValueError("publication readback incomplete within bounded history")

    proof_digest = ""
    if decision.canonical_proof is not None:
        import hunter_governance_review_v2 as governance

        proof = decision.canonical_proof
        binding = proof.get("binding")
        if not isinstance(binding, dict) or binding.get("head_sha") != sha or binding.get("repository") != REPO:
            raise ValueError("canonical publication proof has different repository/HEAD")
        governance.verify_bound_outcome(proof, expected_binding=binding)
        current = governance.read_bound_trusted_outcome(REPO, TOKEN, sha, binding["pr"], expected_binding=binding)
        if current != proof:
            raise ValueError("canonical publication outcome changed before status IO")
        proof_digest = governance._canonical_digest(proof)
    elif publication.owner.value == "new":
        raise ValueError("successor publication requires canonical full-input outcome")
    publication.reconcile_unknown(readback)
    combined = request("GET", f"commits/{sha}/status")
    if not isinstance(combined, dict) or not isinstance(combined.get("statuses"), list):
        raise ValueError("malformed combined publication status")
    description = decision.description[:140]
    previous = next(
        (row for row in combined["statuses"] if isinstance(row, dict) and row.get("context") == CONTEXT), None
    )
    if previous is not None and previous.get("state") == decision.state and previous.get("description") == description:
        creator = previous.get("creator") or {}
        acknowledged = publication.authority.load().publication_intent
        same_proof = not proof_digest or (
            acknowledged is not None
            and acknowledged.proof_sha256 == proof_digest
            and acknowledged.sha == sha
            and acknowledged.status_id == previous.get("id")
            and acknowledgement(previous, acknowledged) == acknowledged.status_id
        )
        if (
            same_proof
            and isinstance(creator, dict)
            and creator.get("login") == "github-actions[bot]"
            and creator.get("type") == "Bot"
        ):
            return

    def write(intent: Any) -> int:
        if decision.canonical_proof is not None:
            if not isinstance(binding, dict):
                raise ValueError("canonical publication input binding unavailable")
            live = governance.capture_bound_pr(REPO, TOKEN, binding["pr"], sha, binding["control_sha"])
            if (
                any(binding[key] != value for key, value in live.items())
                or governance._live_bound_contract(binding, TOKEN) != binding["contract_identity"]
            ):
                raise ValueError("canonical inputs moved at final publication boundary")
        payload = {name: getattr(intent, name) for name in ("context", "state", "description", "target_url")}
        response = request("POST", f"statuses/{intent.sha}", payload)
        status_id = acknowledgement(response, intent)
        if status_id is None:
            raise ValueError("publication response does not match exact writer and nonce")
        return status_id

    publication.publish(
        sha=sha,
        context=CONTEXT,
        state=decision.state,
        description=description,
        target_url=run_url,
        proof_sha256=proof_digest,
        readback=readback,
        write=write,
    )


def open_pull_requests() -> tuple[int, ...]:
    numbers: list[int] = []
    page = 1
    while True:
        batch = request_json("GET", f"pulls?state=open&base=main&per_page=100&page={page}")
        if not isinstance(batch, list):
            raise RuntimeError("Open PR listing did not return a list")
        numbers.extend(int(pr["number"]) for pr in batch if isinstance(pr, dict) and pr.get("number"))
        if len(batch) < 100:
            return tuple(sorted(set(numbers)))
        page += 1


def event_payload() -> dict[str, Any]:
    path = os.environ.get("GITHUB_EVENT_PATH") or ""
    if not path:
        return {}
    try:
        with open(path, encoding="utf-8") as handle:
            payload = json.load(handle)
    except (OSError, json.JSONDecodeError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _producer_handoff_prs(event: dict[str, Any]) -> tuple[int, ...]:
    """Return the affected PRs a default-branch producer run authenticated for us.

    The producer (Governance Reconcile / Issue Agent Knowledge) publishes a
    digest-bound handoff artifact naming the PRs it reconciled. We list that run's
    artifacts, download the unique unexpired handoff, and authenticate it with the
    canonical verifier. Any failure returns an empty set (fail closed): the bounded
    scheduled sweep remains recovery, and no global sweep is ever performed here.
    """
    source = readiness_handoff.handoff_source(event, repository=REPO, event_name=os.environ.get("GITHUB_EVENT_NAME"))
    if source is None:
        return ()
    run_id, attempt, *_ = source
    try:
        listed = request_json("GET", f"actions/runs/{run_id}/artifacts?per_page=100")
    except (transport.GitHubRequestError, RuntimeError, ValueError):
        return ()
    if not isinstance(listed, dict) or not isinstance(listed.get("artifacts"), list):
        return ()
    expected = readiness_handoff.handoff_artifact_name(run_id, attempt)
    matches = [
        item
        for item in listed["artifacts"]
        if isinstance(item, dict) and item.get("name") == expected and not item.get("expired") and item.get("id")
    ]
    if len(matches) != 1:
        return ()
    artifact_id = matches[0]["id"]
    try:
        archive = transport.request_rest_bytes(
            url=f"https://api.github.com/repos/{REPO}/actions/artifacts/{artifact_id}/zip",
            token=TOKEN,
            what=f"GET artifact {artifact_id}",
        )
    except (transport.GitHubRequestError, ValueError):
        return ()
    numbers = readiness_handoff.select_handoff_pull_requests(
        event, listed, archive, repository=REPO, event_name=os.environ.get("GITHUB_EVENT_NAME")
    )
    return numbers


def _log_workflow_source(event: dict[str, Any]) -> None:
    """Bounded diagnostic attribution only; this record is not evidence or authority."""
    workflow_run = event.get("workflow_run")
    if os.environ.get("GITHUB_EVENT_NAME") != "workflow_run" or not isinstance(workflow_run, dict):
        return

    def positive_id(value: object) -> int | None:
        return value if type(value) is int and 0 < value < 2**63 else None

    producer_codes = {
        "CI": "ci",
        "Dependency review": "dependency_review",
        GOVERNANCE_RECONCILE_WORKFLOW: "governance_reconcile",
        "Hunter / Issue Agent Knowledge": "issue_agent_knowledge",
        "Hunter / Pre-PR Preflight": "pre_pr_preflight",
        "Hunter / Trusted Preflight Upgrade": "trusted_preflight_upgrade",
        "CodeQL default setup bridge": "codeql_bridge",
    }
    conclusion_codes = {
        "success",
        "failure",
        "cancelled",
        "skipped",
        "timed_out",
        "neutral",
        "action_required",
        "startup_failure",
        "stale",
    }
    name = workflow_run.get("name")
    conclusion = workflow_run.get("conclusion")
    record = {
        "run_id": positive_id(workflow_run.get("id")),
        "attempt": positive_id(workflow_run.get("run_attempt")),
        "producer": producer_codes.get(name, "unknown") if isinstance(name, str) else "unknown",
        "conclusion": (conclusion if isinstance(conclusion, str) and conclusion in conclusion_codes else "unknown"),
    }
    # Candidate Admission consumes the selector stdout as pull request numbers.
    print("Readiness workflow source: " + json.dumps(record, sort_keys=True, separators=(",", ":")), file=sys.stderr)


def candidate_prs() -> tuple[int, ...]:
    event = event_payload()
    _log_workflow_source(event)
    review_event = os.environ.get("GITHUB_EVENT_NAME") in {"pull_request_review", "pull_request_review_comment"}
    pull = event.get("pull_request") or {}
    if isinstance(pull, dict) and pull.get("number"):
        number = int(pull["number"])
        if number <= 0:
            raise ValueError("invalid pull request identity")
        return (number,)

    issue = event.get("issue") or {}
    if isinstance(issue, dict) and issue.get("number") and issue.get("pull_request"):
        return (int(issue["number"]),)

    workflow_run = event.get("workflow_run") or {}
    if isinstance(workflow_run, dict):
        name = str(workflow_run.get("name") or "").strip()
        if name in {GOVERNANCE_RECONCILE_WORKFLOW, "Hunter / Issue Agent Knowledge"}:
            pull_requests = workflow_run.get("pull_requests") or []
            numbers = [int(item["number"]) for item in pull_requests if isinstance(item, dict) and item.get("number")]
            if numbers:
                return tuple(sorted(set(numbers)))
            # Authoritative workflow event with empty PR list: never sweep. Carry
            # the affected PR identities through the producer's authenticated,
            # digest-bound handoff instead (DFF-063 event-driven refresh). Missing,
            # stale, forged or ambiguous handoffs fail closed to the scheduled sweep.
            return _producer_handoff_prs(event)
        numbers = [
            int(item["number"])
            for item in workflow_run.get("pull_requests") or []
            if isinstance(item, dict) and item.get("number")
        ]
        if numbers:
            return tuple(sorted(set(numbers)))
        head_sha = str(workflow_run.get("head_sha") or "").strip()
        if head_sha:
            return open_prs_for_head(head_sha)

    if os.environ.get("GITHUB_EVENT_NAME") == "workflow_run":
        # A completion without a PR, a usable HEAD or a canonical handoff
        # does not authorize sweeping every open PR. Scheduled recovery stays separate.
        return ()

    if review_event:
        raise ValueError("review event has no pull request identity; refusing unbounded sweep")

    inputs = event.get("inputs") or {}
    if isinstance(inputs, dict) and inputs.get("pr_number"):
        return (int(inputs["pr_number"]),)

    # Scheduled recovery and other unbounded triggers: sweep all open PRs.
    return open_pull_requests()


def owner_merge_guard(pr_number: int) -> CompletionVerdict:
    """Fail closed unless the operator's intended local state is exactly the PR head.

    Hosted readiness cannot observe unpushed local work.  This guard therefore sits
    at the owner merge boundary: clean worktree, local HEAD, remote branch HEAD and
    GitHub PR HEAD must all describe one immutable candidate.
    """

    def git(*args: str) -> str:
        return subprocess.run(("git", *args), cwd=ROOT, check=True, text=True, capture_output=True).stdout.strip()

    try:
        if git("status", "--porcelain"):
            return CompletionVerdict(False, "HEAD_DIVERGENCE", "worktree contains uncommitted intended changes")
        local_head = git("rev-parse", "HEAD")
        branch = git("branch", "--show-current")
        if not branch:
            return CompletionVerdict(False, "HEAD_DIVERGENCE", "detached HEAD has no merge-intent branch")
        remote_rows = git("ls-remote", "--heads", "origin", f"refs/heads/{branch}").splitlines()
        remote_head = remote_rows[0].split()[0] if remote_rows else ""
    except (subprocess.CalledProcessError, IndexError) as exc:
        return CompletionVerdict(False, "HEAD_DIVERGENCE", f"local/remote head evidence unavailable: {exc}")

    try:
        auth_token = subprocess.run(
            ("gh", "auth", "token"),
            cwd=ROOT,
            check=True,
            text=True,
            capture_output=True,
        ).stdout.strip()
        if not auth_token:
            raise subprocess.CalledProcessError(1, ("gh", "auth", "token"))
        pr = transport.request_rest_json(
            url=f"https://api.github.com/repos/{REPO}/pulls/{pr_number:d}",
            method="GET",
            headers={},
            data=None,
            token=auth_token,
            what="GET owner merge guard PR head",
        )
    except (subprocess.CalledProcessError, transport.GitHubRequestError) as exc:
        return CompletionVerdict(
            False, "HEAD_DIVERGENCE", f"PR head evidence unavailable through authenticated gh: {exc}"
        )
    if not isinstance(pr, dict) or pr.get("state") != "open":
        return CompletionVerdict(False, "HEAD_DIVERGENCE", "target PR is not open")
    pr_head = str((pr.get("head") or {}).get("sha") or "").strip()
    if not remote_head or not pr_head or len({local_head, remote_head, pr_head}) != 1:
        return CompletionVerdict(
            False,
            "HEAD_DIVERGENCE",
            f"intended local HEAD, remote branch HEAD and PR HEAD are not identical ({local_head[:10]}, {remote_head[:10] or 'missing'}, {pr_head[:10] or 'missing'})",
        )
    # HGCC-1 at the owner merge boundary: independently verify current-head
    # required checks and publisher IDs against the live GitHub contract.
    from hunter_github_contract import observe_contract, verify_required_checks

    try:
        contract = observe_contract(
            REPO, get=lambda path: request_json("GET", path.removeprefix(f"repos/{REPO}/"), token=auth_token)
        )
        checks_ok, checks_reason = verify_required_checks(
            contract,
            all_check_runs(pr_head, token=auth_token),
            target_ref="refs/heads/main",
            statuses=paged(f"commits/{pr_head}/statuses", token=auth_token),
        )
    except (ValueError, TypeError, KeyError, transport.GitHubUnavailable, transport.GitHubRequestError) as exc:
        return CompletionVerdict(False, "MERGE_NOT_READY", f"HGCC-1 indeterminate: {exc}")
    if not checks_ok:
        return CompletionVerdict(False, "MERGE_NOT_READY", f"HGCC-1: {checks_reason}")

    # Reuse the official CLI credential for every read in this one decision.
    # No environment export or global token replacement; sibling requests and
    # all exit/error paths retain their original credential context.
    evidence_scope = _OWNER_EVIDENCE_TOKEN.set(auth_token)
    try:
        readiness = decide_completion(pr_number)
    finally:
        _OWNER_EVIDENCE_TOKEN.reset(evidence_scope)
    # M4: completion re-reads the live PR. A successful decision for a newer
    # head must never authorize merging the earlier local/remote candidate.
    try:
        current_pr = request_json("GET", f"pulls/{pr_number}", token=auth_token)
    except (transport.GitHubUnavailable, transport.GitHubRequestError) as exc:
        return CompletionVerdict(False, "HEAD_DIVERGENCE", f"final PR head unavailable: {exc}")
    current_head = (
        str((current_pr.get("head") or {}).get("sha") or "").strip()
        if isinstance(current_pr, dict) and current_pr.get("state") == "open"
        else ""
    )
    if current_head != local_head:
        return CompletionVerdict(False, "HEAD_DIVERGENCE", "PR head changed during live merge decision")
    if readiness is None or not readiness.accepted:
        reason = "merge readiness is unavailable" if readiness is None else readiness.reason
        return CompletionVerdict(False, "MERGE_NOT_READY", reason)
    return CompletionVerdict(
        True, "OWNER_MERGE_GUARD_ACCEPTED", f"exact intended head {local_head} is clean, pushed and merge-ready"
    )


def main() -> int:
    if len(sys.argv) >= 3 and sys.argv[1] == "owner-merge-guard":
        try:
            verdict = owner_merge_guard(int(sys.argv[2]))
        except (ValueError, transport.GitHubUnavailable) as exc:
            print(f"HEAD_DIVERGENCE: {exc}", file=sys.stderr)
            return 1
        print(f"{verdict.state}: {verdict.reason}")
        return 0 if verdict.accepted else 1

    if len(sys.argv) >= 3 and sys.argv[1] == "completion":
        try:
            pr_number = int(sys.argv[2])
        except ValueError:
            print("usage: hunter_merge_readiness_v2.py completion <pr-number>", file=sys.stderr)
            return 2
        try:
            verdict = decide_completion(pr_number)
        except transport.GitHubUnavailable as exc:
            print(f"Completion evidence unavailable: {exc}", file=sys.stderr)
            return 1
        if verdict is None:
            print(f"PR #{pr_number} is not open; no completion verdict applies.")
            return 1
        print(f"{verdict.state}: {verdict.reason}")
        return 0 if verdict.accepted else 1

    try:
        numbers = candidate_prs()
    except transport.GitHubUnavailable as exc:
        print(f"Readiness infrastructure unavailable: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"Readiness controller failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1

    print(f"Reconciling PRs: {list(numbers)}")
    failures = 0
    for number in numbers:
        try:
            result = decide(number)
            if result is None:
                continue
            sha, decision = result
            publish(sha, decision)
        except transport.GitHubUnavailable as exc:
            failures += 1
            print(f"PR #{number} readiness infrastructure unavailable: {exc}", file=sys.stderr)
        except Exception as exc:
            failures += 1
            print(f"PR #{number} readiness failed: {type(exc).__name__}: {exc}", file=sys.stderr)
            # A malformed evidence payload must supersede any prior successful
            # status on the current head. Recover the head independently from
            # the PR endpoint, never from the failed observation.
            try:
                current = request_json("GET", f"pulls/{number}")
                head = (current.get("head") or {}).get("sha") if isinstance(current, dict) else None
                if (
                    isinstance(current, dict)
                    and current.get("state") == "open"
                    and isinstance(head, str)
                    and len(head) == 40
                    and all(ch in "0123456789abcdefABCDEF" for ch in head)
                ):
                    publish(head, Decision("pending", f"Readiness evidence invalid: {type(exc).__name__}"))
            except Exception as recovery_exc:
                print(f"PR #{number} fail-closed publication unavailable: {recovery_exc}", file=sys.stderr)
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
