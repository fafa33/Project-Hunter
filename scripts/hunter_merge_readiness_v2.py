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
from collections.abc import Callable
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
RUN_URL = os.environ.get("RUN_URL") or ""


@dataclass(frozen=True)
class Decision:
    state: str
    description: str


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
    from hunter_governance_review_v2 import REVIEW_NOT_STARTED

    if orchestration_state == REVIEW_NOT_STARTED or orchestration_state in NON_RED_REVIEW_STATES:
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
        from hunter_governance_review_v2 import REVIEW_NOT_STARTED

        if token_of((REVIEW_NOT_STARTED,)) is not None:
            return "independent review not started"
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
        token=TOKEN if token is None else token,
        what=f"{method} {path}",
    )


def graphql_json(query: str, variables: dict[str, Any]) -> Any:
    return transport.request_graphql_json(
        url="https://api.github.com/graphql",
        headers={},
        query=query,
        variables=variables,
        token=TOKEN,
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
    expected_total: int | None = None
    observed_ids: set[int] = set()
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
        if "total_count" in payload:
            total = payload["total_count"]
            if type(total) is not int or total < 0 or (page > 1 and total != expected_total):
                raise ValueError("Inconsistent GitHub check-runs count")
            expected_total = total
        elif expected_total is not None:
            raise ValueError("Missing GitHub check-runs count on a subsequent page")
        if expected_total is not None:
            for run in batch:
                run_id = run.get("id")
                if type(run_id) is not int or run_id < 1 or run_id in observed_ids:
                    raise ValueError("Malformed or repeated GitHub check-run identity")
                observed_ids.add(run_id)
            if len(runs) + len(batch) > expected_total:
                raise ValueError("GitHub check-runs exceed declared total")
        runs.extend(batch)
        if len(batch) < 100:
            if expected_total is not None and len(runs) != expected_total:
                raise ValueError("Incomplete GitHub check-runs snapshot")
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


def knowledge_receipt_check_state(
    head_sha: str,
    pr_number: int,
    *,
    read_checks: Callable[[], tuple[dict[str, Any], ...]] | None = None,
) -> tuple[str, str]:
    """Read the one authenticated mutable receipt Check Run for this exact PR/head."""
    try:
        checks = list(read_checks()) if read_checks is not None else all_check_runs(head_sha)
        return knowledge_receipt_check_bound(checks, pr_number, head_sha)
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
        repository = data.get("repository") if isinstance(data, dict) else None
        pull = repository.get("pullRequest") if isinstance(repository, dict) else None
        threads = pull.get("reviewThreads") if isinstance(pull, dict) else None
        nodes = threads.get("nodes") if isinstance(threads, dict) else None
        page_info = threads.get("pageInfo") if isinstance(threads, dict) else None
        if (
            not isinstance(nodes, list)
            or not isinstance(page_info, dict)
            or type(page_info.get("hasNextPage")) is not bool
        ):
            raise ValueError("Current review-thread evidence unavailable or malformed")
        for node in nodes:
            if (
                not isinstance(node, dict)
                or not isinstance(node.get("id"), str)
                or not node["id"]
                or type(node.get("isResolved")) is not bool
            ):
                raise ValueError("Current review-thread evidence unavailable or malformed")
            if not node["isResolved"]:
                unresolved.append(node["id"])
        if not page_info["hasNextPage"]:
            return tuple(unresolved)
        next_cursor = page_info.get("endCursor")
        if not isinstance(next_cursor, str) or not next_cursor or next_cursor == cursor:
            raise ValueError("Review-thread pagination evidence unavailable")
        cursor = next_cursor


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


def candidate_admission_state(head_sha: str, pr_number: int, prepare_review: bool = False) -> tuple[str, str]:
    """Read canonical candidate-admission proof directly, without a derived status hop."""
    import hunter_governance_review_v2 as governance

    try:
        return governance.candidate_admission(
            REPO, TOKEN, head_sha, pr_number, **({"prepare_review": True} if prepare_review else {})
        )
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
    """Report exact-head independent-review diagnostics without granting merge authority.

    The canonical verifier owns structured review evidence. Provider completion
    alone is not clearance; the caller checks admission, Knowledge Receipt, and
    authenticated findings separately before it can report readiness.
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
        if orchestration_state == "REVIEW_COMPLETED_NO_AUTHORITY":
            return (
                "success",
                f"{orchestration_state}: review completed without approval authority; {orchestration_detail}",
            )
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
    def review_authority(self) -> tuple[str, str] | None: ...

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
    review_authority: tuple[str, str] | None = None
    candidate_admission: tuple[str, str] = ("success", "")
    issue_acceptance: tuple[str, str] = ("success", "")
    check_runs: tuple[dict[str, Any], ...] = ()
    codeql_evidence: tuple[str, str] | None = None
    governance_status: dict[str, Any] | None = None
    shared_open_prs: tuple[int, ...] = ()


class LiveReadinessObservation:
    """Observation that reads each signal from GitHub only when consulted."""

    def __init__(
        self,
        pr_number: int,
        pr: dict[str, Any],
        head_sha: str,
        *,
        check_token: str = "",
        collect_review_diagnostics: bool = True,
    ) -> None:
        self._pr_number = int(pr_number)
        self._pr = pr
        self._head_sha = head_sha
        self._check_token = check_token
        self._collect_review_diagnostics = collect_review_diagnostics
        self.codeql_publisher_id: int | None = None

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
        return knowledge_receipt_check_state(self._head_sha, self._pr_number, read_checks=lambda: self.check_runs)

    @cached_property
    def review_authority(self) -> tuple[str, str]:
        if not self._collect_review_diagnostics:
            # Final decisions still require live review blockers, Knowledge,
            # admission and all pinned checks. Advisory provider status has no veto.
            return "not_collected", ""
        return review_authority_state(
            self._head_sha,
            self._pr_number,
            observed_review_blockers=(self.unresolved_review_threads, self.changes_requested),
        )

    @cached_property
    def candidate_admission(self) -> tuple[str, str]:
        return candidate_admission_state(self._head_sha, self._pr_number)

    @cached_property
    def review_admission(self) -> tuple[str, str]:
        return candidate_admission_state(self._head_sha, self._pr_number, True)

    @cached_property
    def issue_acceptance(self) -> tuple[str, str]:
        return issue_acceptance_state(self._head_sha, self._pr_number)

    @cached_property
    def check_runs(self) -> tuple[dict[str, Any], ...]:
        return tuple(all_check_runs(self._head_sha, **({"token": self._check_token} if self._check_token else {})))

    def required_codeql_runs(self) -> tuple[dict[str, Any], ...]:
        """Selected required App only; native security veto still uses full snapshot."""
        publisher = self.codeql_publisher_id
        if publisher is None:
            # Preliminary automatic readiness observes the real native source
            # first. The final decision pins this from the live native contract.
            publisher = (
                codeql_bridge.NATIVE_APP
                if codeql_bridge._latest(list(self.check_runs), codeql_bridge.NATIVE_APP, self._head_sha)
                else codeql_bridge.ACTIONS_APP
            )
        return tuple(
            row
            for row in self.check_runs
            if row.get("head_sha") == self._head_sha
            and isinstance(row.get("app"), dict)
            and row["app"].get("id") == publisher
        )

    @cached_property
    def codeql_evidence(self) -> tuple[str, str] | None:
        checks = list(self.check_runs)
        native = codeql_bridge._latest(checks, codeql_bridge.NATIVE_APP, self._head_sha)
        bridge = codeql_bridge._latest(checks, codeql_bridge.ACTIONS_APP, self._head_sha)
        if native:
            state, detail = codeql_bridge.native_verdict(native)
            if state != "success" or self.codeql_publisher_id in (None, codeql_bridge.NATIVE_APP):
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


def evaluate(observation: ReadinessObservation, *, prepare_draft: bool = False) -> Decision:
    """Canonical merge-readiness decision over current GitHub state.

    This is the only merge-readiness definition in the repository. It consumes
    current state only: no process history, PR prose, or agent-supplied claim is
    an input.
    """

    if observation.draft and not prepare_draft:
        return Decision("pending", "Waiting for Ready for Review (PR is Draft).")

    mergeable = observation.mergeable
    if mergeable is False:
        return Decision("failure", "Merge conflict detected; update or resolve the branch.")
    if mergeable is None:
        return Decision("pending", "Waiting for GitHub to resolve current mergeability.")

    from hunter_governance_review_v2 import check_reviewer_dispositions

    dispositions_ok, detail = check_reviewer_dispositions(REVIEWER_DISPOSITIONS_PATH)
    if not dispositions_ok:
        return Decision("failure", detail)

    if observation.unresolved_review_threads:
        return Decision("failure", f"Unresolved review threads remain: {len(observation.unresolved_review_threads)}.")

    if observation.changes_requested:
        return Decision("failure", "Changes requested by: " + ", ".join(observation.changes_requested))

    # ADR 0039 L11 (Issue #527): the fast-path Knowledge Receipt obligation. A confirmed finding
    # whose thread was resolved without ever producing a receipt fails closed here; a legacy PR or
    # one with no verified applicable obligation is "success" because the trusted producer itself
    # published that verdict -- this consumer never invents or re-derives it.
    # The learning receipt is a final readiness obligation. It cannot be
    # required merely to let the independent review begin: a new Draft has not
    # yet produced review findings to learn from. The Ready transition still
    # owes signed ingress, exact proof, native security, and existing findings.
    if not prepare_draft:
        receipt_state, receipt_detail = observation.knowledge_receipt
        if receipt_state == "pending":
            return Decision("pending", "Waiting for the Knowledge Receipt verdict: " + receipt_detail)
        if receipt_state != "success":
            return Decision("failure", "Knowledge Receipt obligation not satisfied: " + receipt_detail)

    # Independent-review orchestration is advisory defense-in-depth, not merge
    # authority. Provider silence, timeout, quota, or orchestration defects must
    # never park an otherwise-ready PR. Authenticated reviewer findings remain
    # fail-closed above through unresolved threads / CHANGES_REQUESTED state.

    admission_state, admission_detail = (
        observation.review_admission
        if prepare_draft and isinstance(observation, LiveReadinessObservation)
        else observation.candidate_admission
    )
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
        eligible = runs
        if name == "CodeQL" and isinstance(observation, LiveReadinessObservation):
            eligible = list(observation.required_codeql_runs())
        run = latest_check(eligible, name)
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
            _PRODUCTION_NOTICE + "; required PR checks pass; main SonarCloud not assessed.",
        )
    # The required GitHub checks attest PR eligibility only. SonarCloud's target-branch
    # New Code baseline is a different scope, even when the candidate and merge trees match.
    description = "Required PR checks pass; main SonarCloud not assessed"
    if isinstance(observation, StaticReadinessObservation) and observation.review_authority is not None:
        state, detail = observation.review_authority
        description += "; " + review_disposition_phrase(state, detail)
    return Decision("success", description)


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
    rejected_state: str = "pending"


def evaluate_completion_claim(observation: ReadinessObservation, *, prepare_draft: bool = False) -> CompletionVerdict:
    """Evaluate completion from the same deterministic merge authority.

    Independent-review orchestration is advisory and cannot create a second,
    hidden completion gate. Authenticated findings remain enforced by the
    canonical unresolved-thread / CHANGES_REQUESTED checks in ``evaluate``.
    """

    decision = evaluate(observation, prepare_draft=True) if prepare_draft else evaluate(observation)
    if decision.state != "success":
        return CompletionVerdict(False, "COMPLETION_REJECTED", decision.description, decision.state)
    return CompletionVerdict(True, "COMPLETION_ACCEPTED", decision.description)


def decide(
    pr_number: int, *, expected_base: str | None = None, observations: list[LiveReadinessObservation] | None = None
) -> tuple[str, Decision] | None:
    pr = request_json("GET", f"pulls/{pr_number}")
    if not isinstance(pr, dict) or pr.get("state") != "open":
        return None
    if expected_base is not None:
        base = pr.get("base")
        if not isinstance(base, dict) or (base.get("ref"), base.get("sha")) != ("main", expected_base):
            return None  # an old hosted controller may not decide for a new protected Base

    head_sha = str((pr.get("head") or {}).get("sha") or "").strip()
    if not head_sha:
        return "", Decision("pending", "Waiting: current PR head SHA is unavailable.")

    # Hosted publication and owner completion share the same evaluator.
    # Do not evaluate a negative or pending observation twice.
    live = LiveReadinessObservation(pr_number, pr, head_sha)
    if observations is not None:
        observations.append(live)
    return head_sha, evaluate(live)


def _open_main_revision(pr: object, *, prepare_draft: bool = False) -> tuple[str, str] | None:
    """An immutable (HEAD, Base) snapshot; Draft preparation is not merge."""
    if not isinstance(pr, dict) or pr.get("state") != "open":
        return None
    if pr.get("draft") is not False and not (prepare_draft and pr.get("draft") is True):
        return None
    head, base = pr.get("head"), pr.get("base")
    if not isinstance(head, dict) or not isinstance(base, dict) or base.get("ref") != "main":
        return None
    head_sha, base_sha = head.get("sha"), base.get("sha")
    if not isinstance(head_sha, str) or not isinstance(base_sha, str):
        return None
    if not all(re.fullmatch(r"[a-f0-9]{40}", sha) for sha in (head_sha, base_sha)):
        return None
    return head_sha, base_sha


_PRODUCTION_NOTICE = "Issue acceptance NOT complete (production-only exception)"


def _stage_description(number: int, base: str, production_only: bool = False) -> str:
    if production_only:
        return f"{_PRODUCTION_NOTICE} [rr4:{base}:{number}]"
    return f"Validating official Readiness receipt [rr4:{base}:{number}]"


def _ready_description(status_id: int, production_only: bool = False) -> str:
    if production_only:
        return f"{_PRODUCTION_NOTICE} [verified receipt:{status_id}]"
    return f"Ready for owner approval [verified receipt:{status_id}]"


def _receipt_source(statuses, latest, number, base, pending_id, production_only=False):
    rows = [s for s in statuses if s.get("context") == CONTEXT]
    if not rows or any(type(s.get("id")) is not int or s["id"] <= 0 for s in rows):
        return None
    rows.sort(key=lambda s: s["id"], reverse=True)
    if rows[0] != latest or len({s["id"] for s in rows}) != len(rows):
        return None
    if pending_id is None:
        if len(rows) < 2 or latest.get("state") != "success":
            return None
        stage = rows[1]
        if (
            latest.get("description") != _ready_description(stage["id"], production_only)
            or latest.get("target_url") != stage.get("target_url")
            or latest.get("url") != stage.get("url")
        ):
            return None
    else:
        if latest["id"] != pending_id:
            return None
        stage = latest
    if stage.get("state") != "pending" or stage.get("description") != _stage_description(number, base, production_only):
        return None
    return stage


# Keep the scoped ruleset reader out of child process environments.
_RULESET_READER = os.environ.pop("HUNTER_HGCC_READ_TOKEN", "")


def _ruleset_get(path: str, token: str) -> Any:
    prefix = f"repos/{REPO}/"
    relative = path.removeprefix(prefix)
    if not path.startswith(prefix) or not re.fullmatch(
        r"rulesets(?:/[1-9][0-9]*|\?includes_parents=true&per_page=100&page=[1-9][0-9]*)", relative
    ):
        raise ValueError("Invalid HGCC ruleset endpoint")
    if _RULESET_READER and REPO == "fafa33/Project-Hunter" and _owner_receipt_run() is not None:
        token = _RULESET_READER
    return request_json("GET", relative, token=token)


def _merge_completion(
    pr_number: int,
    pr: dict[str, Any],
    head_sha: str,
    *,
    token: str,
    pending_publication_id: int | None = None,
    observed: LiveReadinessObservation | None = None,
    prepare_draft: bool = False,
) -> CompletionVerdict:
    """One OWNER-READY rule for the operator and the last pre-merge boundary."""
    from hunter_github_contract import native_codeql_required, observe_contract, required_checks, verify_required_checks

    if not token:
        return CompletionVerdict(False, "MERGE_NOT_READY", "Authenticated GitHub ruleset observer required")
    revision = _open_main_revision(pr, prepare_draft=prepare_draft)
    if revision is None or revision[0] != head_sha:
        return CompletionVerdict(False, "MERGE_NOT_READY", "Exact open PR HEAD and main Base unavailable")
    controller_sha = revision[1]
    # Only reuse an observation from this invocation and this exact PR snapshot.
    if (
        observed is not None
        and observed._pr_number == pr_number
        and observed._pr == pr
        and observed._head_sha == head_sha
        and token == TOKEN
    ):
        observation = observed
    else:
        observation = LiveReadinessObservation(
            pr_number, pr, head_sha, check_token=token, collect_review_diagnostics=False
        )

    def get(path: str) -> Any:
        return request_json("GET", path, **({"token": token} if token else {}))

    def status_receipt(status: dict[str, Any], app_id: int) -> bool:
        source = _receipt_source(
            history,
            status,
            pr_number,
            controller_sha,
            pending_publication_id,
            readiness.reason.startswith(_PRODUCTION_NOTICE),
        )
        if source is None:
            return False
        return readiness_handoff.verify_owner_status_receipt(
            source,
            app_id,
            repository=REPO,
            pr_number=pr_number,
            head_sha=head_sha,
            controller_sha=controller_sha,
            get=get,
            get_bytes=lambda path: transport.request_rest_bytes(
                url=f"https://api.github.com/repos/{REPO}/{path}", token=token, what="GET readiness receipt"
            ),
        )

    try:
        contract = observe_contract(REPO, get=lambda path: _ruleset_get(path, token), require_current_details=True)
        pins = required_checks(contract, target_ref="refs/heads/main")
        native_codeql = native_codeql_required(contract, target_ref="refs/heads/main")
        if native_codeql:
            observation.codeql_publisher_id = codeql_bridge.NATIVE_APP
        elif pins.get("CodeQL") is not None:
            observation.codeql_publisher_id = pins["CodeQL"]
        else:
            return CompletionVerdict(False, "MERGE_NOT_READY", "Canonical native CodeQL protection unavailable")
        readiness = (
            evaluate_completion_claim(observation, prepare_draft=True)
            if prepare_draft
            else evaluate_completion_claim(observation)
        )
        if not readiness.accepted:
            return readiness
        history = paged(f"commits/{head_sha}/statuses", token=token)
        ok, reason = verify_required_checks(
            contract,
            list(observation.check_runs),
            target_ref="refs/heads/main",
            statuses=history,
            exclude_context=CONTEXT if prepare_draft else None,
            pending_publication_id=pending_publication_id,
            expected_head=head_sha,
            readiness_provenance=status_receipt,
        )
        # The actual native main rules need not name our derived Readiness
        # context. Preserve the existing authenticated receipt and exact
        # publisher requirement directly, without inventing a native pin or
        # making the proof producer dependent on a disabled second gate.
        if ok and not prepare_draft and pins.get(CONTEXT) is None:
            rows = [item for item in history if isinstance(item, dict) and item.get("context") == CONTEXT]
            if (
                not rows
                or any(type(item.get("id")) is not int or item["id"] <= 0 for item in rows)
                or not status_receipt(max(rows, key=lambda item: item["id"]), codeql_bridge.ACTIONS_APP)
            ):
                return CompletionVerdict(False, "MERGE_NOT_READY", "Readiness publisher receipt unavailable")
    except (ValueError, TypeError, KeyError, RuntimeError) as exc:
        return CompletionVerdict(False, "MERGE_NOT_READY", f"HGCC-1 indeterminate: {type(exc).__name__}")
    if not ok:
        return CompletionVerdict(False, "MERGE_NOT_READY", f"HGCC-1: {reason}")
    if prepare_draft:
        return CompletionVerdict(True, "CODE_ADMITTED", readiness.reason)
    if pending_publication_id is not None:
        return CompletionVerdict(True, "PUBLICATION_VERIFIED", "Receipt and live gates verified")
    return CompletionVerdict(True, "OWNER_READY", f"Exact HEAD {head_sha}; live gates and publisher proof verified")


def decide_completion(pr_number: int) -> CompletionVerdict | None:
    """Revalidate the same gates and receipt used to publish the hosted success."""
    pr = request_json("GET", f"pulls/{pr_number}")
    if not isinstance(pr, dict) or pr.get("state") != "open":
        return None
    revision = _open_main_revision(pr)
    if revision is None:
        return CompletionVerdict(False, "COMPLETION_REJECTED", "Exact open PR HEAD and main Base unavailable")
    verdict = _merge_completion(pr_number, pr, revision[0], token=TOKEN)
    if verdict.accepted:
        try:
            final = request_json("GET", f"pulls/{pr_number}", token=TOKEN)
        except (transport.GitHubUnavailable, transport.GitHubRequestError):
            return CompletionVerdict(False, "HEAD_DIVERGENCE", "Final PR revision unavailable")
        if _open_main_revision(final) != revision or final.get("mergeable") is not True:
            return CompletionVerdict(False, "HEAD_DIVERGENCE", "PR HEAD or main Base changed during evaluation")
    return verdict


def publish(
    sha: str,
    decision: Decision,
    *,
    refresh_receipt: bool = False,
    expected_pr: tuple[int, str] | None = None,
    receipt_run: dict[str, Any] | None = None,
    observed: LiveReadinessObservation | None = None,
) -> dict[str, Any] | None:
    if not sha:
        return None
    receipt_bound = expected_pr is not None and decision.state == "success"
    target_url = RUN_URL
    if receipt_bound:
        if receipt_run is None:
            raise ValueError("Readiness publication requires the exact producing attempt")
        target_url = readiness_handoff.owner_status_run_url(REPO, receipt_run["run_id"], receipt_run["run_attempt"])
    production_only = decision.description.startswith(_PRODUCTION_NOTICE)
    if decision.state == "success" and not receipt_bound and production_only:
        # Legacy diagnostic callers must preserve the warning without authorizing a merge.
        decision = Decision("pending", _PRODUCTION_NOTICE + "; awaiting verified receipt")
    if decision.state == "success" and not receipt_bound:
        raise ValueError("Unbound Readiness success refused")
    description = decision.description[:140]
    if receipt_bound and expected_pr is not None:
        description = _stage_description(*expected_pr, production_only)
        decision = Decision("pending", description)
    # GitHub caps statuses per SHA/context at 1000. A workflow run URL is
    # diagnostic metadata, not a reason to republish an unchanged verdict.
    # Never suppress a changed state or description: doing so could leave
    # stale success in place after a newly detected failure.
    # The combined-status endpoint returns only the latest entry per context,
    # avoiding full history pagination on long-lived heads.
    combined = request_json("GET", f"commits/{sha}/status")
    if not isinstance(combined, dict) or not isinstance(combined.get("statuses"), list):
        raise ValueError("Malformed combined commit status response")
    entries = [entry for entry in combined["statuses"] if isinstance(entry, dict) and entry.get("context") == CONTEXT]
    if len(entries) > 1:
        raise ValueError("Ambiguous combined Readiness status")
    previous = entries[0] if entries else None
    age = _status_age_seconds(previous) if receipt_bound and previous is not None else None
    if (
        receipt_bound
        and expected_pr is not None
        and previous is not None
        and type(previous.get("id")) is int
        and previous["id"] > 0
        and previous.get("state") in {"pending", "success"}
        and readiness_handoff.owner_status_origin(previous, REPO) is not None
        and (previous.get("description") == description or previous.get("state") == "success")
        and age is not None
        and 0 <= age < readiness_handoff.OWNER_RENEWAL_SECONDS
    ):
        number, base = expected_pr
        current = request_json("GET", f"pulls/{number}")
        if _open_main_revision(current) != (sha, base):
            return None
        staged = previous["state"] == "pending"
        try:
            verdict = _merge_completion(
                number,
                current,
                sha,
                token=TOKEN,
                pending_publication_id=previous["id"] if staged else None,
                observed=observed,
            )
        except (transport.GitHubUnavailable, transport.GitHubRequestError, ValueError, RuntimeError):
            verdict = CompletionVerdict(False, "MERGE_NOT_READY", "Evidence unavailable")
        if verdict.accepted and not staged and verdict.state == "OWNER_READY":
            return None
        if staged and verdict.accepted and verdict.state == "PUBLICATION_VERIFIED":
            snapshot = request_json("GET", f"commits/{sha}/status")
            matches = [s for s in snapshot["statuses"] if s.get("context") == CONTEXT]
            if matches != [previous] or _open_main_revision(request_json("GET", f"pulls/{number}")) != (sha, base):
                return None
            payload = {
                "state": "success",
                "context": CONTEXT,
                "description": _ready_description(previous["id"], production_only),
                "target_url": previous["target_url"],
            }
            result = request_json("POST", f"statuses/{sha}", payload)
            if (
                not isinstance(result, dict)
                or type(result.get("id")) is not int
                or result["id"] <= previous["id"]
                or any(result.get(k) != v for k, v in payload.items())
            ):
                raise ValueError("Readiness promotion not confirmed")
            return None
        if staged and not refresh_receipt:
            if not readiness_handoff.owner_receipt_is_missing(previous, REPO, lambda p: request_json("GET", p)):
                return None
    if (
        not receipt_bound
        and not refresh_receipt
        and previous is not None
        and previous.get("state") == decision.state
        and previous.get("description") == description
    ):
        print(f"{sha[:10]} {CONTEXT}: unchanged {decision.state} — publication skipped")
        return None
    if expected_pr is not None:
        pr_number, base_sha = expected_pr
        if _open_main_revision(request_json("GET", f"pulls/{pr_number}")) != (sha, base_sha):
            print(f"PR #{pr_number} changed before Readiness publication; no status written")
            return None
    published = request_json(
        "POST",
        f"statuses/{sha}",
        {
            "state": decision.state,
            "context": CONTEXT,
            "description": description,
            "target_url": target_url,
        },
    )
    print(f"{sha[:10]} {CONTEXT}: {decision.state} — {description}")
    if receipt_bound and not isinstance(published, dict):
        raise ValueError("Readiness status write returned no publication identity")
    return published if isinstance(published, dict) else None


def open_pull_requests() -> tuple[int, ...]:
    # The existing schedule is recovery only; a missing association never
    # authorizes this inventory. Keep the retired reconciler's bounded pages.
    numbers: set[int] = set()
    for page in range(1, 11):
        batch = request_json("GET", f"pulls?state=open&base=main&per_page=100&page={page}")
        if not isinstance(batch, list) or len(batch) > 100:
            raise RuntimeError("Open PR listing did not return a bounded list")
        for pr in batch:
            number = pr.get("number") if isinstance(pr, dict) else None
            if type(number) is not int or number <= 0 or number in numbers:
                raise RuntimeError("Open PR inventory is malformed or changed during pagination")
            numbers.add(number)
        if len(batch) < 100:
            return tuple(sorted(numbers))
    raise RuntimeError("Open PR inventory exceeded the bounded page budget")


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

    The sole remaining producer (Issue Agent Knowledge) publishes a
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


def _resolved_handoff_prs(event: dict[str, Any]) -> tuple[int, ...]:
    """Reuse the existing authenticated resolver ingress directly, in memory."""
    import hunter_resolution_reconcile_ingress as ingress

    run = event.get("workflow_run")
    repo = event.get("repository")
    if (
        not isinstance(run, dict)
        or not isinstance(repo, dict)
        or repo.get("full_name") != REPO
        or run.get("name") != ingress.RESOLVER_WORKFLOW
        or run.get("path") != ingress.RESOLVER_WORKFLOW_PATH
        or run.get("event") not in ingress.RESOLVER_EVENTS
        or run.get("head_branch") != repo.get("default_branch")
        or run.get("status") != "completed"
        or run.get("conclusion") != "success"
        or type(run.get("id")) is not int
        or run["id"] <= 0
        or type(run.get("run_attempt")) is not int
        or run["run_attempt"] <= 0
    ):
        return ()
    run_id, attempt = run["id"], run["run_attempt"]
    try:
        # No artifact -> no jobs lookup or wake. Authenticated bytes go
        # directly to the existing pure ingress, not a shell/temp-file bridge.
        artifacts = request_json("GET", f"actions/runs/{run_id}/artifacts?per_page=100")
        rows = artifacts.get("artifacts") if isinstance(artifacts, dict) else None
        if (
            not isinstance(rows, list)
            or artifacts.get("total_count") != len(rows)
            or len(rows) > 100
            or not all(isinstance(row, dict) for row in rows)
        ):
            return ()
        name = f"hunter-resolution-reconcile-{run_id}-{attempt}"
        matches = [row for row in rows if row.get("name") == name and row.get("expired") is False]
        if len(matches) != 1 or type(matches[0].get("id")) is not int or matches[0]["id"] <= 0:
            return ()
        jobs = request_json("GET", f"actions/runs/{run_id}/attempts/{attempt}/jobs?per_page=100")
        if not isinstance(jobs, dict):
            return ()
        archive = transport.request_rest_bytes(
            url=f"https://api.github.com/repos/{REPO}/actions/artifacts/{matches[0]['id']}/zip",
            token=TOKEN,
            what="GET exact resolver handoff",
        )
        return ingress.select_resolved_pull_requests(
            event,
            jobs,
            artifacts=artifacts,
            evidence=None,
            archive=archive,
            event_name=os.environ.get("GITHUB_EVENT_NAME"),
            repository=REPO,
        )
    except (transport.GitHubRequestError, RuntimeError, ValueError):
        return ()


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
        "Hunter / Issue Agent Knowledge": "issue_agent_knowledge",
        "Hunter / Issue Agent Reconcile": "issue_agent_resolution",
        "Hunter / Pre-PR Preflight": "pre_pr_preflight",
        "Hunter / Trusted Preflight Upgrade": "trusted_preflight_upgrade",
        "CodeQL": "native_codeql",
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
    if os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch":
        inputs = event.get("inputs")
        number = inputs.get("pr_number") if isinstance(inputs, dict) else None
        if type(number) not in (int, str) or not re.fullmatch(r"[1-9][0-9]*", str(number)):
            raise ValueError("Readiness dispatch requires one positive PR number")
        return (int(number),)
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
        if name and name not in {
            "CI",
            "Dependency review",
            "Hunter / Issue Agent Knowledge",
            "Hunter / Issue Agent Reconcile",
            "Hunter / Trusted Preflight Upgrade",
            "CodeQL",
            "CodeQL default setup bridge",
        }:
            # Unknown or retired producer cannot fall through to the generic
            # PR association/commit lookup. The live workflow has this same
            # event contract; historical artifacts confer no current authority.
            return ()
        if name == "CodeQL":
            # The native code-scanning rule is the security authority. Native
            # terminal evidence wakes this same evaluator, without rerunning a
            # bridge or analysis merely to mint an extra status.
            if (
                workflow_run.get("path") != "dynamic/github-code-scanning/codeql"
                or workflow_run.get("event") != "dynamic"
                or (workflow_run.get("head_repository") or {}).get("full_name") != REPO
            ):
                return ()
        if name == "Hunter / Issue Agent Reconcile":
            return _resolved_handoff_prs(event)
        if name == "Hunter / Trusted Preflight Upgrade":
            # The actual active proof source is PR-bound. Never turn ambiguous
            # or foreign evidence into a sweep or an admission request.
            if (
                workflow_run.get("path") != ".github/workflows/hunter-trusted-preflight-upgrade.yml"
                or workflow_run.get("event") != "pull_request_target"
                or (workflow_run.get("head_repository") or {}).get("full_name") != REPO
            ):
                return ()
            associations = workflow_run.get("pull_requests")
            if not isinstance(associations, list) or len(associations) != 1:
                return ()
            pr = associations[0]
            head = workflow_run.get("head_sha")
            if (
                not isinstance(pr, dict)
                or not isinstance(head, str)
                or not re.fullmatch(r"[a-f0-9]{40}", head)
                or (pr.get("head") or {}).get("sha") != head
                or (pr.get("base") or {}).get("ref") != "main"
            ):
                return ()
            number = pr.get("number")
            return (number,) if type(number) is int and number > 0 else ()
        if name == "Hunter / Issue Agent Knowledge":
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


def owner_merge_guard(pr_number: int, intended_worktree: Path | None = None) -> CompletionVerdict:
    """Fail closed unless the operator's intended local state is exactly the PR head.

    Hosted readiness cannot observe unpushed local work.  This guard therefore sits
    at the owner merge boundary: clean worktree, local HEAD, remote branch HEAD and
    GitHub PR HEAD must all describe one immutable candidate.
    """

    # The executable controller must come from the protected Base, while the
    # intended candidate is only an input. An owner/automation can invoke this
    # existing command from the candidate directory using the protected script.
    worktree = intended_worktree or Path.cwd()

    def git(*args: str, cwd: Path = worktree) -> str:
        return subprocess.run(("git", *args), cwd=cwd, check=True, text=True, capture_output=True).stdout.strip()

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
    revision = _open_main_revision(pr)
    if revision is None:
        return CompletionVerdict(False, "HEAD_DIVERGENCE", "Exact open PR HEAD and main Base unavailable")
    pr_head = revision[0]
    if not remote_head or len({local_head, remote_head, pr_head}) != 1:
        return CompletionVerdict(
            False,
            "HEAD_DIVERGENCE",
            f"intended local HEAD, remote branch HEAD and PR HEAD are not identical ({local_head[:10]}, {remote_head[:10] or 'missing'}, {pr_head[:10] or 'missing'})",
        )
    try:
        # Never let candidate code validate its own admission. The controller
        # identity is the independently observed protected main Base, not local
        # branch name, PR prose or a candidate-supplied claim.
        if git("rev-parse", "HEAD", cwd=ROOT) != revision[1] or git("status", "--porcelain", cwd=ROOT):
            return CompletionVerdict(
                False, "UNTRUSTED_CONTROLLER", "Owner guard must execute from the clean exact protected PR Base"
            )
    except (subprocess.CalledProcessError, OSError) as exc:
        return CompletionVerdict(False, "UNTRUSTED_CONTROLLER", f"Protected controller identity unavailable: {exc}")
    readiness = _merge_completion(pr_number, pr, pr_head, token=auth_token)
    if readiness is None or not readiness.accepted:
        reason = "merge readiness is unavailable" if readiness is None else readiness.reason
        return CompletionVerdict(False, "MERGE_NOT_READY", reason)

    # M4: completion re-reads the live PR. A successful decision for a newer
    # head must never authorize merging the earlier local/remote candidate.
    try:
        current_pr = request_json("GET", f"pulls/{pr_number}", token=auth_token)
    except (transport.GitHubUnavailable, transport.GitHubRequestError) as exc:
        return CompletionVerdict(False, "HEAD_DIVERGENCE", f"final PR head unavailable: {exc}")
    if _open_main_revision(current_pr) != revision or current_pr.get("mergeable") is not True:
        return CompletionVerdict(
            False, "HEAD_DIVERGENCE", "PR HEAD, main Base or mergeability changed during live merge decision"
        )
    return CompletionVerdict(
        True, "OWNER_MERGE_GUARD_ACCEPTED", f"exact intended head {local_head} is clean, pushed and merge-ready"
    )


def _owner_receipt_run() -> dict[str, Any] | None:
    """Only the existing main Readiness job may produce a receipt artifact."""
    event = os.environ.get("GITHUB_EVENT_NAME")
    if os.environ.get("GITHUB_ACTIONS") != "true" or event not in readiness_handoff.OWNER_EVENTS:
        return None
    run = os.environ.get("GITHUB_RUN_ID", "")
    attempt = os.environ.get("GITHUB_RUN_ATTEMPT", "")
    revision = os.environ.get("GITHUB_WORKFLOW_SHA", "")
    expected = f"{REPO}/{readiness_handoff.OWNER_WORKFLOW_PATH}@refs/heads/main"
    if (
        not REPO
        or os.environ.get("GITHUB_REPOSITORY") != REPO
        or os.environ.get("GITHUB_WORKFLOW_REF") != expected
        or os.environ.get("GITHUB_REF") != "refs/heads/main"
        or not re.fullmatch(r"[1-9][0-9]*", run)
        or not re.fullmatch(r"[1-9][0-9]*", attempt)
        or not re.fullmatch(r"[a-f0-9]{40}", revision)
        or RUN_URL != f"https://github.com/{REPO}/actions/runs/{run}"
    ):
        return None
    return {
        "schema": readiness_handoff.OWNER_SCHEMA,
        "repository": REPO,
        "run_id": int(run),
        "run_attempt": int(attempt),
        "controller_sha": revision,
        "receipts": [],
    }


def _append_owner_receipt(run: dict[str, Any], pr: int, head: str, status: dict[str, Any]) -> None:
    if (
        status.get("context") != CONTEXT
        or status.get("state") != "pending"
        or status.get("description")
        not in (_stage_description(pr, run["controller_sha"]), _stage_description(pr, run["controller_sha"], True))
        or status.get("target_url") != readiness_handoff.owner_status_run_url(REPO, run["run_id"], run["run_attempt"])
        or type(status.get("id")) is not int
        or status["id"] <= 0
        or not isinstance(status.get("description"), str)
        or not re.fullmatch(r"[a-f0-9]{40}", head)
    ):
        raise ValueError("Staged Readiness publication is not attributable to this exact execution")
    run["receipts"].append(
        {"pr": pr, "head_sha": head, "status_id": status["id"], "description": status["description"]}
    )


def _write_owner_receipt(run: dict[str, Any]) -> None:
    if not run["receipts"]:
        return
    if len(run["receipts"]) > 100:
        raise ValueError("Too many owner-readiness receipts in one execution")
    directory = Path(os.environ["RUNNER_TEMP"]).resolve(strict=True)
    file = directory / readiness_handoff.OWNER_FILE
    with file.open("x", encoding="utf-8") as stream:
        json.dump(run, stream, sort_keys=True, separators=(",", ":"))


def main() -> int:
    if len(sys.argv) >= 3 and sys.argv[1] == "owner-merge-guard":
        try:
            verdict = owner_merge_guard(int(sys.argv[2]), Path(sys.argv[3]).resolve() if len(sys.argv) > 3 else None)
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

    receipt_run = _owner_receipt_run()
    mutation_token = os.environ.pop("HUNTER_APP_MUTATION_TOKEN", "")
    if os.environ.get("GITHUB_ACTIONS") == "true" and receipt_run is None:
        print("Readiness publisher identity unavailable; publication refused", file=sys.stderr)
        return 1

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
            refresh = os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch"
            controller_sha = receipt_run["controller_sha"] if receipt_run is not None else None
            observations: list[LiveReadinessObservation] = []
            result = (
                decide(number, expected_base=controller_sha, observations=observations)
                if controller_sha is not None
                else decide(number)
            )
            if result is None:
                if refresh:
                    failures += 1
                    print(f"PR #{number} not current for this Readiness controller; no status written", file=sys.stderr)
                continue
            sha, decision = result
            if receipt_run is not None and observations and observations[0].draft and mutation_token:
                from hunter_candidate_admission import promote_verified_candidate

                observed = observations[0]
                admitted = _merge_completion(
                    number, observed._pr, sha, token=TOKEN, observed=observed, prepare_draft=True
                )
                if admitted.accepted:
                    confirmed = promote_verified_candidate(REPO, TOKEN, number, observed._pr, mutation_token)
                    if confirmed is None:
                        decision = Decision("pending", "Exact admitted Ready transition not confirmed")
                    else:
                        # Ready is review eligibility, never a merge-ready result.
                        # The existing ready_for_review event drives final evidence
                        # adjudication, including independent active-control review.
                        # No successful suite is rerun; the same proof is reused.
                        decision = Decision("pending", "Exact candidate promoted for review; final readiness pending")
                else:
                    decision = Decision(admitted.rejected_state, admitted.reason)
            if (
                receipt_run is not None
                and observations
                and not observations[0].draft
                and mutation_token
                and decision.state != "success"
            ):
                # Code-admission refusal independently revokes review eligibility,
                # even while a final Knowledge/acceptance result is pending.
                # A pending or failed final readiness verdict alone never demotes.
                # A successful final decision already checked stronger admission.
                observed = observations[0]
                review_state, review_reason = observed.review_admission
                if review_state == "failure":
                    from hunter_candidate_admission import demote_unadmitted_candidate

                    demote_unadmitted_candidate(REPO, TOKEN, number, observed._pr, mutation_token, review_reason)
                    if decision.state == "pending":
                        decision = Decision(
                            "failure", "Candidate review admission prerequisite not met: " + review_reason
                        )
            if receipt_run is not None and decision.state == "success":
                # Only intentional PR-scoped manual recovery refreshes an
                # unchanged legacy status that lacks an attributable receipt.
                # Revalidate the revision pair only when about to write.
                response = publish(
                    sha,
                    decision,
                    refresh_receipt=refresh,
                    expected_pr=(number, controller_sha),
                    receipt_run=receipt_run,
                    observed=observations[0] if observations else None,
                )
                if response is not None:
                    _append_owner_receipt(receipt_run, number, sha, response)
                elif refresh:
                    print(f"PR #{number} no new receipt staged; consult latest official status")
            else:
                publish(sha, decision)
        except transport.GitHubUnavailable as exc:
            failures += 1
            print(f"PR #{number} readiness infrastructure unavailable: {exc}", file=sys.stderr)
            # Do not amplify confirmed exhaustion into the next PR. The shared
            # transport owns the provider budget; no additional probe is made.
            if exc.last.quota_exhausted:
                break
        except Exception as exc:
            failures += 1
            print(f"PR #{number} readiness failed: {type(exc).__name__}: {exc}", file=sys.stderr)
            # A malformed evidence payload must supersede any prior successful
            # status on the current head. Recover the head independently from
            # the PR endpoint, never from the failed observation.
            try:
                current = request_json("GET", f"pulls/{number}")
                head = (current.get("head") or {}).get("sha") if isinstance(current, dict) else None
                base = current.get("base") if isinstance(current, dict) else None
                if (
                    isinstance(current, dict)
                    and current.get("state") == "open"
                    and (
                        receipt_run is None
                        or isinstance(base, dict)
                        and (base.get("ref"), base.get("sha")) == ("main", receipt_run["controller_sha"])
                    )
                    and isinstance(head, str)
                    and len(head) == 40
                    and all(ch in "0123456789abcdefABCDEF" for ch in head)
                ):
                    publish(head, Decision("pending", f"Readiness evidence invalid: {type(exc).__name__}"))
            except Exception as recovery_exc:
                print(f"PR #{number} fail-closed publication unavailable: {recovery_exc}", file=sys.stderr)
    if receipt_run is not None and receipt_run["receipts"]:
        # Declare the obligation before writing: an absent file must fail the
        # upload step even if writing the receipt itself raises.
        with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as output:
            print("receipt_required=true", file=output)
            if failures:
                print("partial_failure=true", file=output)
        _write_owner_receipt(receipt_run)
        receipt_path = Path(os.environ["RUNNER_TEMP"]) / readiness_handoff.OWNER_FILE
        if not receipt_path.is_file() or receipt_path.stat().st_size == 0:
            print("Required Readiness publication receipt missing", file=sys.stderr)
            return 1
        # The existing publication step succeeded for these rows. Upload them
        # before the workflow's last step reports any other PR's failure.
        return 0
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
