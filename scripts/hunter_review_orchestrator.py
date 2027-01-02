"""Trusted exact-head lifecycle state for Hunter PR review orchestration."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, NamedTuple
from urllib.parse import urlparse

import hunter_github_transport as transport
import hunter_pre_ready_review as pre_ready

CONTEXT_PREFIX = "Hunter Review Orchestration / PR #"
COLLECTOR_CONTEXT_PREFIX = "Hunter Reviewer Collector / PR #"
COLLECTOR_WORKFLOW_PATH = ".github/workflows/hunter-reviewer-collector.yml"
TRUSTED_STATUS_CREATOR = "github-actions[bot]"
ROOT = Path(__file__).resolve().parents[1]
POLICY_PATH = ROOT / "docs" / "CODE_WRITE_POLICY.json"
COLLECTOR_WORKFLOW = "hunter-reviewer-collector.yml"
# The unified Readiness publisher controls native Ready eligibility only.
# Immutable historical cycle evidence retains its original provenance. Do not
# grant the new publisher collector-proof authority merely by naming it.
ACTIVE_REVIEW_WORKFLOW = ".github/workflows/hunter-merge-readiness.yml"
TRUSTED_WORKFLOWS = frozenset(
    {
        ".github/workflows/hunter-governance-review.yml",
        ".github/workflows/hunter-governance-reconcile.yml",
    }
)
#: Run states GitHub reports for a dispatched run that has been accepted and has
#: not finished. A collector in one of these is alive, so re-dispatching it would
#: only duplicate work.
ACTIVE_RUN_STATES = frozenset({"queued", "in_progress", "waiting", "requested", "pending"})
#: A dead collector is re-dispatched, but never without bound: a cycle that keeps
#: failing must settle into a blocked pending state rather than dispatch forever.
MAX_COLLECTOR_DISPATCHES = 3
#: A dispatch GitHub has accepted is not listed instantly. Liveness is judged
#: only once the cycle is older than this, so an ordinary listing lag cannot be
#: mistaken for a dead collector and duplicate the dispatch.
COLLECTOR_LIVENESS_GRACE_SECONDS = 180
#: A correlated collector that is genuinely queued or in progress must not be
#: finalized as timed out merely because the nominal opportunity budget expired.
#: That budget starts at dispatch, so GitHub's queue delay is spent out of it while
#: the collector has not begun running, and the collector's own job lifetime
#: (``timeout-minutes``) is counted from when it starts -- publishing
#: REVIEW_TIMED_OUT in that window ends the opportunity while a live collector can
#: still publish a competing result for the same exact head. The cycle is therefore
#: given one further full budget window before a timeout becomes legitimate. That
#: bound is derived from the same canonical reviewer-chain budget and is checked
#: unconditionally, so the wait stays bounded at twice that budget whether the
#: liveness evidence reads active, dead, or cannot be read at all.
ACTIVE_COLLECTOR_GRACE_MULTIPLIER = 2
TERMINAL_NONBLOCKING_STATES = frozenset(
    {"REVIEW_TIMED_OUT", "REVIEWER_UNAVAILABLE", "POOL_EXHAUSTED", "REVIEW_COMPLETED_NO_AUTHORITY"}
)
#: Issue #574 / PR #576: the only terminal state a *collector* run may publish, from its own `collector-complete` step.
#: Every other cycle state is only believed when a governance/reconcile run published it (``TRUSTED_WORKFLOWS``).
COLLECTOR_PUBLISHABLE_STATES = frozenset({"REVIEWER_UNAVAILABLE", "REVIEW_COMPLETED_NO_AUTHORITY"})
#: Cycle states in which the exact-head opportunity is still open and may be finalized by the collector.
OPEN_CYCLE_STATES = frozenset({"WAITING_FOR_REVIEWER", "REVIEW_IN_PROGRESS", "FAILOVER_IN_PROGRESS"})
#: Identity of the collector receipt this module reads. Kept equal to ``hunter_reviewer_collector.SCHEMA`` by a test; it
#: cannot be imported here because the collector imports this module.
COLLECTOR_RESULTS_SCHEMA = "hunter.reviewer-collection.v1"
COLLECTOR_RESULTS_FILE = "reviewer-results.json"
COLLECTOR_RESULTS_MAX_BYTES = 1_048_576
#: Outcomes of an invocation that gave no review: the only ones that can exhaust a reviewer.
EXHAUSTED_OUTCOMES = frozenset({"timed_out", "unavailable", "unacknowledged", "completed_without_authority"})
_RECORD_POOL_FIELDS = (
    "priority",
    "ack_timeout_seconds",
    "review_timeout_seconds",
    "trigger_method",
    "evidence_parser",
    "retryable",
)
PENDING_STATES = frozenset({"WAITING_FOR_REVIEWER", "REVIEW_IN_PROGRESS", "FAILOVER_IN_PROGRESS", "POOL_EXHAUSTED"})

#: Issue #461 / PR #473: an exact-head cycle whose reviewers were all exhausted
#: used to be the end of the line. Remediating the blocking findings it produced
#: could never start another review of the same immutable head, so the candidate
#: stayed permanently MISSING_REVIEW_AUTHORITY. A remediation generation is the
#: bounded, evidence-derived permission to start exactly one more cycle for the
#: same head and claims, and its identity is a digest of trusted GitHub state.
REMEDIATION_GENERATION_SCHEMA = "hunter.remediation-generation.v1"
GENERATION_ID_PATTERN = re.compile(r"[0-9a-f]{16}")
#: The generation of a candidate whose authenticated blocking findings have never
#: been resolved -- the first exact-head cycle. It is the empty string rather than
#: a digest so that every identity derived from it (collector run name, reviewer
#: invocation key, cycle status) stays byte-identical to the pre-remediation form,
#: and an in-flight cycle is therefore never restarted by deploying this change.
BASE_GENERATION_ID = ""
#: How a non-base generation is rendered into the collector run name.
GENERATION_RUN_NAME_SEPARATOR = " GEN "
#: Remediation is bounded exactly like collector dispatch is: one exact head may
#: spend at most this many generations in total (its first cycle plus its
#: review-after-remediation cycles). Past that the candidate stays pending rather
#: than looping reviewers, and a new HEAD -- a real new candidate -- starts over.
MAX_REMEDIATION_GENERATIONS = 3
#: Hunter's own automation identity. It authors the reviewer trigger comments, so
#: a thread it opened is never independent review evidence and must never be able
#: to mint the permission to dispatch another review of its own.
HUNTER_AUTOMATION_LOGIN = "github-actions[bot]"


def _normalized_bot_login(value: str) -> str:
    """Normalize GitHub App logins without weakening configured identity binding."""

    login = str(value or "").strip().lower()
    return login[:-5] if login.endswith("[bot]") else login


def authority_reviewer_logins() -> frozenset[str]:
    """Configured authenticated reviewer identities allowed to mint remediation."""

    pool, error = pre_ready.load_reviewer_pool()
    if pool is None or error:
        raise RuntimeError(f"reviewer pool unavailable: {error}")
    return frozenset(
        _normalized_bot_login(str(agent.get("github_login") or ""))
        for agent in pre_ready.authority_pool_reviewers(pool)
        if str(agent.get("github_login") or "").strip()
    )


_BLOCKING_THREADS_QUERY = """
query($owner: String!, $name: String!, $number: Int!, $after: String) {
  repository(owner: $owner, name: $name) {
    pullRequest(number: $number) {
      author { login }
      reviewThreads(first: 100, after: $after) {
        nodes {
          id
          isResolved
          comments(first: 1) { nodes { databaseId createdAt author { login __typename } } }
        }
        pageInfo { hasNextPage endCursor }
      }
    }
  }
}
"""


@dataclass(frozen=True)
class ReviewCycle:
    pr_number: int
    head_sha: str
    state: str
    provider_id: str
    trigger_id: int | None
    started_at: str
    config_digest: str
    #: Which remediation generation of this exact head/claims the cycle belongs
    #: to. Defaulted to the base generation so a status published before
    #: remediation generations existed reads as the candidate's first cycle.
    generation_id: str = BASE_GENERATION_ID


@dataclass(frozen=True)
class BlockingThread:
    """An authenticated reviewer finding thread and whether it is resolved."""

    thread_id: str
    comment_id: int
    created_at: str
    resolved: bool


@dataclass(frozen=True)
class ProviderDecision:
    state: str
    next_provider: str
    reason: str


def blocking_reviewer_threads(repository: str, token: str, pr_number: int) -> tuple[BlockingThread, ...]:
    """Every authenticated reviewer finding thread on this pull request.

    A thread counts only when an authenticated reviewer *app* opened it, and that
    app is neither Hunter's own automation nor the pull-request author. That is
    what makes a remediation generation unforgeable: a candidate cannot author,
    impersonate or fabricate one of these threads, so candidate prose -- or a
    thread the candidate opened on its own pull request and then resolved --
    can never mint the permission to start another reviewer cycle. Human review
    threads are deliberately excluded for the same reason: a repository member is
    not a machine-checkable reviewer identity here, and under-counting only ever
    withholds an extra review, never grants one.

    Unreadable or malformed thread evidence raises. Unknown thread state must
    fail closed: silently reading it as "nothing was blocking" would collapse the
    generation to the base one and hand the candidate a free dispatch.
    """

    owner, name = repository.split("/", 1)
    trusted_reviewers = authority_reviewer_logins()
    hunter_login = _normalized_bot_login(HUNTER_AUTOMATION_LOGIN)
    cursor: str | None = None
    seen: set[str] = set()
    threads: list[BlockingThread] = []
    while True:
        data = transport.request_graphql_json(
            url="https://api.github.com/graphql",
            headers={},
            token=token,
            query=_BLOCKING_THREADS_QUERY,
            variables={"owner": owner, "name": name, "number": pr_number, "after": cursor},
            what="remediation generation review threads",
        )
        pull_request = data["repository"]["pullRequest"]
        author = str((pull_request.get("author") or {}).get("login") or "").lower()
        page = pull_request["reviewThreads"]["pageInfo"]
        nodes = pull_request["reviewThreads"]["nodes"]
        if not isinstance(nodes, list) or not isinstance(page.get("hasNextPage"), bool):
            raise ValueError("malformed review thread pagination")
        for node in nodes:
            if not isinstance(node, dict) or not isinstance(node.get("isResolved"), bool) or not node.get("id"):
                raise ValueError("malformed review thread")
            comments = (node.get("comments") or {}).get("nodes") or []
            if not isinstance(comments, list) or not comments or not isinstance(comments[0], dict):
                raise ValueError("malformed review thread comment evidence")
            opening = comments[0]
            opener = opening.get("author") or {}
            login = _normalized_bot_login(str(opener.get("login") or ""))
            comment_id = opening.get("databaseId")
            created_at = str(opening.get("createdAt") or "")
            if type(comment_id) is not int or comment_id <= 0 or not created_at:
                raise ValueError("malformed review thread comment identity")
            if opener.get("__typename") != "Bot":
                continue
            if (
                not login
                or login == hunter_login
                or login == _normalized_bot_login(author)
                or login not in trusted_reviewers
            ):
                continue
            # Hunter governance treats every unresolved inline review thread as a
            # blocking finding. A resolved thread from a configured authenticated
            # authority reviewer is therefore durable evidence that a real blocker
            # existed and was remediated; unrelated bots cannot mint generations.
            threads.append(BlockingThread(str(node["id"]), comment_id, created_at, bool(node["isResolved"])))
        if not page["hasNextPage"]:
            return tuple(threads)
        cursor = page.get("endCursor")
        if not isinstance(cursor, str) or not cursor or cursor in seen:
            raise ValueError("invalid review thread cursor")
        seen.add(cursor)


def remediation_generation_id(head_sha: str, claims_id: str, resolved: Iterable[BlockingThread]) -> str:
    """The deterministic identity of a review-after-remediation generation.

    The digest binds the exact head and the claims digest as well as the whole
    resolved blocking-thread set, so a generation minted for one head or one set
    of claims can never be replayed into another, and it advances only when the
    trusted thread set itself actually changes.
    """

    material = json.dumps(
        {
            "schema": REMEDIATION_GENERATION_SCHEMA,
            "head_sha": head_sha,
            "claims_id": claims_id,
            "resolved_blocking_threads": sorted(
                [thread.thread_id, thread.comment_id, thread.created_at] for thread in resolved
            ),
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(material.encode()).hexdigest()[:16]


def current_remediation_generation(repository: str, token: str, pr_number: int, head_sha: str, claims_id: str) -> str:
    """The generation this exact head and claims is currently entitled to review.

    It stays the base generation until an authenticated blocking review thread
    has actually been resolved, and from then on it is the digest above. So the
    identity advances exactly once per real remediation of authenticated
    findings, and never on its own, on a re-run, or on candidate assertion.
    """

    resolved = tuple(thread for thread in blocking_reviewer_threads(repository, token, pr_number) if thread.resolved)
    if not resolved:
        return BASE_GENERATION_ID
    return remediation_generation_id(head_sha, claims_id, resolved)


def runner_state(repository: str, token: str, label: str = "hunter-reviewer") -> str:
    """Self-hosted runner availability, or ``unknown`` when it cannot be read.

    The repository runner endpoint needs Administration:read, which the Actions
    ``GITHUB_TOKEN`` is never granted, so a trusted caller can legitimately get
    403/404 here. Crashing on that answer would fail the whole collector run for
    a probe that is only an optimisation, and treating it as ``offline`` would
    let an unreadable probe skip a reviewer that is actually available. Neither
    is governance evidence: ``unknown`` proceeds to the real authenticated
    invocation, whose acknowledgement budget still fails closed if the runner is
    genuinely absent.
    """

    try:
        payload = request_json(repository, token, "GET", "actions/runners?per_page=100")
    except transport.GitHubRequestError as exc:
        if exc.status_code in {401, 403, 404}:
            return "unknown"
        raise
    runners = payload.get("runners", []) if isinstance(payload, dict) else []
    matches = []
    for runner in runners if isinstance(runners, list) else []:
        if not isinstance(runner, dict):
            continue
        labels = {str(item.get("name") or "") for item in runner.get("labels", []) if isinstance(item, dict)}
        if label in labels:
            matches.append(runner)
    if not matches:
        return "missing"
    online = [runner for runner in matches if str(runner.get("status") or "") == "online"]
    if not online:
        return "offline"
    return "busy" if all(bool(runner.get("busy")) for runner in online) else "online"


def first_pool_provider() -> str:
    """The first enabled reviewer the trusted pool orders, authority or triage."""

    pool, error = pre_ready.load_reviewer_pool()
    if pool is None or error:
        raise RuntimeError(f"reviewer pool unavailable: {error}")
    reviewers = pre_ready.enabled_pool_reviewers(pool)
    return str(reviewers[0]["id"]) if reviewers else str(pool["last_resort"])


def next_authority_provider(after: str | None = None) -> str:
    """The next hop the trusted pool actually declares, never a retired name.

    Failover order is pool configuration, so it is read from the pool instead of
    being spelled out here: a hard-coded provider silently survives the provider
    leaving the pool and sends the cycle to a reviewer that no longer exists,
    skipping the hosted authority that replaced it. Only authority-eligible
    reviewers can terminate the authority search, so triage-only reviewers are
    never a failover destination; when none remain, the declared last-resort
    guard closes the pool.
    """

    pool, error = pre_ready.load_reviewer_pool()
    if pool is None or error:
        raise RuntimeError(f"reviewer pool unavailable: {error}")
    candidates = [str(agent["id"]) for agent in pre_ready.authority_pool_reviewers(pool)]
    if after is not None and after in candidates:
        candidates = candidates[candidates.index(after) + 1 :]
    return candidates[0] if candidates else str(pool["last_resort"])


def select_provider(repository: str, token: str) -> ProviderDecision:
    state = runner_state(repository, token)
    if state in {"offline", "missing"}:
        return ProviderDecision("FAILOVER_IN_PROGRESS", next_authority_provider(), state)
    return ProviderDecision("REVIEW_IN_PROGRESS", first_pool_provider(), state)


def wait_for_local_ack(backend: Any, *, timeout: int = 30) -> ProviderDecision:
    deadline = backend.now() + timeout
    while backend.now() < deadline:
        if backend.started():
            return ProviderDecision("REVIEW_IN_PROGRESS", first_pool_provider(), "started")
        backend.sleep(min(2, deadline - backend.now()))
    return ProviderDecision("FAILOVER_IN_PROGRESS", next_authority_provider(), "unresponsive")


def classify_cycle(cycle: ReviewCycle, current_head: str) -> str:
    return "SUPERSEDED" if cycle.head_sha != current_head else cycle.state


def governance_projection(cycle: ReviewCycle) -> tuple[str, str]:
    if cycle.state in PENDING_STATES:
        return "pending", cycle.state
    if cycle.state == "REVIEW_CLEAR" or cycle.state in TERMINAL_NONBLOCKING_STATES:
        return "success", cycle.state
    if cycle.state == "FINDINGS_OPEN":
        return "failure", cycle.state
    return "pending", cycle.state


def request_json(
    repository: str,
    token: str,
    method: str,
    path: str,
    payload: dict[str, Any] | None = None,
) -> Any:
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    suffix = f"/{path}" if path else ""
    return transport.request_rest_json(
        url=f"https://api.github.com/repos/{repository}{suffix}",
        method=method,
        headers={},
        data=data,
        token=token,
        what=f"{method} {path or repository}",
    )


def _run_id(target_url: str) -> int | None:
    path = urlparse(target_url).path.rstrip("/").split("/")
    if len(path) < 3 or path[-2] != "runs" or not path[-1].isdigit():
        return None
    return int(path[-1])


def _parse_cycle(status: dict[str, Any], pr_number: int, head_sha: str) -> ReviewCycle | None:
    # Provenance of the cycle payload.
    #
    # A commit status is only as trustworthy as the account that posted it, and
    # the context, description and target_url are all caller-controlled, so the
    # publisher must be authenticated before any of them is believed. That check
    # is strictly required: there is no creator-less path, no age-based or
    # status-age authentication, and no caller-controlled target_url standing in
    # for provenance.
    #
    # The strict form used to be impossible, which is why a creator-less fallback
    # was introduced and then hardened twice. The actual cause was the reading
    # endpoint, not the publisher: `read_cycle` read the combined status endpoint,
    # which reports `creator: null` for every status including trusted workflow
    # posts. It now reads the status list endpoint, which carries the real
    # publisher, so the strict check stands on its own and the derivation path is
    # gone. See `read_cycle` for the live evidence.
    #
    # `read_cycle` remains the outer bound: it independently re-fetches the run
    # the status cites and requires a trusted governance workflow executing from
    # default-branch history, with exact PR binding for pull_request_target.
    if str((status.get("creator") or {}).get("login") or "") != TRUSTED_STATUS_CREATOR:
        return None
    if str(status.get("context") or "") != f"{CONTEXT_PREFIX}{pr_number}":
        return None
    parts = str(status.get("description") or "").split("|")
    # A four-field description predates remediation generations, so it describes
    # the candidate's first cycle: the base generation, by definition.
    if len(parts) == 4:
        parts = [*parts, BASE_GENERATION_ID]
    if len(parts) != 5 or len(parts[3]) != 64:
        return None
    if parts[4] != BASE_GENERATION_ID and not GENERATION_ID_PATTERN.fullmatch(parts[4]):
        return None
    try:
        trigger = int(parts[2]) or None
    except ValueError:
        return None
    return ReviewCycle(
        pr_number=pr_number,
        head_sha=head_sha,
        state=parts[0],
        provider_id=parts[1],
        trigger_id=trigger,
        started_at=str(status.get("created_at") or ""),
        config_digest=parts[3],
        generation_id=parts[4],
    )


def _target_run_base_revision(
    run: dict[str, Any], pr: dict[str, Any], pr_number: int, head_sha: str, default_branch: str
) -> str:
    """Bind a base-executed target event to its exact PR before checking base history."""
    head = pr.get("head") or {}
    base = pr.get("base") or {}
    if (
        run.get("head_sha") != head_sha
        or not head.get("ref")
        or run.get("head_branch") != head.get("ref")
        or base.get("ref") != default_branch
    ):
        return ""
    associations = run.get("pull_requests")
    if not isinstance(associations, list) or len(associations) != 1:
        return ""
    associated = associations[0]
    if not isinstance(associated, dict) or associated.get("number") != pr_number:
        return ""
    for name, expected in (("head", head), ("base", base)):
        actual = associated.get(name)
        if not isinstance(actual, dict) or actual.get("ref") != expected.get("ref"):
            return ""
        actual_repo = actual.get("repo")
        expected_repo = expected.get("repo")
        if (
            not isinstance(actual_repo, dict)
            or not isinstance(expected_repo, dict)
            or not expected_repo.get("id")
            or actual_repo.get("id") != expected_repo.get("id")
        ):
            return ""
    if associated["head"].get("sha") != head_sha:
        return ""
    return str(associated["base"].get("sha") or "")


#: Commit-status history is read in full, but within a bound: GitHub caps statuses
#: per context, so this is generous. Exceeding it is unavailable evidence and fails
#: closed rather than letting one head exhaust a governance job's API/time budget.
COMMIT_STATUS_MAX_PAGES = 20


def _all_commit_statuses(repository: str, token: str, head_sha: str) -> list[dict[str, Any]]:
    """Read the full creator-bearing status history; never lose old proofs."""
    base = f"commits/{head_sha}/statuses?per_page=100"
    collected: list[dict[str, Any]] = []
    for page in range(1, COMMIT_STATUS_MAX_PAGES + 1):
        path = base if page == 1 else f"{base}&page={page}"
        batch = request_json(repository, token, "GET", path)
        if not isinstance(batch, list):
            raise ValueError("commit status history unavailable")
        collected.extend(status for status in batch if isinstance(status, dict))
        if len(batch) < 100:
            return collected
    raise ValueError("commit status history exceeds the bounded inspection window")


def read_cycle(
    repository: str, token: str, pr_number: int, head_sha: str
) -> tuple[str, ReviewCycle | None, str | None]:
    pr = request_json(repository, token, "GET", f"pulls/{pr_number}")
    if not isinstance(pr, dict) or str(pr.get("state") or "") != "open":
        return "absent", None, "pull request is not open"
    current_head = str((pr.get("head") or {}).get("sha") or "")
    if current_head != head_sha:
        return "superseded", None, f"current head is {current_head or 'unavailable'}"

    # Provenance-sensitive status reading uses the status LIST endpoint, not the
    # combined endpoint. `GET /commits/{sha}/status` returns every status with
    # `creator: null`, while `GET /commits/{sha}/statuses?per_page=100` returns the
    # same status objects with the real publisher populated. Verified live on this
    # repository: for one identical status id the combined endpoint reported
    # `creator: null` while the list endpoint reported `github-actions[bot]`. The
    # combined endpoint simply does not carry the publisher, so a creator check
    # read from it can never be satisfied -- which is what previously forced a
    # creator-less fallback that trusted a caller-controlled payload. Reading the
    # list endpoint restores a real authenticated publisher and lets the strict
    # check in `_parse_cycle` stand on its own. The history is read page by page
    # within a bounded window, so an older trusted proof that GitHub pushed past
    # the first page is still seen; the context, description, digest, generation
    # and cited run are all still re-verified below and in `_parse_cycle`.
    try:
        statuses = _all_commit_statuses(repository, token, head_sha)
    except ValueError:
        # An unreadable listing is exactly what a malformed payload produced
        # before paginated reading existed: no status is believed, so the state
        # derived below stays `absent` rather than a half-read history.
        statuses = []
    repository_info = request_json(repository, token, "GET", "")
    default_branch = str((repository_info or {}).get("default_branch") or "main")
    for status in statuses:
        if not isinstance(status, dict):
            continue
        cycle = _parse_cycle(status, pr_number, head_sha)
        if cycle is None:
            continue
        run_id = _run_id(str(status.get("target_url") or ""))
        if run_id is None:
            continue
        run = request_json(repository, token, "GET", f"actions/runs/{run_id}")
        if not isinstance(run, dict):
            continue
        event = str(run.get("event") or "")
        if event == "pull_request":
            continue  # The candidate can supply this workflow definition.
        if event == "pull_request_target":
            # API run metadata names the PR source, while GitHub executes the
            # base workflow. Authenticate the association and check BASE history.
            if str(run.get("path") or "") not in TRUSTED_WORKFLOWS:
                continue
            run_revision = _target_run_base_revision(run, pr, pr_number, head_sha, default_branch)
        else:
            if str(run.get("head_branch") or "") != default_branch:
                continue
            run_revision = str(run.get("head_sha") or "")
        if not re.fullmatch(r"[0-9a-f]{40}", run_revision):
            continue
        trusted_tip = request_json(repository, token, "GET", f"commits/{default_branch}")
        trusted_revision = str((trusted_tip or {}).get("sha") or "")
        if not re.fullmatch(r"[0-9a-f]{40}", trusted_revision):
            continue
        if run_revision != trusted_revision:
            comparison = request_json(repository, token, "GET", f"compare/{run_revision}...{trusted_revision}")
            if not isinstance(comparison, dict) or comparison.get("status") not in {"ahead", "identical"}:
                continue
        run_path = str(run.get("path") or "")
        collector_terminal = (
            run_path == COLLECTOR_WORKFLOW_PATH
            and cycle.state in COLLECTOR_PUBLISHABLE_STATES
            and str(run.get("event") or "") == "workflow_dispatch"
        )
        if run_path not in TRUSTED_WORKFLOWS and not collector_terminal:
            continue
        return "present", cycle, None
    return "absent", None, None


def publish_collector_completion(repository: str, token: str, pr_number: int, head_sha: str, run_id: int) -> None:
    server = os.environ.get("GITHUB_SERVER_URL") or "https://github.com"
    request_json(
        repository,
        token,
        "POST",
        f"statuses/{head_sha}",
        {
            "state": "success",
            "context": f"{COLLECTOR_CONTEXT_PREFIX}{pr_number}",
            "description": f"collector_run_id={run_id}",
            "target_url": f"{server}/{repository}/actions/runs/{run_id}",
        },
    )


def read_collector_completion(
    repository: str, token: str, pr_number: int, head_sha: str
) -> tuple[str, int | None, str | None]:
    try:
        statuses = _all_commit_statuses(repository, token, head_sha)
        repository_info = request_json(repository, token, "GET", "")
        default_branch = str((repository_info or {}).get("default_branch") or "main")
        revision = request_json(repository, token, "GET", f"commits/{default_branch}")
        trusted_revision = str((revision or {}).get("sha") or "")
        candidates = []
        for status in statuses:
            if not isinstance(status, dict):
                continue
            if status.get("state") != "success" or status.get("context") != f"{COLLECTOR_CONTEXT_PREFIX}{pr_number}":
                continue
            if str((status.get("creator") or {}).get("login") or "") != TRUSTED_STATUS_CREATOR:
                continue
            description = str(status.get("description") or "")
            if not description.startswith("collector_run_id=") or not description.split("=", 1)[1].isdigit():
                continue
            run_id = int(description.split("=", 1)[1])
            run = request_json(repository, token, "GET", f"actions/runs/{run_id}")
            if not isinstance(run, dict):
                continue
            run_revision = str(run.get("head_sha") or "")
            revision_trusted = run_revision == trusted_revision
            if run_revision and trusted_revision and not revision_trusted:
                comparison = request_json(repository, token, "GET", f"compare/{run_revision}...{trusted_revision}")
                revision_trusted = isinstance(comparison, dict) and comparison.get("status") in {"ahead", "identical"}
            if (
                run.get("id") == run_id
                and run.get("head_branch") == default_branch
                and revision_trusted
                and run.get("path") == COLLECTOR_WORKFLOW_PATH
                and run.get("event") == "workflow_dispatch"
                and run.get("status") == "completed"
                and run.get("conclusion") == "success"
            ):
                candidates.append(run_id)
        return ("present", max(candidates), None) if candidates else ("absent", None, None)
    except Exception as exc:
        return "absent", None, f"collector completion evidence unavailable: {type(exc).__name__}: {exc}"


def reviewer_pool_config_digest() -> str:
    policy = json.loads(POLICY_PATH.read_text(encoding="utf-8"))
    pool = policy["review_progression"]["review_authority"]["reviewer_pool"]
    encoded = json.dumps(pool, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


def current_run_id() -> int | None:
    raw = os.environ.get("GITHUB_RUN_ID") or ""
    return int(raw) if raw.isdigit() and int(raw) > 0 else None


def dispatch_collector(
    repository: str, token: str, pr_number: int, head_sha: str, generation_id: str = BASE_GENERATION_ID
) -> None:
    request_json(
        repository,
        token,
        "POST",
        f"actions/workflows/{COLLECTOR_WORKFLOW}/dispatches",
        {
            "ref": "main",
            "inputs": {
                "pr_number": transport.workflow_pr_input(pr_number),
                "head_sha": head_sha,
                "generation_id": generation_id,
            },
        },
    )


def collector_run_name(pr_number: int, head_sha: str, generation_id: str = BASE_GENERATION_ID) -> str:
    """The run name the collector workflow renders for this exact dispatch.

    The collector workflow derives its ``run-name`` from the same inputs, so a
    run carrying this name is a run dispatched for this pull request at this
    exact head and remediation generation. GitHub does not report
    workflow-dispatch inputs on the run, and timestamps or event kind alone would
    also match an unrelated dispatch. The base generation renders no suffix, so a
    cycle that started before remediation generations existed keeps correlating
    to its own already-listed runs.
    """

    name = f"Hunter Reviewer Collector PR {pr_number} HEAD {head_sha}"
    return name if generation_id == BASE_GENERATION_ID else f"{name}{GENERATION_RUN_NAME_SEPARATOR}{generation_id}"


def _collector_workflow_runs(repository: str, token: str) -> list[dict[str, Any]]:
    payload = request_json(
        repository, token, "GET", f"actions/workflows/{COLLECTOR_WORKFLOW}/runs?event=workflow_dispatch&per_page=50"
    )
    runs = payload.get("workflow_runs", []) if isinstance(payload, dict) else []
    return [run for run in runs if isinstance(run, dict) and str(run.get("path") or "") == COLLECTOR_WORKFLOW_PATH]


def _run_title(run: dict[str, Any]) -> str:
    return str(run.get("display_title") or run.get("name") or "")


def collector_runs(
    repository: str, token: str, pr_number: int, head_sha: str, generation_id: str = BASE_GENERATION_ID
) -> list[dict[str, Any]]:
    expected = collector_run_name(pr_number, head_sha, generation_id)
    return [run for run in _collector_workflow_runs(repository, token) if _run_title(run) == expected]


def remediation_generations_used(repository: str, token: str, pr_number: int, head_sha: str) -> set[str]:
    """Every generation this exact head has already spent a collector run on.

    The budget is read from the trusted run listing rather than from the cycle
    status, because the status only ever records the newest generation: counting
    it would reset the budget every time a generation advanced, which is exactly
    the unbounded reviewer loop this transition must not become.
    """

    base = collector_run_name(pr_number, head_sha)
    used: set[str] = set()
    for run in _collector_workflow_runs(repository, token):
        title = _run_title(run)
        if title == base:
            used.add(BASE_GENERATION_ID)
            continue
        if not title.startswith(base + GENERATION_RUN_NAME_SEPARATOR):
            continue
        candidate = title[len(base) + len(GENERATION_RUN_NAME_SEPARATOR) :]
        if GENERATION_ID_PATTERN.fullmatch(candidate):
            used.add(candidate)
    return used


def collector_liveness(
    repository: str, token: str, pr_number: int, head_sha: str, generation_id: str = BASE_GENERATION_ID
) -> tuple[str, int]:
    """Whether a collector for this exact cycle is running or already succeeded."""

    runs = collector_runs(repository, token, pr_number, head_sha, generation_id)
    for run in runs:
        status = str(run.get("status") or "")
        if status in ACTIVE_RUN_STATES:
            return "active", len(runs)
        if status == "completed" and str(run.get("conclusion") or "") == "success":
            return "completed", len(runs)
    return ("dead" if runs else "missing"), len(runs)


def _older_than(started_at: str, seconds: int) -> bool:
    try:
        started = datetime.fromisoformat(started_at.replace("Z", "+00:00"))
    except ValueError:
        return False
    if started.tzinfo is None:
        started = started.replace(tzinfo=UTC)
    return (datetime.now(UTC) - started).total_seconds() >= seconds


def _active_collector_still_running(repository: str, token: str, cycle: ReviewCycle, budget: int) -> bool:
    """Whether a correlated collector may still legitimately be running.

    ``started_at`` is written *before* the collector is dispatched, so the nominal
    opportunity budget is already partly spent on GitHub's queue and dispatch delay
    by the time the collector is running. Finalizing on that nominal deadline alone
    would end the opportunity while a correlated collector is genuinely queued or
    in progress, and that collector can later publish a competing result for the
    same exact head. Its job lifetime (``timeout-minutes``) is counted from when it
    starts, not from when it was requested.

    Such a collector is therefore given one further full budget window
    (``ACTIVE_COLLECTOR_GRACE_MULTIPLIER``). That bound is evaluated *before* any
    liveness evidence is read, so it holds even when that evidence is unreadable:
    the wait is bounded at twice the canonical budget, never open-ended, and an
    eventually genuine timeout still happens.

    Liveness is read only for this cycle's own exact (pull request, head,
    generation), so exact-head and generation binding are neither relaxed nor
    substituted. Unreadable evidence is not evidence that no collector is running,
    so it defers rather than finalizing; the bound above is what keeps that
    deferral from becoming a permanent wait.
    """

    if _older_than(cycle.started_at, budget * ACTIVE_COLLECTOR_GRACE_MULTIPLIER):
        return False
    try:
        liveness, _count = collector_liveness(repository, token, cycle.pr_number, cycle.head_sha, cycle.generation_id)
    except transport.GitHubRequestError as exc:
        print(f"Collector liveness evidence unavailable; not finalizing a timeout: {exc}", file=sys.stderr)
        return True
    return liveness == "active"


def completed_collector_settled(repository: str, token: str, cycle: ReviewCycle) -> bool:
    """A successful exact-cycle collector finished, but its status publisher was lost.

    Give GitHub status propagation three minutes. Never infer review success:
    this only terminates the optional opportunity, while admission still needs
    its separately authenticated exact-head review evidence.
    """
    runs = collector_runs(repository, token, cycle.pr_number, cycle.head_sha, cycle.generation_id)
    if any(str(run.get("status") or "") in ACTIVE_RUN_STATES for run in runs):
        return False
    successful = [run for run in runs if run.get("status") == "completed" and run.get("conclusion") == "success"]
    if not successful:
        return False
    # A previous successful attempt cannot close the propagation window for a
    # newer successful attempt. Missing timestamps are unknown, not stale.
    timestamps = [run.get("updated_at") for run in successful]
    if any(not isinstance(value, str) or not value for value in timestamps):
        return False
    try:
        parsed = [datetime.fromisoformat(value.replace("Z", "+00:00")) for value in timestamps]
        if any(value.tzinfo is None or value.utcoffset() is None for value in parsed):
            return False
        newest = max(parsed)
    except (ValueError, TypeError, OverflowError):
        return False
    return _older_than(newest.isoformat(), COLLECTOR_LIVENESS_GRACE_SECONDS)


def independent_review_opportunity_seconds() -> int:
    """One global opportunity budget across the whole reviewer chain.

    A completed or timed-out opportunity must never leave the exact-head status
    pending forever, but the budget itself must never be a second, disconnected
    magic number either: it is derived from the same ``CODE_WRITE_POLICY.json``
    reviewer pool that the collector workflow's own declared lifetime is
    validated against (see
    ``test_collector_workflow_lifetime_covers_the_reviewer_chain_budget``), so
    raising or lowering any one reviewer's configured budget can never leave
    this orchestrator-side timeout silently out of sync with what the pool
    actually configures.
    """

    pool, error = pre_ready.load_reviewer_pool()
    if pool is None or error:
        raise RuntimeError(f"reviewer pool unavailable: {error}")
    return pre_ready.reviewer_chain_worst_case_seconds(pool)


def __getattr__(name: str) -> Any:
    """Derive ``INDEPENDENT_REVIEW_OPPORTUNITY_SECONDS`` on demand.

    The budget is a derivation, not a declared constant, but trusted
    default-branch readers still reach it as a module attribute -- notably the
    trusted orchestrator replay harness, which imports this *candidate's* module
    and reads that name while its own scenario logic is still main's version.
    Resolving it here rather than assigning it at import keeps every such reader
    working across the cutover, keeps the value pool-derived instead of a second
    hand-set number, and surfaces an unreadable reviewer pool at the point of use
    instead of breaking module import for every other caller.
    """

    if name == "INDEPENDENT_REVIEW_OPPORTUNITY_SECONDS":
        return independent_review_opportunity_seconds()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def collector_needs_dispatch(repository: str, token: str, cycle: ReviewCycle) -> bool:
    """Whether a pending cycle has no live collector and may be re-dispatched.

    A recorded trigger id is only proof that this orchestrator asked for a
    collector; it is not proof that the collector exists, is running, or
    finished. A dispatch that failed, was cancelled, or never produced a run
    would otherwise park the cycle in a pending state forever, because the
    trigger id alone suppressed every later dispatch. Liveness is therefore read
    from the collector runs correlated to this exact pull request and head.

    Re-dispatch stays bounded on both sides: nothing is re-dispatched inside the
    listing grace period, so an accepted-but-unlisted run is not duplicated, and
    a cycle that has already consumed its dispatch budget stays pending rather
    than dispatching without end.
    """

    if not _older_than(cycle.started_at, COLLECTOR_LIVENESS_GRACE_SECONDS):
        return False
    try:
        liveness, count = collector_liveness(repository, token, cycle.pr_number, cycle.head_sha, cycle.generation_id)
    except transport.GitHubRequestError as exc:
        # Unreadable liveness evidence is not evidence of a dead collector.
        print(f"Collector liveness evidence unavailable; not re-dispatching: {exc}", file=sys.stderr)
        return False
    if liveness in {"active", "completed"}:
        return False
    if count >= MAX_COLLECTOR_DISPATCHES:
        print(
            f"Collector dispatch budget exhausted for PR #{cycle.pr_number} at {cycle.head_sha[:10]} "
            f"after {count} runs; review remains pending.",
            file=sys.stderr,
        )
        return False
    return True


def remediation_generation_admissible(repository: str, token: str, cycle: ReviewCycle, generation_id: str) -> bool:
    """Whether a newly observed remediation generation may start one more cycle.

    A material transition is necessary but never sufficient. The previous
    generation's collector has to be finished, or two reviewers would be run
    against the same immutable head at once; a collector must not already exist
    for this generation, so a status that failed to advance cannot be read as a
    second dispatch permit; and the exact head's generation budget must still
    have room, so remediation can never turn into an unbounded reviewer retry.

    Unreadable evidence is not evidence of a transition: it refuses, leaving the
    candidate pending on the generation it already has.
    """

    if generation_id == cycle.generation_id:
        return False
    try:
        prior_state, _prior_count = collector_liveness(
            repository, token, cycle.pr_number, cycle.head_sha, cycle.generation_id
        )
        _state, started = collector_liveness(repository, token, cycle.pr_number, cycle.head_sha, generation_id)
        used = remediation_generations_used(repository, token, cycle.pr_number, cycle.head_sha)
    except (transport.GitHubRequestError, ValueError) as exc:
        print(f"Remediation generation evidence unavailable; not dispatching: {exc}", file=sys.stderr)
        return False
    if prior_state == "active":
        return False
    if started:
        return False
    if len(used | {generation_id}) > MAX_REMEDIATION_GENERATIONS:
        print(
            f"Remediation generation budget exhausted for PR #{cycle.pr_number} at {cycle.head_sha[:10]} "
            f"after {len(used)} generations; review remains pending.",
            file=sys.stderr,
        )
        return False
    return True


def publish_cycle(
    repository: str,
    token: str,
    head_sha: str,
    *,
    cycle: ReviewCycle,
) -> None:
    trigger = cycle.trigger_id or 0
    description = f"{cycle.state}|{cycle.provider_id}|{trigger}|{cycle.config_digest}|{cycle.generation_id}"
    run_id = current_run_id()
    server = os.environ.get("GITHUB_SERVER_URL") or "https://github.com"
    target_url = f"{server}/{repository}/actions/runs/{run_id}" if run_id else ""
    request_json(
        repository,
        token,
        "POST",
        f"statuses/{head_sha}",
        {
            "state": (
                "success" if cycle.state == "REVIEW_CLEAR" or cycle.state in TERMINAL_NONBLOCKING_STATES else "pending"
            ),
            "context": f"{CONTEXT_PREFIX}{cycle.pr_number}",
            "description": description,
            "target_url": target_url,
        },
    )


class PoolExhaustion(NamedTuple):
    """Whether one collector receipt proves every enabled authority reviewer gave no review."""

    exhausted: bool
    reason: str


def _record_problem(record: Any, agent: dict[str, Any], number: int) -> str | None:
    """Why one recorded invocation cannot be believed, or ``None``; mirrors the collector's own receipt checks."""

    if not isinstance(record, dict):
        return "an invocation record is not an object"
    if record.get("agent_id") != agent["id"] or record.get("attempt_number") != number:
        return "invocation records are out of order or do not match the enabled reviewer pool"
    if any(record.get(name) != agent[name] for name in _RECORD_POOL_FIELDS):
        return f"{agent['id']} record disagrees with the configured pool"
    outcome = record.get("outcome")
    elapsed = record.get("elapsed_seconds")
    trigger_id = record.get("trigger_id")
    if (
        type(record.get("priority")) is not int
        or type(record.get("ack_timeout_seconds")) is not int
        or type(record.get("review_timeout_seconds")) is not int
        or type(record.get("retryable")) is not bool
        or type(record.get("attempt_number")) is not int
        or type(trigger_id) is not int
        or trigger_id < 0
        or type(elapsed) not in (int, float)
        or not 0 <= elapsed < 7200
    ):
        return f"{agent['id']} record has malformed identity or timing fields"
    if outcome == "timed_out" and elapsed < agent["review_timeout_seconds"]:
        return f"{agent['id']} reported a timeout before its review budget elapsed"
    if outcome == "unacknowledged" and elapsed < agent["ack_timeout_seconds"]:
        return f"{agent['id']} reported no acknowledgement before its acknowledgement budget elapsed"
    return None


def pool_exhaustion(
    receipt: Any,
    *,
    repository: str,
    pr_number: int,
    head_sha: str,
    run_id: int,
    run_attempt: int,
    claims_id: str,
    generation_id: str,
    pool: dict[str, Any],
) -> PoolExhaustion:
    """Decide, from the collector's own receipt, whether the opportunity ended with no review at all.

    The receipt is evidence about *this* collector run and nothing else, so every identity it carries must equal what
    the trusted caller derived independently: pull request, full head, run, claims, generation and pool configuration.
    A result that is missing, malformed, partial, stale or mixed is never exhaustion. A substantive ``clear`` or
    ``blocking`` verdict from an authority-eligible reviewer is never converted into unavailability: it stays with the
    existing authenticated-review path.
    """

    # Imported here: the collector imports this module at import time.
    import hunter_reviewer_collector as collector

    problem = collector_receipt_problem(
        receipt,
        repository=repository,
        pr_number=pr_number,
        head_sha=head_sha,
        run_id=run_id,
        run_attempt=run_attempt,
        generation_id=generation_id,
    )
    if problem:
        return PoolExhaustion(False, problem)
    if not isinstance(receipt, dict):
        return PoolExhaustion(False, "collector receipt is not an object")
    expected = {
        "schema": COLLECTOR_RESULTS_SCHEMA,
        "repository": repository,
        "pr_number": pr_number,
        "head_sha": head_sha,
        "run_id": run_id,
        "claims_id": claims_id,
        "remediation_generation_id": generation_id,
        "configuration_digest": collector.configuration_digest(pool),
    }
    for name, value in expected.items():
        if receipt.get(name) != value or type(receipt.get(name)) is not type(value):
            return PoolExhaustion(False, f"collector receipt {name} does not match the trusted identity")
    if type(receipt.get("run_attempt")) is not int or receipt["run_attempt"] < 1:
        return PoolExhaustion(False, "collector receipt run_attempt is malformed")
    records = receipt.get("attempts")
    if not isinstance(records, list):
        return PoolExhaustion(False, "collector attempts are missing")

    agents = sorted(pre_ready.enabled_pool_reviewers(pool), key=lambda agent: agent["priority"])
    if not any(agent.get("authority_eligible") is not False for agent in agents):
        return PoolExhaustion(False, "the pool has no authority-eligible reviewer to exhaust")
    retries = pool["timeout_policy"]["retries_per_agent"]
    seen: set[tuple[str, int]] = set()
    offset = 0
    for agent in agents:
        eligible = agent.get("authority_eligible") is not False
        budget = 1 + (retries if agent["retryable"] else 0)
        for number in range(1, budget + 1):
            if offset >= len(records):
                return PoolExhaustion(False, f"{agent['id']} was skipped or not fully attempted")
            record = records[offset]
            offset += 1
            problem = _record_problem(record, agent, number)
            if problem is not None:
                return PoolExhaustion(False, problem)
            identity = (agent["id"], record["trigger_id"])
            if identity in seen:
                return PoolExhaustion(False, "duplicate invocation identity")
            seen.add(identity)
            outcome = record["outcome"]
            if outcome in {"clear", "blocking"}:
                if eligible:
                    return PoolExhaustion(False, f"{agent['id']} gave a substantive {outcome} verdict")
                break
            if outcome not in EXHAUSTED_OUTCOMES:
                return PoolExhaustion(False, f"{agent['id']} recorded unsupported outcome {outcome!r}")
            if outcome != "timed_out":
                break
            if number == budget:
                break
    if offset != len(records):
        return PoolExhaustion(False, "collector receipt carries extra or mixed invocation records")
    return PoolExhaustion(True, "every enabled authority reviewer recorded no review")


def read_collector_receipt(path: Path) -> tuple[Any, str]:
    """The collector's own receipt from its working directory, bounded; ``(None, reason)`` when unusable."""

    try:
        # Never follow a symlink: the collector owns this fixed-name artifact.
        if path.is_symlink() or not path.is_file() or path.stat().st_size > COLLECTOR_RESULTS_MAX_BYTES:
            return None, f"{path} is missing or too large"
        return json.loads(path.read_text(encoding="utf-8")), ""
    except (OSError, ValueError) as exc:
        return None, f"{path} is unreadable: {type(exc).__name__}"


def finalize_exhausted_pool(
    repository: str, token: str, pr_number: int, head_sha: str, run_id: int, results_path: Path
) -> str:
    """Publish ``REVIEWER_UNAVAILABLE`` for an exact head whose collector proved no reviewer gave a review.

    Runs inside the trusted collector's own ``collector-complete`` step, so it does not depend on any later wake-up:
    the ``workflow_run`` edge from a dispatched collector to reconcile was never delivered in 17 of 17 recorded
    completions. It only ever *ends* an open opportunity as a non-blocking, authority-free state. It never dispatches,
    never mints review authority and never touches a cycle that is already terminal, superseded, for another
    generation, or published under another pool configuration. Returns a short, stable outcome label.
    """

    if not re.fullmatch("[0-9a-f]{40}", head_sha):
        return "SKIPPED: exact head is not a full SHA"
    if current_run_id() != run_id:
        return "SKIPPED: the completing run is not this process's run"
    # Only the runner's authenticated environment can supply the current
    # attempt. Never infer it from the untrusted collector receipt itself.
    raw_attempt = os.environ.get("GITHUB_RUN_ATTEMPT", "")
    if not re.fullmatch(r"[1-9][0-9]*", raw_attempt):
        return "SKIPPED: trusted run attempt is unavailable or malformed"
    run_attempt = int(raw_attempt)
    receipt, unreadable = read_collector_receipt(results_path)
    if receipt is None:
        return f"SKIPPED: {unreadable}"
    readiness = review_request_state(repository, token, pr_number, head_sha)
    if not readiness.ready:
        return f"SKIPPED: review request not usable ({readiness.reason})"
    generation = current_remediation_generation(repository, token, pr_number, head_sha, readiness.claims_id)
    pool, pool_error = pre_ready.load_reviewer_pool()
    if pool is None or pool_error:
        return f"SKIPPED: reviewer pool unavailable ({pool_error})"
    digest = reviewer_pool_config_digest()
    verdict = pool_exhaustion(
        receipt,
        repository=repository,
        pr_number=pr_number,
        head_sha=head_sha,
        run_id=run_id,
        run_attempt=run_attempt,
        claims_id=readiness.claims_id,
        generation_id=generation,
        pool=pool,
    )
    if not verdict.exhausted:
        return f"SKIPPED: {verdict.reason}"

    def open_cycle() -> ReviewCycle | None:
        state, cycle, _error = read_cycle(repository, token, pr_number, head_sha)
        if state != "present" or cycle is None:
            return None
        if cycle.config_digest != digest or cycle.generation_id != generation or cycle.state not in OPEN_CYCLE_STATES:
            return None
        return cycle

    if open_cycle() is None:
        return "SKIPPED: no open cycle for this exact head, generation and pool configuration"
    # Only a receipt claiming provider completion needs the additional live lookup.
    # Ordinary exhaustion must not introduce another provider API dependency.
    completed = any(r.get("outcome") == "completed_without_authority" for r in receipt["attempts"])
    if completed and not exact_head_codex_completion(repository, token, pr_number, head_sha):
        return "SKIPPED: provider completion is not independently verified"
    terminal_state = "REVIEW_COMPLETED_NO_AUTHORITY" if completed else "REVIEWER_UNAVAILABLE"
    # Re-read after the provider lookup to avoid overwriting a concurrent terminal state.
    cycle = open_cycle()
    if cycle is None:
        return "SKIPPED: the cycle ended concurrently"
    publish_cycle(
        repository,
        token,
        head_sha,
        cycle=ReviewCycle(
            pr_number=cycle.pr_number,
            head_sha=cycle.head_sha,
            state=terminal_state,
            provider_id=cycle.provider_id,
            trigger_id=cycle.trigger_id,
            started_at=cycle.started_at,
            config_digest=cycle.config_digest,
            generation_id=cycle.generation_id,
        ),
    )
    return f"PUBLISHED: {terminal_state}"


def exact_head_codex_completion(repository: str, token: str, pr_number: int, head_sha: str) -> bool:
    """Return whether authenticated Codex provider activity completed this exact HEAD.

    This is a liveness/deduplication signal only. It never creates review authority,
    never clears findings, and never bypasses canonical unresolved-thread or
    CHANGES_REQUESTED enforcement. Unreadable/malformed evidence simply yields
    ``False`` so orchestration follows its ordinary bounded path.
    """
    try:
        pool, error = pre_ready.load_reviewer_pool()
        if pool is None or error:
            return False
        codex = next(
            (a for a in pre_ready.enabled_pool_reviewers(pool) if a.get("id") == "codex"),
            None,
        )
        if codex is None:
            return False
        login = str(codex.get("github_login") or "").strip().lower()
        if not login:
            return False
        import hunter_governance_review_v2 as governance

        for page in range(1, 21):
            rows = request_json(repository, token, "GET", f"issues/{pr_number}/comments?per_page=100&page={page}")
            if not isinstance(rows, list):
                return False
            for item in rows:
                if not isinstance(item, dict):
                    continue
                author = str((item.get("user") or {}).get("login") or "").strip().lower()
                if author != login:
                    continue
                if governance.native_codex_summary_completed(str(item.get("body") or ""), head_sha):
                    return True
            if len(rows) < 100:
                return False
    except (StopIteration, transport.GitHubRequestError, ValueError, TypeError):
        return False
    return False


def _completed_codex_terminal(
    pr_number: int, head_sha: str, digest: str, generation_id: str, trigger_id: int, started_at: str
) -> ReviewCycle:
    return ReviewCycle(
        pr_number=pr_number,
        head_sha=head_sha,
        state="REVIEW_COMPLETED_NO_AUTHORITY",
        provider_id="codex",
        trigger_id=trigger_id,
        started_at=started_at,
        config_digest=digest,
        generation_id=generation_id,
    )


NATIVE_CODEX_PRIMARY = "native-codex"
NATIVE_CODEX_RECOVERY = "native-codex-recovery"


def trusted_native_ready_event(repository: str, pr_number: int, head_sha: str) -> bool:
    """Recognize only the protected unified Ready event, not an authority grant."""
    if (
        os.environ.get("GITHUB_ACTIONS") != "true"
        or os.environ.get("GITHUB_REPOSITORY") != repository
        or os.environ.get("GITHUB_EVENT_NAME") != "pull_request_target"
    ):
        return False
    try:
        event_path = os.environ.get("GITHUB_EVENT_PATH")
        if not event_path:
            return False
        with Path(event_path).open("rb") as stream:
            raw = stream.read(1024 * 1024 + 1)
        if len(raw) > 1024 * 1024:
            return False
        event = json.loads(raw)
        repo = event["repository"]
        pr = event["pull_request"]
        branch = repo["default_branch"]
        return (
            event["action"] == "ready_for_review"
            and repo["full_name"] == repository
            and type(event["number"]) is int
            and event["number"] == pr_number
            and isinstance(branch, str)
            and bool(branch)
            and os.environ.get("GITHUB_WORKFLOW_REF") == f"{repository}/{ACTIVE_REVIEW_WORKFLOW}@refs/heads/{branch}"
            and pr["base"]["repo"]["full_name"] == repository
            and pr["base"]["ref"] == branch
            and pr["state"] == "open"
            and pr["draft"] is False
            and pr["head"]["sha"] == head_sha
            and bool(re.fullmatch(r"[a-f0-9]{40}", head_sha))
        )
    except (OSError, KeyError, TypeError, ValueError):
        return False


def _codex_only_native_pool() -> bool:
    pool, error = pre_ready.load_reviewer_pool()
    if pool is None or error:
        return False
    agents = pre_ready.enabled_pool_reviewers(pool)
    return (
        len(agents) == 1
        and agents[0].get("id") == "codex"
        and agents[0].get("authority_eligible") is not False
        and str(agents[0].get("trigger_method") or "").startswith("github-review-request:")
    )


def ensure_collector(
    repository: str, token: str, pr_number: int, head_sha: str, generation_id: str = BASE_GENERATION_ID
) -> ReviewCycle:
    digest = reviewer_pool_config_digest()
    state, existing, _error = read_cycle(repository, token, pr_number, head_sha)
    # Root liveness invariant: if Codex has already completed this exact HEAD,
    # never spend another optional collector window waiting for the same provider.
    # Completion is deliberately mapped to the existing non-authoritative terminal
    # state; findings/approval remain owned by their canonical evidence paths.
    if (
        os.environ.get("GITHUB_ACTIONS") == "true"
        and os.environ.get("GITHUB_REPOSITORY") == repository
        and exact_head_codex_completion(repository, token, pr_number, head_sha)
    ):
        if (
            state == "present"
            and existing is not None
            and existing.config_digest == digest
            and existing.generation_id == generation_id
        ):
            if existing.state in {"REVIEW_CLEAR", "FINDINGS_OPEN", "REVIEW_COMPLETED_NO_AUTHORITY"}:
                return existing
            terminal = _completed_codex_terminal(
                pr_number, head_sha, digest, generation_id, int(existing.trigger_id or 0), existing.started_at
            )
            publish_cycle(repository, token, head_sha, cycle=terminal)
            return terminal
        run_id = current_run_id()
        if run_id is None:
            raise RuntimeError("trusted orchestration requires GITHUB_RUN_ID")
        terminal = _completed_codex_terminal(
            pr_number,
            head_sha,
            digest,
            generation_id,
            run_id,
            datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        )
        publish_cycle(repository, token, head_sha, cycle=terminal)
        return terminal
    if state == "present" and existing is not None and existing.config_digest == digest:
        if existing.generation_id == generation_id:
            # The same generation is idempotent: whatever happened to this head's
            # reviewers already happened for these exact claims and this exact
            # resolved-finding set, so nothing here may invoke them a second time.
            if existing.state in {"REVIEW_CLEAR", "FINDINGS_OPEN"} | TERMINAL_NONBLOCKING_STATES:
                return existing
            if existing.provider_id == NATIVE_CODEX_PRIMARY:
                # The native provider has an opportunity without holding a runner.
                budget = independent_review_opportunity_seconds()
                if not _older_than(existing.started_at, budget):
                    return existing
                try:
                    liveness, count = collector_liveness(repository, token, pr_number, head_sha, generation_id)
                except transport.GitHubRequestError:
                    liveness, count = "unreadable", 0
                if liveness != "missing" or count:
                    if not _older_than(existing.started_at, budget * ACTIVE_COLLECTOR_GRACE_MULTIPLIER):
                        return existing
                    terminal = ReviewCycle(
                        pr_number,
                        head_sha,
                        "REVIEW_TIMED_OUT",
                        existing.provider_id,
                        existing.trigger_id,
                        existing.started_at,
                        digest,
                        generation_id,
                    )
                    publish_cycle(repository, token, head_sha, cycle=terminal)
                    return terminal
                run_id = current_run_id()
                if run_id is None:
                    raise RuntimeError("trusted recovery requires GITHUB_RUN_ID")
                recovery = ReviewCycle(
                    pr_number,
                    head_sha,
                    "WAITING_FOR_REVIEWER",
                    NATIVE_CODEX_RECOVERY,
                    run_id,
                    datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    digest,
                    generation_id,
                )
                # Persist the one-shot recovery authorization before the mutation.
                # An ambiguous dispatch cannot authorize a second invocation.
                publish_cycle(repository, token, head_sha, cycle=recovery)
                dispatch_collector(repository, token, pr_number, head_sha, generation_id)
                return recovery
            # A completed successful collector must not leave an optional status
            # pending for the full reviewer-chain budget when its publisher failed.
            # Fail closed on unreadable run evidence, and never claim review clear.
            if existing.state in PENDING_STATES and existing.trigger_id is not None:
                try:
                    settled = completed_collector_settled(repository, token, existing)
                except (transport.GitHubRequestError, ValueError):
                    settled = False
                if settled:
                    # Collector completion may have published a terminal state meanwhile.
                    state_now, cycle_now, _ = read_cycle(repository, token, pr_number, head_sha)
                    if state_now != "present" or cycle_now is None:
                        return existing
                    if cycle_now != existing or cycle_now.state not in OPEN_CYCLE_STATES:
                        return cycle_now
                    # Revalidate correlated runs at the publication boundary. A
                    # duplicate dispatch may become visible after the first read.
                    # Unreadable evidence must never authorize a timeout.
                    try:
                        if not completed_collector_settled(repository, token, cycle_now):
                            return cycle_now
                    except (transport.GitHubRequestError, ValueError):
                        return cycle_now
                    terminal = ReviewCycle(
                        pr_number=existing.pr_number,
                        head_sha=existing.head_sha,
                        state="REVIEW_TIMED_OUT",
                        provider_id=existing.provider_id,
                        trigger_id=existing.trigger_id,
                        started_at=existing.started_at,
                        config_digest=existing.config_digest,
                        generation_id=existing.generation_id,
                    )
                    publish_cycle(repository, token, head_sha, cycle=terminal)
                    return terminal
            if existing.state in PENDING_STATES and _older_than(
                existing.started_at, independent_review_opportunity_seconds()
            ):
                # A correlated collector that is genuinely queued or in progress is
                # not finalized on the nominal deadline alone: that deadline is
                # measured from before dispatch, so GitHub's queue delay would be
                # spent out of it while the collector has not started running. In
                # that case no terminal transition is published at all -- the durable
                # pending record stands unchanged, so no competing terminal result
                # can exist here -- and control deliberately falls through to the
                # liveness/recovery branch below, which is unchanged.
                if not _active_collector_still_running(
                    repository, token, existing, independent_review_opportunity_seconds()
                ):
                    # A successful run owns its publication grace only within
                    # the same bounded active-collector ceiling. Otherwise a
                    # stale success plus a wedged retry could wait forever.
                    budget = independent_review_opportunity_seconds()
                    within_ceiling = not _older_than(existing.started_at, budget * ACTIVE_COLLECTOR_GRACE_MULTIPLIER)
                    if within_ceiling and existing.trigger_id is not None:
                        try:
                            runs = collector_runs(
                                repository, token, existing.pr_number, existing.head_sha, existing.generation_id
                            )
                            successful = [
                                run
                                for run in runs
                                if run.get("status") == "completed" and run.get("conclusion") == "success"
                            ]
                            if successful and not completed_collector_settled(repository, token, existing):
                                return existing
                        except (transport.GitHubRequestError, ValueError):
                            # Run-list lookup is not a status-publishing authority.
                            # The bounded optional timeout must remain live even
                            # when GitHub's run-list API is unavailable.
                            pass
                    terminal = ReviewCycle(
                        pr_number=existing.pr_number,
                        head_sha=existing.head_sha,
                        state="REVIEW_TIMED_OUT",
                        provider_id=existing.provider_id,
                        trigger_id=existing.trigger_id,
                        started_at=existing.started_at,
                        config_digest=existing.config_digest,
                        generation_id=existing.generation_id,
                    )
                    publish_cycle(repository, token, head_sha, cycle=terminal)
                    return terminal
                return existing
            if existing.provider_id == NATIVE_CODEX_RECOVERY:
                return existing
            if existing.trigger_id is not None and not collector_needs_dispatch(repository, token, existing):
                return existing
        elif not remediation_generation_admissible(repository, token, existing, generation_id):
            return existing

    run_id = current_run_id()
    if run_id is None:
        raise RuntimeError("trusted orchestration requires GITHUB_RUN_ID")

    # The branch above is not the only idempotency boundary: it only fires when
    # `read_cycle` itself reports "present" with a matching digest. A stale,
    # missing, or racy read of the commit-status cycle -- two reconciles landing
    # close together, or any other reason the status observation disagrees with
    # reality -- must never fall through to a blind duplicate dispatch when a
    # collector run correlated to this exact (PR, head, generation) is already
    # active or has already succeeded. This check is independent of whatever
    # `read_cycle` answered, and unreadable evidence fails closed rather than
    # authorising a dispatch it cannot rule out as a duplicate.
    try:
        liveness, count = collector_liveness(repository, token, pr_number, head_sha, generation_id)
    except transport.GitHubRequestError as exc:
        raise RuntimeError(
            f"collector correlation evidence unavailable for PR #{pr_number} at {head_sha[:10]}; "
            f"refusing to risk a duplicate dispatch: {exc}"
        ) from exc

    if (
        state == "absent"
        and liveness == "missing"
        and count == 0
        and generation_id == BASE_GENERATION_ID
        and trusted_native_ready_event(repository, pr_number, head_sha)
        and _codex_only_native_pool()
    ):
        native = ReviewCycle(
            pr_number,
            head_sha,
            "WAITING_FOR_REVIEWER",
            NATIVE_CODEX_PRIMARY,
            run_id,
            datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            digest,
            generation_id,
        )
        publish_cycle(repository, token, head_sha, cycle=native)
        return native

    # Persist the dispatch identity and liveness timestamp *before* dispatch.
    # This status is the durable idempotency record: if GitHub accepts the
    # workflow dispatch and this process dies immediately afterwards, the next
    # reconciliation observes a dispatched cycle and checks correlated collector
    # runs instead of blindly issuing a duplicate dispatch. If dispatch itself
    # never produces a run, the bounded liveness grace permits one recovery.
    cycle = ReviewCycle(
        pr_number=pr_number,
        head_sha=head_sha,
        state="WAITING_FOR_REVIEWER",
        provider_id="",
        trigger_id=run_id,
        started_at=datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        config_digest=digest,
        generation_id=generation_id,
    )
    publish_cycle(repository, token, head_sha, cycle=cycle)
    if liveness not in {"active", "completed"}:
        dispatch_collector(repository, token, pr_number, head_sha, generation_id)
    return cycle


class ReviewRequestBlocked(RuntimeError):
    """The exact-head prerequisites are complete but the review request is not.

    This is distinct from "not ready yet". Once the trusted prerequisite has
    succeeded, no further reconcile of the same immutable head can change the
    answer on its own: the pre-ready review request is a committed artifact, so
    a new valid one only appears with a new commit. Silently returning here is
    what let PR #540 report a successful Reconcile while never publishing an
    exact-head orchestration cycle.
    """


class ReviewRequestReadiness(NamedTuple):
    """Why orchestration may or may not begin for one exact head.

    The reason is carried rather than discarded so the reconcile can report
    the precise blocker instead of a bare success, and so a blocked head is
    distinguishable from a prerequisite that is still running.
    """

    ready: bool
    claims_id: str
    reason: str
    prerequisite_state: str


#: One-time, owner-authorized root-of-trust migration identity (Issue #541).
#:
#: The separated orchestrator -- Review Opportunity independent of Candidate
#: Admission -- is contributed by PR #535, but Hunter intentionally executes
#: orchestration from the default branch, so the candidate cannot activate its
#: own trust-boundary change. That is the same irreducible bootstrap limitation
#: ``scripts/hunter_controller_admission.py`` documents, and it is resolved the
#: same way: a human-authorized root-of-trust cutover, structurally identical to
#: the ``bootstrap_external_review_469.py`` bridge that installed the reviewer
#: orchestration controller for PR #473.
#:
#: This grants exactly one thing: for this one trusted migration identity, the
#: Review Opportunity path is no longer gated behind the trusted preflight, so an
#: independently authenticated review can be collected for a candidate that is
#: blocked from admission. It grants NOTHING else. Candidate admission, ingress
#: provenance, verified signatures, the trusted hosted preflight, deterministic
#: gates, governance, merge readiness and owner approval are all read from
#: their own trusted evidence and remain fail-closed; a completed review carries
#: no merge authority.
#:
#: The identity is a literal in trusted default-branch code compared against the
#: pull request the hosted workflow itself derived from GitHub. It is never read
#: from candidate content, so no pull request, commit, file, comment or status
#: can assert or extend it, and no future candidate can opt itself in.
#:
#: It expires by deletion. Once the permanent separated orchestrator is the
#: default-branch norm, this block is removed and nothing widens: the ordinary
#: path returns to consulting the preflight, and the migration identity stops
#: existing. Deleting the block is a strictly narrowing change.
REVIEW_OPPORTUNITY_MIGRATION_IDENTITIES = frozenset({("fafa33/Project-Hunter", 535)})

#: ``read_head_pre_ready_review`` states that mean a review request is committed
#: for this exact head but can never be dispatched as it stands. Both are terminal
#: for that head: the request is a committed artifact, so it cannot resolve
#: itself, and swallowing either one makes reconcile exit successfully with no
#: reviewer ever dispatched. "absent" and "unavailable" are deliberately not here
#: -- nothing is committed yet, or trusted GitHub evidence is transiently
#: unreadable -- so both keep the ordinary retryable path.
TERMINAL_REQUEST_STATES = frozenset({"present", "invalid"})


def _review_opportunity_migration(repository: str, pr_number: int) -> bool:
    """Whether this pull request is the trusted root-of-trust migration identity."""

    return (repository, int(pr_number)) in REVIEW_OPPORTUNITY_MIGRATION_IDENTITIES


def review_request_state(repository: str, token: str, pr_number: int, head_sha: str) -> ReviewRequestReadiness:
    """Whether this head carries a current review request, and which claims it is.

    The claims digest is returned with the readiness answer because the
    remediation generation is bound to it: resolving the request twice would let
    the generation be derived from claims the dispatch decision never saw. The
    blocking reason is returned for the same reason -- a readiness decision
    nobody can explain is a readiness decision nobody can act on.
    """

    import hunter_governance_review_v2 as governance

    migration = _review_opportunity_migration(repository, pr_number)
    if migration:
        # Review Opportunity for the trusted migration identity is not gated on
        # Candidate Admission. Its prerequisite is the exact-head request below,
        # so an absent request stays retryable and a present-but-unusable one
        # stays terminal for this head.
        prerequisite_state = "review-opportunity"
    else:
        preflight_state, preflight_reason = governance.read_verified_upgrade_status(
            repository, token, head_sha, pr_number
        )
        if preflight_state != "success":
            return ReviewRequestReadiness(
                False, "", f"exact-head trusted prerequisite is {preflight_state}: {preflight_reason}", preflight_state
            )
        prerequisite_state = preflight_state
    request_state, document, request_error = governance.read_head_pre_ready_review(repository, token, head_sha)
    if migration:
        prerequisite_state = request_state
    if request_state != "present" or not isinstance(document, dict):
        return ReviewRequestReadiness(
            False,
            "",
            f"exact-head pre-ready review request is {request_state} at {head_sha[:10]}: {request_error or 'absent'}",
            prerequisite_state,
        )
    request = document.get("review_request")
    if not (
        isinstance(request, dict)
        and request.get("schema") == "hunter.review-request.v1"
        and isinstance(request.get("claims_id"), str)
        and len(request["claims_id"]) == 64
    ):
        if migration:
            prerequisite_state = "present"
        return ReviewRequestReadiness(
            False,
            "",
            f"exact-head pre-ready review request at {head_sha[:10]} carries no usable review_request claims binding",
            prerequisite_state,
        )
    valid, reason = governance.valid_current_review_request(repository, token, pr_number, head_sha, document)
    if not valid:
        if migration:
            prerequisite_state = "present"
        return ReviewRequestReadiness(
            False,
            "",
            f"exact-head pre-ready review request at {head_sha[:10]} is not valid for this head: {reason}",
            prerequisite_state,
        )
    return ReviewRequestReadiness(True, str(request["claims_id"]), "", prerequisite_state)


def review_prerequisites_ready(repository: str, token: str, pr_number: int, head_sha: str) -> bool:
    return review_request_state(repository, token, pr_number, head_sha).ready


def exact_head_codex_clear_exists(repository: str, token: str, pr_number: int, head_sha: str, claims_id: str) -> bool:
    """Whether governance would adopt the latest Codex review of ``head_sha`` as a clear.

    Dispatch is skipped only when governance's own latest-review selection and
    adoption predicate accept the review. An older clear superseded by a later
    finding, change request or dismissal, a clear that hides findings, and a
    malformed collection (which governance rejects whole) all dispatch as before.
    """

    import hunter_governance_review_v2 as governance

    reviews: list[Any] = []
    page = 1
    while True:
        batch = request_json(repository, token, "GET", f"pulls/{pr_number}/reviews?per_page=100&page={page}")
        if not isinstance(batch, list):
            return False
        reviews.extend(batch)
        if len(batch) < 100:
            break
        page += 1
    # Raw GitHub reviews carry no Hunter claims provenance.  Do not synthesize
    # it here: only governance's trusted collector-trigger binding may do that.
    # A manual/unbound clear must therefore not suppress collector dispatch.
    try:
        return governance.latest_codex_review_is_exact_head_clear(reviews, head_sha, claims_id)
    except ValueError:
        return False


class ReconcileHeadChanged(RuntimeError):
    """The controller observed a different PR head than its trusted invocation."""


def ensure_current(repository: str, token: str, pr_number: int, expected_head: str | None = None) -> ReviewCycle | None:
    pr = request_json(repository, token, "GET", f"pulls/{pr_number}")
    if not isinstance(pr, dict) or str(pr.get("state") or "") != "open":
        return None
    # Issue #534: a Draft PR must never start a candidate review cycle, even
    # though every other trigger that reaches here (schedule sweep, review
    # events, workflow_run) iterates or fires without first checking draft
    # state itself. This is enforced here, once, rather than relied upon
    # indirectly. The cutover below removes the preflight gate for one trusted
    # migration identity, so this guard is what keeps a Draft head from gaining
    # review authority through it: the ordinary path was incidentally protected
    # by the preflight, the migration path would not be.
    if bool(pr.get("draft")):
        return None
    head_sha = str((pr.get("head") or {}).get("sha") or "")
    if not head_sha:
        raise RuntimeError("current pull-request head is unavailable")
    if expected_head is not None and (not re.fullmatch(r"[0-9a-f]{40}", expected_head) or head_sha != expected_head):
        raise ReconcileHeadChanged(
            f"PR #{pr_number} head changed during reconcile; expected {expected_head}, got {head_sha}"
        )
    readiness = review_request_state(repository, token, pr_number, head_sha)
    if not readiness.ready:
        # A prerequisite that is still pending or running retries on its own:
        # the trusted upgrade status and the scheduled sweep both re-enter here.
        # A prerequisite that already succeeded cannot resolve itself, because
        # the request is a committed artifact of the head. That case must not
        # disappear into a successful reconcile with no future orchestration
        # opportunity, so it is reported instead of swallowed.
        if readiness.prerequisite_state == "success":
            raise ReviewRequestBlocked(
                f"exact-head review orchestration cannot start for PR #{pr_number} at {head_sha[:10]}: "
                f"{readiness.reason}. Trusted preflight already passed, so this head needs a pre-ready review "
                f"request committed for it; reconcile will start orchestration as soon as one is."
            )
        # The migration identity's prerequisite is the request itself, so a
        # request that exists for this head but cannot be used is terminal and is
        # reported rather than swallowed. That covers a committed request that is
        # present but unusable AND a request that is present-but-unreadable
        # ("invalid"): both are a committed artifact of this exact head that will
        # never become dispatchable on its own. Reporting only "present" let an
        # "invalid" request return None, so reconcile exited successfully and the
        # head silently stalled with no reviewer ever dispatched. "absent" stays
        # retryable (nothing is committed yet) and "unavailable" stays retryable
        # (trusted GitHub evidence is transiently unreadable); neither is a defect
        # in the head.
        if readiness.prerequisite_state in TERMINAL_REQUEST_STATES:
            raise ReviewRequestBlocked(
                f"exact-head review orchestration cannot start for PR #{pr_number} at {head_sha[:10]}: "
                f"{readiness.reason}. This head carries a pre-ready review request that is not usable for it; "
                f"reconcile will start orchestration as soon as a usable one is committed."
            )
        return None
    # Derived here, never accepted from a dispatch input or from candidate prose:
    # the generation is what authorises one more reviewer invocation, so only
    # trusted GitHub review-thread state may decide it.
    # An authenticated Codex clear of this exact HEAD is already review
    # authority for it, whatever order triggers and reviews happened in, and
    # governance adopts it directly. Asking Codex again about unchanged content
    # would only add a redundant bot request, so none is dispatched. A new HEAD
    # has no such clear and dispatches as usual.
    if exact_head_codex_clear_exists(repository, token, pr_number, head_sha, readiness.claims_id):
        return None
    generation_id = current_remediation_generation(repository, token, pr_number, head_sha, readiness.claims_id)
    return ensure_collector(repository, token, pr_number, head_sha, generation_id)


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(description="Hunter trusted review orchestrator")
    sub = result.add_subparsers(dest="command", required=True)
    ensure = sub.add_parser("ensure")
    ensure.add_argument("--repository", required=True)
    ensure.add_argument("--pr", type=int, required=True)
    ensure.add_argument("--expected-head")
    complete = sub.add_parser("collector-complete")
    complete.add_argument("--repository", required=True)
    complete.add_argument("--pr", type=int, required=True)
    complete.add_argument("--head", required=True)
    complete.add_argument("--run-id", type=int, required=True)
    return result


def main() -> int:
    args = parser().parse_args()
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or ""
    try:
        if args.command == "collector-complete":
            try:
                publish_collector_completion(args.repository, token, args.pr, args.head, args.run_id)
            except transport.GitHubUnavailable as exc:
                # The collector's completed run and uploaded artifacts remain evidence.
                # A transient status-publication outage must not turn that run into a
                # failed collector and trigger duplicate reviewer dispatches.
                print(f"::warning::Collector completion publication pending: {exc}", file=sys.stderr)
            # Best effort and fail closed: the completion marker above is already durable, and an unusable receipt
            # leaves the cycle open for the reconcile backstop rather than failing a collector that did its job.
            try:
                outcome = finalize_exhausted_pool(
                    args.repository, token, args.pr, args.head, args.run_id, Path(COLLECTOR_RESULTS_FILE)
                )
            except Exception as exc:
                outcome = f"SKIPPED: finalization raised {type(exc).__name__}: {exc}"
            print(f"Collector finalization: {outcome}")
        else:
            ensure_current(args.repository, token, args.pr, args.expected_head)
        return 0
    except ReconcileHeadChanged as exc:
        print(f"::warning::Reconcile HEAD race: {exc}", file=sys.stderr)
        return 5
    except ReviewRequestBlocked as exc:
        # Dedicated CLI outcome: the exact-head review prerequisite is blocked,
        # not an orchestrator execution error. The trusted reconcile emits a
        # visible warning and keeps admission fail-closed; only a new authenticated
        # review request for a new HEAD can unblock this state.
        print(f"::warning::WAITING_FOR_EXACT_HEAD_REVIEW: {exc}", file=sys.stderr)
        return 3
    except transport.GitHubUnavailable as exc:
        print(f"Review orchestration infrastructure unavailable; remaining pending: {exc}", file=sys.stderr)
        return 4
    except Exception as exc:
        print(f"Review orchestration failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


def collector_receipt_problem(
    receipt, *, repository, pr_number, head_sha, run_id, run_attempt=None, generation_id=None
):
    if not isinstance(receipt, dict):
        return "receipt is not an object"
    expected = {
        "schema": COLLECTOR_RESULTS_SCHEMA,
        "repository": repository,
        "pr_number": pr_number,
        "head_sha": head_sha,
        "run_id": run_id,
    }
    if run_attempt is not None:
        expected["run_attempt"] = run_attempt
    for name, value in expected.items():
        if receipt.get(name) != value or type(receipt.get(name)) is not type(value):
            return f"receipt {name} does not match the run it was minted for"
    for name in ("claims_id", "configuration_digest"):
        if not isinstance(receipt.get(name), str) or not re.fullmatch(r"[0-9a-f]{64}", receipt[name]):
            return f"receipt {name} is missing or malformed"
    generation = receipt.get("remediation_generation_id", "")
    if generation_id is not None and generation != generation_id:
        return "receipt belongs to another remediation generation"
    attempts = receipt.get("attempts")
    if not isinstance(attempts, list) or not all(isinstance(item, dict) for item in attempts):
        return "receipt attempts are malformed"
    return ""


if __name__ == "__main__":
    raise SystemExit(main())
