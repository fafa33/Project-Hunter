"""Whether pull-request CI may reuse the trusted hosted exact-head proof.

Issue #415: ``Quality Gates`` re-ran the identical full repository suite on the
identical candidate content simply because a pull request existed. Where the
integration tree GitHub produced is byte-for-byte the tree the trusted branch
preflight already validated, that second run establishes nothing the first did
not, and it is the single largest avoidable delay between a final code change
and a reviewable pull request.

Reuse is authorized by two things this job cannot forge and one it recomputes:

1. **Tree identity.** ``git`` content addressing decides whether the merge tree
   and the validated candidate tree are the same content. They diverge as soon
   as ``main`` advances with anything the candidate does not already contain,
   and a divergent integration tree is genuinely different work -- so it is
   validated in full, exactly as before.
2. **The trusted run record.** The successful exact-head ``Hunter / Pre-PR
   Preflight`` push run is read from the Actions API by immutable head SHA. It
   is the same evidence the trusted default-branch controller requires for
   candidate admission, and no writer on any channel can mint it. "Latest
   green" is never consulted.
3. **The pinned toolchain.** Both runs install from the same pinned files in
   the same tree, so a runner that matches the pin matches the other run.

Everything else fails closed onto running the full lane: a different event, a
missing or unsuccessful run, unavailable Git or API evidence, a tests-first-red
head, a toolchain that does not match its pin, or a receipt that does not verify.
Refusing reuse is always safe; it costs time, not proof.

Reuse is deliberately non-blocking. A queued or in-progress trusted run is not proof yet,
so CI immediately runs its own full lane instead of polling another workflow. This keeps
validation reuse an optimization rather than a cross-workflow synchronization boundary;
correctness never depends on timing, and PR latency cannot be held by another run.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import math
import os
import re
import subprocess
import time
import urllib.error
import urllib.request
import zipfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

import hunter_github_transport as transport
import hunter_validation_receipt as receipts

ROOT = Path(__file__).resolve().parents[1]

#: The one hosted workflow whose successful exact-head run is full repository
#: proof. These must stay identical to the trusted default-branch controller's
#: constants; a regression test pins them together rather than importing the
#: controller into an untrusted CI job.
PRE_PR_WORKFLOW_NAME = "Hunter / Pre-PR Preflight"
PRE_PR_WORKFLOW_PATH = ".github/workflows/hunter-pre-pr-preflight.yml"

#: A tests-first-red head is a declared hygiene signal, never full proof, so a
#: head carrying the marker can never authorize skipping the full lane.
MODE_MARKER = ".hunter-preflight-mode"

#: Reuse is a non-blocking optimization, never a synchronization boundary.
#: A pending trusted run is not proof yet; CI validates independently immediately.
#: This invariant prevents cross-workflow polling from becoming PR latency.
PRODUCED_BY = "hunter-pre-pr-preflight"
RUN_PENDING_STATUSES = frozenset({"queued", "in_progress", "requested", "waiting", "pending"})

# Issue #606: a successful push job is not automatically a newly executed full
# suite. Its authoritative job record carries a named proof-mode marker, and
# that mode is folded into the canonical proof digest. Consumers can therefore
# distinguish full execution from a verified current-HEAD-bound equivalence.
PROOF_MODE_FULL = "full-execution"
PROOF_MODE_REUSE = "verified-reuse"
PROOF_MODE_STEP_PREFIX = "Hunter proof mode: "
# Hosted workflow timeout is 30 minutes; an additional 15 minutes covers queue
# propagation without treating a stranded run as pending indefinitely.
PENDING_PROOF_DEADLINE_SECONDS = 45 * 60

Fetch = Callable[[str, str, str], Any]


@dataclass(frozen=True)
class ReuseDecision:
    reusable: bool
    reason: str
    pending: bool = False


def _fetch(repository: str, token: str, path: str) -> Any:
    return transport.request_rest_json(
        url=f"https://api.github.com/repos/{repository}/{path}",
        method="GET",
        headers={},
        data=None,
        token=token,
        what=f"GET {path}",
    )


def trusted_branch_preflight_run(runs: Sequence[Any], head_sha: str) -> tuple[dict[str, Any] | None, str]:
    """The exact-head branch preflight run, or why none of these qualifies.

    Every field is matched, not just the name: a run of some other workflow that
    merely calls itself the same thing, a re-dispatch under a different event,
    or a run belonging to another head are all rejected rather than accepted as
    proof of this candidate.
    """
    matching = [
        run
        for run in runs
        if isinstance(run, dict)
        and str(run.get("head_sha") or "") == head_sha
        and str(run.get("name") or "") == PRE_PR_WORKFLOW_NAME
        and str(run.get("path") or "") == PRE_PR_WORKFLOW_PATH
        and str(run.get("event") or "") == "push"
    ]
    if not matching:
        return None, f"no exact-head {PRE_PR_WORKFLOW_NAME} push run exists for {head_sha}"

    # The Actions API may return overlapping pages or contradictory snapshots.
    # Never select a successful record when the same run/attempt has competing
    # terminal or in-flight evidence: an ambiguous authority is no authority.
    identities: dict[tuple[int, int], tuple[str, str]] = {}
    try:
        for run in matching:
            identity = (int(run["id"]), int(run.get("run_attempt", 1)))
            if identity[0] <= 0 or identity[1] <= 0:
                raise ValueError("nonpositive run/attempt")
            outcome = (str(run.get("status") or ""), str(run.get("conclusion") or ""))
            if identity in identities and identities[identity] != outcome:
                return None, "conflicting authoritative snapshots for one run/attempt"
            identities[identity] = outcome
    except (KeyError, TypeError, ValueError, OverflowError):
        return None, "exact-head proof run/attempt identity is malformed"

    # A rerun of one Actions run increments run_attempt without changing id.
    # An older successful attempt must never authorize a newer failed attempt.
    try:
        latest = max(
            matching,
            key=lambda run: (int(run.get("id")), int(run.get("run_attempt", 1))),
        )
        if int(latest.get("id")) <= 0 or int(latest.get("run_attempt", 1)) <= 0:
            raise ValueError("nonpositive run identity")
    except (TypeError, ValueError, OverflowError):
        return None, "exact-head proof run/attempt identity is malformed"
    status = str(latest.get("status") or "")
    if status != "completed":
        # Only a status that is genuinely still moving is waited on. An unreadable
        # status is not evidence that the run is progressing, so it fails closed
        # instead of being treated as pending indefinitely.
        if status in RUN_PENDING_STATUSES:
            return latest, f"exact-head {PRE_PR_WORKFLOW_NAME} is {status}"
        return None, f"exact-head {PRE_PR_WORKFLOW_NAME} reports unreadable status {status or 'unknown'}"
    conclusion = str(latest.get("conclusion") or "")
    if conclusion != "success":
        return None, f"exact-head {PRE_PR_WORKFLOW_NAME} concluded {conclusion or 'unknown'}"
    return latest, ""


def _run_produced_at(run: dict[str, Any]) -> tuple[datetime | None, str]:
    raw = str(run.get("updated_at") or run.get("created_at") or "").strip()
    if not raw:
        return None, "trusted run record carries no completion time"
    try:
        moment = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None, f"trusted run record completion time is unreadable: {raw!r}"
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment.astimezone(UTC), ""


@dataclass(frozen=True)
class CandidateEvidence:
    """The identities a reusable proof must be bound to, computed once per decision."""

    head_sha: str
    integration: str
    candidate: str
    definition: str
    toolchain: str


def candidate_evidence(
    root: Path,
    *,
    event_name: str,
    head_sha: str,
    trusted_definition_root: Path | None = None,
) -> tuple[CandidateEvidence | None, str]:
    """Everything decidable without the API, or why this candidate cannot reuse proof.

    Kept separate from the run record so a bounded wait recomputes no Git evidence:
    the tree, definition and toolchain identities cannot change while this job waits,
    so re-deriving them on every poll would cost subprocess work and prove nothing.
    """
    if event_name != "pull_request":
        return None, f"{event_name or 'unknown'} events validate their own tree in full"
    if not receipts.is_object_sha(head_sha):
        return None, "no exact candidate head SHA is available"
    if (root / MODE_MARKER).exists():
        return None, "a tests-first-red head is never full repository proof"

    try:
        integration = receipts.content_identity(root)
        candidate = receipts.commit_tree_identity(root, head_sha)
        definition = receipts.definition_identity(root)
        pinned = receipts.toolchain_identity(receipts.pinned_toolchain(root))
        if trusted_definition_root is None:
            # Existing execution consumers still verify their actual installed tools.
            toolchain = receipts.toolchain_identity(receipts.measured_toolchain())
        else:
            # This verifier does not execute the suite. Verify the exact
            # definition and pins against the already trusted producer; the
            # producer's authenticated job steps must prove actual execution.
            if definition != receipts.definition_identity(trusted_definition_root):
                return None, "candidate proof definition differs from the trusted producer"
            if pinned != receipts.toolchain_identity(receipts.pinned_toolchain(trusted_definition_root)):
                return None, "candidate toolchain pins differ from the trusted producer"
            toolchain = pinned
    except receipts.ValidationEvidenceUnavailable as exc:
        return None, f"validation identity evidence is unavailable ({exc})"

    if integration != candidate:
        return None, "the integration tree differs from the validated candidate tree, so it is different work"
    if trusted_definition_root is not None and receipts.resolve_head_sha(root) != head_sha:
        return None, "proof-only checkout is not the exact candidate HEAD"
    if toolchain != pinned:
        return None, "this runner's toolchain does not match the toolchain the tree pins"
    return CandidateEvidence(head_sha, integration, candidate, definition, toolchain), ""


def _authoritative_runs(
    repository: str, token: str, head_sha: str, fetch: Fetch | None, *, require_complete: bool = False
) -> tuple[list[Any] | None, str]:
    payload = (fetch or _fetch)(
        repository,
        token,
        f"actions/runs?head_sha={quote(head_sha, safe='')}&event=push&per_page=100",
    )
    if not isinstance(payload, dict):
        return None, "branch preflight run evidence is malformed"
    runs = payload.get("workflow_runs")
    if not isinstance(runs, list):
        return None, "workflow_runs payload is malformed"
    if require_complete and (
        type(payload.get("total_count")) is not int or payload["total_count"] != len(runs) or len(runs) > 100
    ):
        return None, "proof-only run evidence incomplete"
    return runs, ""


def decide_from_runs(runs: list[Any], evidence: CandidateEvidence, *, now: datetime | None = None) -> ReuseDecision:
    """Decide reuse from the authoritative run record and the identities it must match."""
    run, problem = trusted_branch_preflight_run(runs, evidence.head_sha)
    if run is None:
        return ReuseDecision(False, problem)
    if problem:
        # Pending is not an unlimited permission to keep readiness unresolved.
        # A timed-out or unreadable run remains fail-closed and actionable.
        # A rerun keeps the original created_at. Measure the current
        # attempt instead, or a fresh rerun is falsely declared timed out.
        attempt = int(run.get("run_attempt", 1))
        status = str(run.get("status") or "")
        raw = str(run.get("run_started_at") or "").strip()
        if not raw:
            if attempt == 1:
                raw = str(run.get("created_at") or run.get("updated_at") or "").strip()
            elif status in {"queued", "requested", "waiting", "pending"}:
                raw = str(run.get("updated_at") or "").strip()
        try:
            started = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            if started.tzinfo is None:
                raise ValueError("missing timezone")
            elapsed = ((now or datetime.now(UTC)) - started.astimezone(UTC)).total_seconds()
        except ValueError:
            return ReuseDecision(False, "exact-head proof pending timestamp is unavailable")
        if elapsed < -60 or elapsed > PENDING_PROOF_DEADLINE_SECONDS:
            return ReuseDecision(False, "exact-head proof exceeded bounded pending deadline")
        return ReuseDecision(False, problem, pending=True)
    produced_at, problem = _run_produced_at(run)
    if produced_at is None:
        return ReuseDecision(False, problem)

    receipt = receipts.ValidationReceipt(
        lane=receipts.FULL_LANE,
        result=receipts.PASSED,
        head_sha=evidence.head_sha,
        content_identity=evidence.candidate,
        definition_identity=evidence.definition,
        toolchain_identity=evidence.toolchain,
        produced_at=produced_at,
        produced_by=PRODUCED_BY,
    )
    expected = receipts.ValidationIdentity(
        content=evidence.integration, definition=evidence.definition, toolchain=evidence.toolchain
    )
    blocker = receipts.verify(receipt, expected, head_sha=evidence.head_sha, now=now)
    if blocker is not None:
        return ReuseDecision(False, blocker)

    return ReuseDecision(
        True,
        f"the trusted exact-head {PRE_PR_WORKFLOW_NAME} already validated this exact tree ({evidence.candidate})",
    )


def proof_execution_mode(job: dict[str, Any]) -> tuple[str, str]:
    """Whether the authoritative job executed the full suite or verified reuse.

    The mode is read from the job's own named step record, never from a
    caller-supplied label. A missing marker means a historical full run; an
    ambiguous, unknown or unsuccessful marker fails closed.
    """
    steps = job.get("steps")
    if not isinstance(steps, list):
        return PROOF_MODE_FULL, ""
    markers: list[tuple[str, str]] = []
    for step in steps:
        if not isinstance(step, dict):
            continue
        name = str(step.get("name") or "")
        if not name.startswith(PROOF_MODE_STEP_PREFIX):
            continue
        conclusion = str(step.get("conclusion") or "")
        # GitHub lists skipped steps too; only the marker that actually ran
        # describes how this job established its outcome.
        if conclusion == "skipped":
            continue
        markers.append((name[len(PROOF_MODE_STEP_PREFIX) :], conclusion))
    if not markers:
        return PROOF_MODE_FULL, ""
    if len(markers) != 1:
        return "", "ambiguous proof mode markers"
    mode, conclusion = markers[0]
    if mode not in (PROOF_MODE_FULL, PROOF_MODE_REUSE):
        return "", f"unknown proof mode {mode!r}"
    if conclusion != "success":
        return "", "proof mode marker did not succeed"
    return mode, ""


def _canonical_job_proof_with_mode(
    repository: str,
    token: str,
    run: dict[str, Any],
    head_sha: str,
    fetch: Fetch | None,
    jobs_payload: dict[str, Any] | None = None,
) -> tuple[str | None, str, str]:
    """The canonical digest and its execution mode from one immutable job snapshot.

    GitHub Actions is the producer; this is a read-only canonical receipt, not
    a candidate-authored status or a second proof publisher.
    """
    try:
        run_id = int(run["id"])
        attempt = int(run.get("run_attempt", 1))
        if run_id <= 0 or attempt <= 0:
            raise ValueError("nonpositive run identity")
        # One validated snapshot supplies both the digest claims and the job
        # identity. Callers that already fetched the jobs pass that exact
        # snapshot here so a second, contradictory API read cannot authorize
        # reuse.
        payload = jobs_payload
        if payload is None:
            payload = (fetch or _fetch)(
                repository, token, f"actions/runs/{run_id}/attempts/{attempt}/jobs?per_page=100"
            )
        if not isinstance(payload, dict) or not isinstance(payload.get("jobs"), list):
            return None, "", "trusted proof job evidence is malformed"
        jobs = [
            job for job in payload["jobs"] if isinstance(job, dict) and job.get("name") == "Hunter Pre-PR Preflight"
        ]
        if len(jobs) != 1:
            return None, "", "trusted proof must have exactly one authoritative preflight job"
        job = jobs[0]
        job_id = int(job["id"])
        if job_id <= 0 or job.get("run_id") != run_id:
            return None, "", "trusted proof job/run binding is invalid"
        if job.get("status") != "completed" or job.get("conclusion") != "success":
            return None, "", "trusted proof authoritative job did not succeed"
        mode, mode_problem = proof_execution_mode(job)
        if mode_problem:
            return None, "", mode_problem
        claims = {
            "schema": "hunter.canonical-proof-outcome/1",
            "repository": repository,
            "head_sha": head_sha,
            "workflow": PRE_PR_WORKFLOW_PATH,
            "run_id": run_id,
            "run_attempt": attempt,
            "job_id": job_id,
            "conclusion": "success",
            "execution_mode": mode,
            "provenance": "github-actions-api",
        }
        digest = hashlib.sha256(json.dumps(claims, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        return f"sha256:{digest}", mode, ""
    except (KeyError, TypeError, ValueError, OverflowError) as exc:
        return None, "", f"trusted proof job identity is invalid ({type(exc).__name__})"


def _canonical_job_proof(
    repository: str,
    token: str,
    run: dict[str, Any],
    head_sha: str,
    fetch: Fetch | None,
    jobs_payload: dict[str, Any] | None = None,
) -> tuple[str | None, str]:
    """Backward-compatible digest-only view of the canonical proof outcome."""
    digest, _mode, problem = _canonical_job_proof_with_mode(
        repository, token, run, head_sha, fetch, jobs_payload=jobs_payload
    )
    return digest, problem


# In proof-only mode the verifier installs nothing. Instead require complete
# GitHub-native evidence that the immutable, definition-matched producer ran
# its pinned Python setup, constrained project install, focused proof and full
# gate chain. Missing legacy step metadata is not authority for this new mode.
_PRODUCER_STEPS = (
    "Checkout",
    "Set up Python",
    "Install project",
    "Select exact-head preflight mode",
    "Fail fast on mapped changed-file regressions",
    "Run shared deterministic preflight",
    "Hunter proof mode: full-execution",
)


def _proof_only_jobs(
    repository: str, head_sha: str, run: dict[str, Any], token: str, fetch: Fetch | None
) -> tuple[dict[str, Any] | None, str]:
    repo = run.get("repository")
    head_repo = run.get("head_repository")
    if not isinstance(repo, dict) or repo.get("full_name") != repository:
        return None, "proof run repository identity unavailable or foreign"
    if not isinstance(head_repo, dict) or head_repo.get("full_name") != repository:
        return None, "proof run head repository identity unavailable or foreign"
    run_id, attempt = run.get("id"), run.get("run_attempt")
    if type(run_id) is not int or run_id <= 0 or type(attempt) is not int or attempt <= 0:
        return None, "proof run or attempt identity malformed"
    payload = (fetch or _fetch)(repository, token, f"actions/runs/{run_id}/attempts/{attempt}/jobs?per_page=100")
    if not isinstance(payload, dict) or not isinstance(payload.get("jobs"), list):
        return None, "proof-only job evidence malformed"
    records = payload["jobs"]
    if type(payload.get("total_count")) is not int or payload["total_count"] != len(records) or len(records) > 100:
        return None, "proof-only job evidence incomplete"
    jobs = [job for job in records if isinstance(job, dict) and job.get("name") == "Hunter Pre-PR Preflight"]
    if len(jobs) != 1:
        return None, "proof-only requires one authoritative validation job"
    job = jobs[0]
    if job.get("head_sha") != head_sha or job.get("run_id") != run_id or job.get("run_attempt") != attempt:
        return None, "proof-only job head/run/attempt binding invalid"
    steps = job.get("steps")
    if not isinstance(steps, list):
        return None, "proof-only producer step evidence missing"
    previous_number = 0
    for name in _PRODUCER_STEPS:
        matches = [step for step in steps if isinstance(step, dict) and step.get("name") == name]
        if len(matches) != 1:
            return None, f"proof-only producer step missing or ambiguous: {name}"
        step = matches[0]
        number = step.get("number")
        if (
            step.get("status") != "completed"
            or step.get("conclusion") != "success"
            or type(number) is not int
            or number <= previous_number
        ):
            return None, f"proof-only producer step did not execute successfully in order: {name}"
        previous_number = number
    mode, problem = proof_execution_mode(job)
    if problem or mode != PROOF_MODE_FULL:
        return None, problem or "proof-only producer did not execute the full suite"
    return payload, ""


def resolve(
    root: Path,
    *,
    event_name: str,
    head_sha: str,
    repository: str,
    token: str,
    now: datetime | None = None,
    fetch: Fetch | None = None,
    trusted_definition_root: Path | None = None,
) -> ReuseDecision:
    """Decide whether this job may stand on the trusted exact-head proof, without waiting."""
    try:
        evidence, blocker = candidate_evidence(
            root, event_name=event_name, head_sha=head_sha, trusted_definition_root=trusted_definition_root
        )
    except (OSError, receipts.ValidationEvidenceUnavailable) as exc:
        return ReuseDecision(False, f"proof identity unavailable ({exc})")
    if evidence is None:
        return ReuseDecision(False, blocker)
    try:
        runs, problem = _authoritative_runs(
            repository, token, head_sha, fetch, require_complete=trusted_definition_root is not None
        )
    except Exception as exc:  # noqa: BLE001 - any failure here must fall back to full validation
        return ReuseDecision(False, f"reuse evidence could not be established ({type(exc).__name__}: {exc})")
    if runs is None:
        return ReuseDecision(False, problem)
    decision = decide_from_runs(runs, evidence, now=now)
    if not decision.reusable:
        return decision
    run, problem = trusted_branch_preflight_run(runs, head_sha)
    if run is None or problem:
        return ReuseDecision(False, problem or "trusted proof disappeared")
    try:
        if trusted_definition_root is None:
            # Retain the established execution-consumer call contract.
            digest, mode, blocker = _canonical_job_proof_with_mode(repository, token, run, head_sha, fetch)
        else:
            proof_jobs, blocker = _proof_only_jobs(repository, head_sha, run, token, fetch)
            if proof_jobs is None:
                return ReuseDecision(False, blocker)
            # Strict pre-install proof mode uses exactly the authenticated snapshot.
            digest, mode, blocker = _canonical_job_proof_with_mode(
                repository, token, run, head_sha, fetch, jobs_payload=proof_jobs
            )
    except Exception as exc:  # noqa: BLE001 - missing hosted job evidence never authorizes reuse
        return ReuseDecision(False, f"trusted proof job evidence unavailable ({type(exc).__name__})")
    if digest is None:
        return ReuseDecision(False, blocker)
    if mode == PROOF_MODE_REUSE:
        # A verified-reuse push run is a current-HEAD-bound equivalence decision,
        # not a newly executed full suite. It can never authorize exact-head
        # reuse here; the cross-HEAD equivalence path must bind it to the
        # original immutable full proof instead.
        return ReuseDecision(
            False, "exact-head proof is verified reuse, not a fresh full run; use cross-HEAD equivalence"
        )
    return ReuseDecision(True, f"{decision.reason}; canonical proof outcome digest={digest}")


def _emit(decision: ReuseDecision) -> None:
    print(f"[Hunter Validation Reuse] {'REUSE' if decision.reusable else 'RUN-FULL'}: {decision.reason}")
    output = os.environ.get("GITHUB_OUTPUT")
    if not output:
        return
    with open(output, "a", encoding="utf-8") as handle:
        handle.write(f"reusable={'true' if decision.reusable else 'false'}\n")


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Decide whether pull-request CI may reuse the trusted hosted exact-head full "
            "repository proof instead of re-running the identical suite."
        )
    )
    parser.add_argument("--event-name", default=os.environ.get("GITHUB_EVENT_NAME", ""))
    parser.add_argument("--head-sha", default=os.environ.get("PR_HEAD_SHA", ""))
    parser.add_argument("--repository", default=os.environ.get("GH_REPO", ""))
    parser.add_argument(
        "--require-proof",
        action="store_true",
        help="Act as a proof-only consumer: return nonzero until exact-head proof exists; never run or wait for validation.",
    )
    args = parser.parse_args(argv)

    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or ""
    try:
        decision = resolve(
            ROOT,
            event_name=args.event_name,
            head_sha=args.head_sha,
            repository=args.repository,
            token=token,
        )
    except Exception as exc:  # noqa: BLE001 - reuse is optional; full validation is the fail-closed path
        decision = ReuseDecision(False, f"reuse resolution failed ({type(exc).__name__}: {exc})")
    _emit(decision)
    if args.require_proof and not decision.reusable:
        # Fail closed without duplicating the heavy lane. A push/synchronize event
        # re-evaluates this cheap consumer on the next immutable candidate; merge
        # authority remains blocked until canonical proof is observable.
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())


# --- Issue #606: cross-HEAD proof equivalence -------------------------------

#: All identities that must agree for cross-HEAD proof equivalence.
#: The old HEAD's success is never copied; a new decision is issued bound
#: to the current HEAD and referencing the original immutable proof.
EQUIVALENCE_IDENTITIES: tuple[str, ...] = (
    "repository",
    "pr",
    "current_head",
    "source_proof_head",
    "base_sha",
    "tested_tree_digest",
    "dependency_identity",
    "workflow_definition_identity",
    "toolchain_identity",
    "environment_identity",
    "trusted_workflow",
    "run_attempt",
    "job_identity",
    "proof_digest",
    "provenance",
)

#: Paths whose content is lifecycle metadata, not validated application code or
#: definitions. A metadata-only HEAD change alters these files but not the
#: tested inputs, so the tested subtree digest excludes them. Excluding them is
#: what lets a metadata-only candidate be proven equivalent to its source proof.
REVIEW_METADATA_PATHS: frozenset[str] = frozenset(
    {
        ".hunter/pre-ready-hostile-review.json",
    }
)


@dataclass(frozen=True)
class ShadowIdentity:
    """Identity for hypothetical incremental decisions, never merge authority."""

    repository: str
    pr_number: int
    base_sha: str
    head_sha: str
    definition_digest: str
    environment_digest: str


@dataclass(frozen=True)
class ShadowSource:
    """Observed prior full run. Unit telemetry is not a trusted gate receipt."""

    identity: ShadowIdentity
    run_id: int
    run_attempt: int
    job_id: int
    proof_digest: str
    producer: str
    units: Mapping[str, tuple[str, str]]


def _shadow_digest(value: str | None) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def incremental_shadow_decision(
    identity: ShadowIdentity,
    source: ShadowSource | None,
    current_inputs: Mapping[str, str | None],
    *,
    affected: Sequence[str],
    linear: bool,
    complete_closure: bool,
) -> dict[str, Any]:
    """Report a counterfactual only; the existing full execution stays governing.

    No result from this function is acceptable to ValidationReceipt.verify or
    an admission consumer. An input digest is None when complete deterministic
    dependency/environment coverage cannot independently be established.
    Caller-provided unit observations are not proof, even with a named run.
    The hosted observer must authenticate that run separately before comparing.
    """
    previous = source.identity if source is not None else None
    eligible = bool(
        source is not None
        and previous is not None
        and identity.pr_number > 0
        and previous.pr_number == identity.pr_number
        and previous.repository == identity.repository
        and previous.base_sha == identity.base_sha
        and previous.head_sha != identity.head_sha
        and all(receipts.is_object_sha(value) for value in (identity.base_sha, identity.head_sha, previous.head_sha))
        and _shadow_digest(identity.definition_digest)
        and previous.definition_digest == identity.definition_digest
        and _shadow_digest(identity.environment_digest)
        and previous.environment_digest == identity.environment_digest
        and source.producer == "trusted-full"
        and source.run_id > 0
        and source.run_attempt > 0
        and source.job_id > 0
        and _shadow_digest(source.proof_digest)
        and linear
        and complete_closure
    )
    affected_set = set(affected)
    preserve = []
    if eligible and source is not None:
        for unit, digest in sorted(current_inputs.items()):
            if unit not in affected_set and _shadow_digest(digest) and source.units.get(unit) == ("passed", digest):
                preserve.append(unit)
    return {
        "schema": receipts.INCREMENTAL_SHADOW_SCHEMA,
        "lane": "incremental",
        "mode": "shadow",
        "authoritative": False,
        "execution": "full",
        "repository": identity.repository,
        "pr": identity.pr_number,
        "base_sha": identity.base_sha,
        "head_sha": identity.head_sha,
        "source": (
            {
                "head_sha": source.identity.head_sha,
                "run_id": source.run_id,
                "run_attempt": source.run_attempt,
                "job_id": source.job_id,
                "proof_digest": source.proof_digest,
            }
            if eligible and source is not None
            else None
        ),
        "would_preserve": preserve,
        "would_rerun": sorted(set(current_inputs) - set(preserve)),
        "affected": sorted(affected_set),
        "complete_closure": complete_closure,
        "reason": (
            "counterfactual only" if eligible else "missing or changed source, lineage, closure or environment; full"
        ),
    }


def compare_shadow_observations(
    plan: Mapping[str, Any],
    current: Mapping[str, Any],
    previous: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Measure static-closure counterfactual against the same full execution.

    Per-unit observations are diagnostic data from an unprivileged job, not
    independently authenticated complete runtime inputs. In particular a
    plausible unaffected file is not proof of deterministic unit equivalence.
    Count potential savings and escapes separately from admissible reuse.
    """
    units = current.get("units") if current.get("authoritative") is False and current.get("execution") == "full" else {}
    if not isinstance(units, dict) or len(units) > 25000:
        units = {}
    units = {
        node: {
            "outcome": row.get("outcome") if row.get("outcome") in ("passed", "failed", "unknown") else "unknown",
            "seconds": (
                float(row["seconds"])
                if type(row.get("seconds")) in (int, float)
                and math.isfinite(row["seconds"])
                and 0 <= row["seconds"] <= 1800
                else 0.0
            ),
        }
        for node, row in units.items()
        if isinstance(node, str) and len(node) <= 2048 and isinstance(row, dict)
    }
    source = plan.get("expected_source") or {}
    impact = plan.get("impact") or {}
    previous_units = previous.get("units") if previous else None
    eligible = bool(
        previous
        and isinstance(previous_units, dict)
        and len(previous_units) <= 25000
        and previous.get("authoritative") is False
        and previous.get("execution") == "full"
        and previous.get("exitstatus") == 0
        and _shadow_digest(plan.get("definition_digest"))
        and _shadow_digest(plan.get("environment_digest"))
        and all(
            previous.get(key) == plan.get(key)
            for key in ("repository", "pr", "base_sha", "definition_digest", "environment_digest")
        )
        and all(previous.get(key) == source.get(key) for key in ("head_sha", "run_id", "run_attempt"))
        and source.get("run_id")
        and source.get("job_id")
        and impact.get("linear") is True
        and impact.get("full_required") is False
    )
    affected = set(impact.get("affected_paths", []))

    def inventory(document: Mapping[str, Any] | None, rows: Mapping[str, Any]) -> tuple[set[str], bool]:
        if document is None:
            return set(), False
        names = document.get("collection")
        if (
            not isinstance(names, list)
            or len(names) > 25000
            or not all(isinstance(node, str) and 0 < len(node) <= 2048 for node in names)
        ):
            return set(), False
        members = set(names)
        return members, bool(
            document.get("collection_complete") is True and len(members) == len(names) and members == set(rows)
        )

    current_inventory, current_complete = inventory(current, units)
    prior_rows = previous_units if isinstance(previous_units, dict) else {}
    prior_inventory, prior_complete = inventory(previous, prior_rows)
    # The denominator is the prior complete expected collection as well as
    # the current collection, never only test reports that happened to arrive.
    potential = sorted(
        node
        for node in prior_inventory
        if eligible
        and node.split("::", 1)[0] not in affected
        and isinstance(prior_rows.get(node), dict)
        and prior_rows[node].get("outcome") == "passed"
    )
    missing_prior = sorted(set(potential) - current_inventory)
    missing_current = sorted(current_inventory - set(units))
    extra_current = sorted(set(units) - current_inventory)
    new_collection = sorted(current_inventory - prior_inventory) if prior_complete else []
    removed_collection = sorted(prior_inventory - current_inventory) if prior_complete else []
    current_order = current.get("collection") if current_complete else []
    previous_order = previous.get("collection") if previous and prior_complete else []
    same_order = bool(current_complete and prior_complete and current_order == previous_order)
    current_order_digest = hashlib.sha256(json.dumps(current_order, separators=(",", ":")).encode()).hexdigest()
    prior_order_digest = hashlib.sha256(json.dumps(previous_order, separators=(",", ":")).encode()).hexdigest()
    sample_eligible = bool(
        eligible
        and current_complete
        and prior_complete
        and same_order
        and not missing_prior
        and not new_collection
        and not removed_collection
    )
    current_inputs_raw = plan.get("current_inputs") or {}
    old_inputs_raw = plan.get("previous_inputs") or {}
    prior_digests = previous.get("unit_input_digests", {}) if previous else {}

    def bind_order(value: str | None, order: str) -> str | None:
        return (
            hashlib.sha256(json.dumps([value, order], separators=(",", ":")).encode()).hexdigest()
            if _shadow_digest(value)
            else None
        )

    current_inputs: dict[str, str | None] = {
        node: bind_order(current_inputs_raw.get(node), current_order_digest) if current_complete else None
        for node in current_inventory | set(units)
    }
    identity = ShadowIdentity(
        str(plan.get("repository", "")),
        int(plan.get("pr", 0)),
        str(plan.get("base_sha", "")),
        str(plan.get("head_sha", "")),
        str(plan.get("definition_digest", "")),
        str(plan.get("environment_digest", "")),
    )
    source_receipt = None
    # Caller must supply the previous report from a digest-verified native
    # artifact via the immutable, pre-execution plan binding. Independently
    # compare each claimed prior digest with the Git-derived predecessor one.
    digest = str(source.get("artifact_digest", "")).removeprefix("sha256:")
    artifact_bound = (
        plan.get("source_bytes_verified") is True
        and _shadow_digest(digest)
        and type(source.get("artifact_id")) is int
        and source["artifact_id"] > 0
    )
    try:
        artifact_bound = bool(
            artifact_bound
            and previous is not None
            and previous.get("schema") == receipts.INCREMENTAL_SHADOW_SCHEMA
            and previous.get("receipt_digest") == receipts.incremental_shadow_receipt_digest(previous)
        )
    except (ValueError, TypeError):
        artifact_bound = False
    if sample_eligible and artifact_bound and isinstance(prior_digests, dict) and previous is not None:
        proven = {
            node: ("passed", prior_digests[node])
            for node in potential
            if node in previous.get("freshly_executed", ())
            and _shadow_digest(prior_digests.get(node))
            and prior_digests[node] == bind_order(old_inputs_raw.get(node), prior_order_digest)
            and isinstance(prior_rows.get(node), dict)
            and prior_rows[node].get("outcome") == "passed"
        }
        source_receipt = ShadowSource(
            ShadowIdentity(
                identity.repository,
                identity.pr_number,
                identity.base_sha,
                str(source["head_sha"]),
                identity.definition_digest,
                identity.environment_digest,
            ),
            int(source["run_id"]),
            int(source["run_attempt"]),
            int(source["job_id"]),
            digest,
            "trusted-full",
            proven,
        )
    affected_units = tuple(node for node in current_inputs if node.split("::", 1)[0] in affected)
    decision = incremental_shadow_decision(
        identity,
        source_receipt,
        current_inputs,
        affected=affected_units,
        linear=impact.get("linear") is True,
        complete_closure=sample_eligible and artifact_bound,
    )
    predicted = list(decision["would_preserve"])
    # Report both genuine incremental prediction escapes and advisory static
    # omissions; neither is allowed to be silently counted as zero.
    escapes = sorted(
        set(missing_prior) | {node for node in potential if node not in units or units[node].get("outcome") != "passed"}
    )
    digest_escapes = sorted(node for node in predicted if units.get(node, {}).get("outcome") != "passed")
    if digest_escapes or not sample_eligible:
        decision["would_preserve"] = []
        decision["would_rerun"] = sorted(set(current_inputs) | set(missing_prior))
    # Keep the byte-authenticated prior report outside the emitted report;
    # never recursively embed artifacts or represent diagnostics as proof.
    return {
        **dict(plan),
        **decision,
        "exitstatus": current.get("exitstatus"),
        "units": units,
        "collection": current_order,
        "collection_digest": current_order_digest,
        "collection_order_matches": same_order,
        "collection_complete": current_complete,
        "source_collection_complete": prior_complete,
        "sample_eligible": sample_eligible and artifact_bound and bool(predicted) and not digest_escapes,
        "missing_prior_units": missing_prior,
        "missing_current_reports": missing_current,
        "extra_current_reports": extra_current,
        "new_collection_units": new_collection,
        "removed_collection_units": removed_collection,
        "potential_preserve": potential,
        "potential_unit_seconds": sum(units[node]["seconds"] for node in potential if node in units),
        "observed_unit_seconds": sum(row["seconds"] for row in units.values()),
        "observed_escapes": escapes,
        "digest_escapes": digest_escapes,
        "predicted_preserve": predicted,
        "preserved_unit_receipts": {
            node: {
                "source_head": source.get("head_sha"),
                "source_run": source.get("run_id"),
                "source_attempt": source.get("run_attempt"),
                "source_job": source.get("job_id"),
                "artifact_id": source.get("artifact_id"),
                "artifact_digest": source.get("artifact_digest"),
                "input_digest": current_inputs[node],
                "authoritative": False,
            }
            for node in decision["would_preserve"]
        },
        "unit_input_digests": current_inputs,
        "freshly_executed": sorted(units),
        "input_identity_complete": bool(current_inputs)
        and all(_shadow_digest(value) for value in current_inputs.values()),
        "source_observation_eligible": eligible,
    }


def verified_shadow_archive(payload: bytes, digest: str) -> dict[str, Any] | None:
    """Authenticate the entire immutable archive, never extract untrusted paths."""
    if len(payload) > 4_000_000 or f"sha256:{hashlib.sha256(payload).hexdigest()}" != digest:
        return None
    try:
        with zipfile.ZipFile(io.BytesIO(payload)) as archive:
            entries = archive.infolist()
            if (
                len(entries) != 1
                or entries[0].filename != "shadow.json"
                or entries[0].file_size > 8_000_000
                or entries[0].is_dir()
            ):
                return None
            with archive.open(entries[0]) as member:
                value = json.loads(member.read(8_000_001))
            return value if isinstance(value, dict) else None
    except (OSError, ValueError, RuntimeError, zipfile.BadZipFile):
        return None


class _NoShadowRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> None:
        return None


def download_shadow_artifact(repository: str, token: str, source: Mapping[str, Any]) -> dict[str, Any] | None:
    """One exact artifact GET plus signed archive transfer. No token on redirect."""
    if (
        not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository)
        or type(source.get("artifact_id")) is not int
        or source["artifact_id"] <= 0
        or not token
    ):
        return None
    opener = urllib.request.build_opener(_NoShadowRedirect())
    url = f"https://api.github.com/repos/{repository}/actions/artifacts/{source['artifact_id']}/zip"
    try:
        request = urllib.request.Request(
            url, headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"}
        )
        try:
            with opener.open(request, timeout=15) as response:
                payload = response.read(4_000_001)
        except urllib.error.HTTPError as error:
            try:
                location = error.headers.get("Location", "")
                parsed = urlsplit(location)
                host = parsed.hostname or ""
                if (
                    error.code not in (301, 302, 303, 307, 308)
                    or parsed.scheme != "https"
                    or parsed.username
                    or parsed.password
                    or parsed.port not in (None, 443)
                    or not any(
                        host.endswith(suffix)
                        for suffix in (
                            ".blob.core.windows.net",
                            ".githubusercontent.com",
                            ".actions.githubusercontent.com",
                        )
                    )
                ):
                    return None
            finally:
                error.close()
            # Never forward the GitHub credential to artifact object storage.
            with opener.open(urllib.request.Request(location), timeout=20) as response:
                payload = response.read(4_000_001)
        if len(payload) != source.get("artifact_size"):
            return None
        return verified_shadow_archive(payload, str(source.get("artifact_digest", "")))
    except (OSError, ValueError, RuntimeError, urllib.error.URLError):
        return None


def find_shadow_source(repository: str, token: str, pr: int, base: str, previous: str) -> dict[str, Any] | None:
    """Bound the source lookup to the exact previous SHA of this PR, no polling."""
    if not token or pr <= 0 or not receipts.is_object_sha(base) or not receipts.is_object_sha(previous):
        return None
    try:
        path = ".github/workflows/hunter-trusted-preflight-upgrade.yml"
        payload = _fetch(
            repository,
            token,
            f"actions/workflows/hunter-trusted-preflight-upgrade.yml/runs?head_sha={previous}&event=pull_request_target&per_page=10",
        )
        runs = payload.get("workflow_runs")
        if (
            not isinstance(runs, list)
            or type(payload.get("total_count")) is not int
            or payload["total_count"] != len(runs)
        ):
            return None
        exact = [
            run
            for run in runs
            if isinstance(run, dict)
            and run.get("head_sha") == previous
            and run.get("path") == path
            and run.get("event") == "pull_request_target"
            and any(
                isinstance(pull, dict)
                and pull.get("number") == pr
                and pull.get("base", {}).get("sha") == base
                and pull.get("head", {}).get("sha") == previous
                for pull in run.get("pull_requests", [])
            )
        ]
        if not exact:
            return None
        run = max(exact, key=lambda row: int(row["id"]))
        if run.get("status") != "completed" or run.get("conclusion") != "success":
            return None
        run_id, attempt = int(run["id"]), int(run["run_attempt"])
        if run_id <= 0 or attempt != 1:
            return None
        jobs_payload = _fetch(repository, token, f"actions/runs/{run_id}/attempts/{attempt}/jobs?per_page=100")
        jobs = jobs_payload.get("jobs")
        if not isinstance(jobs, list) or jobs_payload.get("total_count") != len(jobs):
            return None
        matching = [
            job for job in jobs if isinstance(job, dict) and job.get("name") == "Trusted Candidate Preflight Validation"
        ]
        if len(matching) != 1:
            return None
        job = matching[0]
        if (
            job.get("run_id") != run_id
            or job.get("run_attempt") != attempt
            or job.get("conclusion") != "success"
            or job.get("status") != "completed"
            or not any(
                step.get("name") == "Execute immutable trusted gate chain against exact candidate"
                and step.get("conclusion") == "success"
                for step in job.get("steps", [])
            )
        ):
            return None
        if int(job["id"]) <= 0 or not any(
            step.get("name") == "Retain incremental shadow observation (not proof)"
            and step.get("conclusion") == "success"
            for step in job.get("steps", [])
        ):
            return None
        name = f"hunter-incremental-shadow-{run_id}-{attempt}"
        artifact_payload = _fetch(repository, token, f"actions/runs/{run_id}/artifacts?name={name}&per_page=2")
        artifacts = artifact_payload.get("artifacts")
        if not isinstance(artifacts, list) or artifact_payload.get("total_count") != 1 or len(artifacts) != 1:
            return None
        artifact = artifacts[0]
        if (
            artifact.get("name") != name
            or type(artifact.get("id")) is not int
            or artifact["id"] <= 0
            or artifact.get("expired") is not False
            or type(artifact.get("size_in_bytes")) is not int
            or not 0 < artifact["size_in_bytes"] <= 4_000_000
            or not re.fullmatch(r"sha256:[0-9a-f]{64}", str(artifact.get("digest", "")))
        ):
            return None
        return {
            "head_sha": previous,
            "run_id": run_id,
            "run_attempt": attempt,
            "job_id": int(job["id"]),
            "artifact": name,
            "artifact_id": artifact["id"],
            "artifact_digest": artifact["digest"],
            "artifact_size": artifact["size_in_bytes"],
        }
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError):
        return None


@dataclass(frozen=True)
class EquivalenceBinding:
    """All identities that must match for cross-HEAD proof equivalence."""

    repository: str
    pr_number: int
    current_head: str
    source_proof_head: str
    base_sha: str
    tested_tree_digest: str
    dependency_identity: str
    workflow_definition_identity: str
    toolchain_identity: str
    environment_identity: str
    trusted_workflow: str
    run_attempt: int
    job_identity: str
    proof_digest: str
    provenance: str


@dataclass(frozen=True)
class EquivalenceDecision:
    equivalent: bool
    reason: str
    binding: EquivalenceBinding | None = None


_HEX_SHA = re.compile(r"\A[0-9a-f]{40}\Z")


def compute_tested_tree_digest(root: Path, head_sha: str) -> tuple[str | None, str]:
    """Content-addressed digest of the *tested* subtree at ``head_sha``.

    Review-request lifecycle metadata is excluded: it is not an input to the
    heavy validation suite, so a metadata-only HEAD change leaves this digest
    unchanged. Every other path -- application code, tests, dependencies,
    workflows, trust roots, security definitions -- is included, so any change
    to a validated input changes the digest and equivalence fails closed.

    The digest is derived from Git's own blob object IDs (``git ls-tree``), so
    it is cryptographically bound to exact content rather than to a file name
    or a caller-supplied label. Any Git/parse failure fails closed.
    """
    try:
        completed = subprocess.run(
            ("git", "ls-tree", "-r", "-z", head_sha),
            cwd=root,
            check=False,
            capture_output=True,
            text=True,
        )
        if completed.returncode != 0:
            detail = completed.stderr.strip() or "git ls-tree failed"
            return None, f"tested tree digest unavailable ({detail})"
        entries: list[tuple[bytes, bytes]] = []
        for record in completed.stdout.split("\0"):
            if not record:
                continue
            if "\t" not in record:
                return None, "tested tree digest unavailable (malformed ls-tree record)"
            meta, path = record.split("\t", 1)
            if path in REVIEW_METADATA_PATHS:
                continue
            entries.append((path.encode("utf-8"), meta.encode("utf-8")))
        if not entries:
            return None, "tested tree digest unavailable (empty tested subtree)"
        entries.sort()
        hasher = hashlib.sha256()
        for path, meta in entries:
            hasher.update(path)
            hasher.update(b"\0")
            hasher.update(meta)
            hasher.update(b"\n")
        return f"sha256:{hasher.hexdigest()}", ""
    except (OSError, ValueError) as exc:
        return None, f"tested tree digest unavailable ({type(exc).__name__}: {exc})"


def compute_dependency_identity(root: Path) -> tuple[str | None, str]:
    """The dependency/lockfile identity: pinned CI constraints file."""
    try:
        constraints = root / "requirements" / "ci-constraints.txt"
        if not constraints.is_file():
            return None, "dependency lockfile unavailable"
        payload = constraints.read_bytes()
        return hashlib.sha256(payload).hexdigest(), ""
    except OSError as exc:
        return None, f"dependency identity unavailable ({exc})"


def compute_workflow_definition_identity(root: Path) -> tuple[str | None, str]:
    """The workflow and validation-definition identity."""
    try:
        import hunter_pr_preflight as preflight

        parts: list[str] = []
        for relative in (
            PRE_PR_WORKFLOW_PATH,
            ".github/workflows/hunter-trusted-preflight-upgrade.yml",
            ".github/workflows/ci.yml",
        ):
            path = root / relative
            payload = path.read_bytes()
            parts.append(f"file:{relative}:{hashlib.sha256(payload).hexdigest()}")
        parts.append(f"gate-chain:{hashlib.sha256(repr(preflight.NORMAL_QUALITY_GATES).encode()).hexdigest()}")
        return hashlib.sha256("|".join(parts).encode()).hexdigest(), ""
    except (OSError, ImportError) as exc:
        return None, f"workflow definition identity unavailable ({exc})"


def compute_environment_identity(root: Path) -> tuple[str | None, str]:
    """The relevant environment identity: Python version and workflow pins."""
    try:
        import sys

        parts: list[str] = [f"python:{'.'.join(str(p) for p in sys.version_info[:3])}"]
        for workflow in (".github/workflows/ci.yml", PRE_PR_WORKFLOW_PATH):
            path = root / workflow
            try:
                content = path.read_text(encoding="utf-8")
            except OSError:
                continue
            for line in content.splitlines():
                if "python-version" in line:
                    parts.append(f"workflow:{workflow}:{line.strip()}")
        return hashlib.sha256("|".join(parts).encode()).hexdigest(), ""
    except Exception as exc:  # noqa: BLE001 - environment identity is best-effort but must exist
        return None, f"environment identity unavailable ({exc})"


def compute_provenance(root: Path, head_sha: str) -> tuple[str | None, str]:
    """Provenance: the exact commit SHA and its tree object."""
    try:
        tree_sha = receipts.commit_tree_identity(root, head_sha)
        return f"commit:{head_sha}:tree:{tree_sha}", ""
    except receipts.ValidationEvidenceUnavailable as exc:
        return None, f"provenance unavailable ({exc})"


def _is_ancestor(root: Path, ancestor: str, descendant: str) -> bool:
    """Whether ``ancestor`` is an ancestor commit of ``descendant`` in Git."""
    completed = subprocess.run(
        ("git", "merge-base", "--is-ancestor", ancestor, descendant),
        cwd=root,
        check=False,
        capture_output=True,
        text=True,
    )
    return completed.returncode == 0


def find_previous_proven_head(
    repository: str, token: str, current_head: str, *, root: Path = ROOT
) -> tuple[str | None, str]:
    """Find an ancestral HEAD whose successful exact-head proof proves this tree.

    The Actions API is searched for *all* successful Hunter / Pre-PR Preflight
    push runs, not just the globally newest one. A candidate source proof is
    eligible only when it is an ancestor of the current HEAD, its tested subtree
    digest equals the current HEAD's, and its run/attempt/job and freshness are
    re-derived by the canonical proof authority. The globally newest successful
    run on an unrelated branch is never selected.

    The old HEAD's success is never copied as the new HEAD's proof; this only
    locates the immutable source proof to reference in a new decision.
    """
    try:
        payload = _fetch(repository, token, "actions/runs?event=push&per_page=100")
        if not isinstance(payload, dict):
            return None, "run evidence is malformed"
        runs = payload.get("workflow_runs")
        if not isinstance(runs, list):
            return None, "workflow_runs payload is malformed"
        if not _HEX_SHA.fullmatch(current_head):
            return None, "current head is not an exact 40-hex commit SHA"

        proven_heads: dict[str, int] = {}
        for run in runs:
            if not isinstance(run, dict):
                continue
            if str(run.get("name") or "") != "Hunter / Pre-PR Preflight":
                continue
            if str(run.get("path") or "") != PRE_PR_WORKFLOW_PATH:
                continue
            if str(run.get("event") or "") != "push":
                continue
            if str(run.get("status") or "") != "completed" or str(run.get("conclusion") or "") != "success":
                continue
            head_sha = str(run.get("head_sha") or "")
            if head_sha == current_head or not _HEX_SHA.fullmatch(head_sha):
                continue
            run_id = int(run.get("id", 0))
            if run_id <= 0:
                continue
            proven_heads[head_sha] = max(proven_heads.get(head_sha, 0), run_id)

        if not proven_heads:
            return None, "no previous successful exact-head proof found"

        current_tree, problem = compute_tested_tree_digest(root, current_head)
        if problem or current_tree is None:
            return None, f"current tested tree for source selection is unavailable ({problem})"

        for source_head, _run_id in sorted(proven_heads.items(), key=lambda item: item[1], reverse=True):
            if not _is_ancestor(root, source_head, current_head):
                continue
            source_tree, problem = compute_tested_tree_digest(root, source_head)
            if problem or source_tree != current_tree:
                continue
            attempt, job_id, digest, problem = _source_proof_bindings(repository, token, source_head)
            if problem or attempt <= 0 or job_id <= 0 or not digest:
                continue
            return source_head, ""
        return None, "no ancestral source proof with an identical tested tree and fresh canonical bindings"
    except Exception as exc:  # noqa: BLE001 - any failure fails closed
        return None, f"previous proof search failed ({type(exc).__name__}: {exc})"


def _commit_has_red_mode(root: Path, head_sha: str) -> tuple[bool, str]:
    """Check the committed RED marker, never just the checkout working tree.

    A successful tests-first-red run proves that tests FAILED, not that the
    full suite passed. Missing Git evidence must not authorize proof reuse.
    """
    result = subprocess.run(
        ("git", "ls-tree", "--name-only", head_sha, "--", MODE_MARKER),
        cwd=root,
        check=False,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        return False, "tests-first-red mode evidence unavailable"
    return MODE_MARKER in result.stdout.splitlines(), ""


def verify_equivalence(
    root: Path,
    *,
    repository: str,
    pr_number: int,
    current_head: str,
    source_proof_head: str,
    base_sha: str,
    token: str,
    run_attempt: int,
    job_id: int,
    proof_digest: str,
) -> EquivalenceDecision:
    """Verify all cross-HEAD equivalence bindings and issue a new decision.

    The old HEAD's success is never copied as the new HEAD's proof. A new
    current-HEAD-bound decision is issued that references the original
    immutable proof.
    """
    # Source proof must be normal full validation, not an expected-RED run.
    # Check BOTH committed HEADs: the metadata-only successor inherits the
    # same tested tree, but must never promote an expected failure to success.
    for proof_head in (source_proof_head, current_head):
        red_mode, mode_problem = _commit_has_red_mode(root, proof_head)
        if mode_problem:
            return EquivalenceDecision(False, mode_problem)
        if red_mode:
            return EquivalenceDecision(False, "tests-first-red head is never full repository proof")
    if (root / MODE_MARKER).exists():
        return EquivalenceDecision(False, "tests-first-red working tree is never full repository proof")

    bindings: dict[str, str] = {}

    # 1. Repository identity.
    bindings["repository"] = repository

    # 2. PR identity.
    bindings["pr"] = str(pr_number)

    # 3. Current exact HEAD.
    bindings["current_head"] = current_head

    # 4. Immutable source proof HEAD.
    bindings["source_proof_head"] = source_proof_head

    # 5. Base SHA.
    bindings["base_sha"] = base_sha

    # 6. Tested tree/subtree digest - must match between source and current.
    current_tree, problem = compute_tested_tree_digest(root, current_head)
    if problem:
        return EquivalenceDecision(False, f"current tested tree: {problem}")
    bindings["tested_tree_digest"] = current_tree

    source_tree, problem = compute_tested_tree_digest(root, source_proof_head)
    if problem:
        return EquivalenceDecision(False, f"source tested tree: {problem}")
    bindings["source_tested_tree_digest"] = source_tree

    if current_tree != source_tree:
        return EquivalenceDecision(
            False,
            f"tested tree differs between source proof head {source_proof_head[:10]} "
            f"and current head {current_head[:10]}",
        )

    # 7. Dependency/lockfile identity.
    dep_identity, problem = compute_dependency_identity(root)
    if problem:
        return EquivalenceDecision(False, f"dependency identity: {problem}")
    bindings["dependency_identity"] = dep_identity

    # 8. Workflow and validation-definition identity.
    wf_identity, problem = compute_workflow_definition_identity(root)
    if problem:
        return EquivalenceDecision(False, f"workflow definition: {problem}")
    bindings["workflow_definition_identity"] = wf_identity

    # 9. Toolchain identity - runner must match pinned toolchain.
    try:
        toolchain = receipts.toolchain_identity(receipts.measured_toolchain())
        pinned = receipts.toolchain_identity(receipts.pinned_toolchain(root))
        if toolchain != pinned:
            return EquivalenceDecision(False, "runner toolchain does not match pinned toolchain")
        bindings["toolchain_identity"] = toolchain
    except receipts.ValidationEvidenceUnavailable as exc:
        return EquivalenceDecision(False, f"toolchain identity: {exc}")

    # 10. Environment identity.
    env_identity, problem = compute_environment_identity(root)
    if problem:
        return EquivalenceDecision(False, f"environment identity: {problem}")
    bindings["environment_identity"] = env_identity

    # 11. Trusted workflow path.
    bindings["trusted_workflow"] = PRE_PR_WORKFLOW_PATH

    # 12. Run/attempt - must be positive.
    if run_attempt <= 0:
        return EquivalenceDecision(False, "run_attempt must be positive")
    bindings["run_attempt"] = str(run_attempt)

    # 13. Job identity - must be positive.
    if job_id <= 0:
        return EquivalenceDecision(False, "job_id must be positive")
    bindings["job_identity"] = f"job:{job_id}"

    # 14. Proof digest - references the original immutable proof.
    if not proof_digest:
        return EquivalenceDecision(False, "proof digest is required for equivalence")
    bindings["proof_digest"] = proof_digest

    # 15. Provenance - current head commit and tree.
    provenance, problem = compute_provenance(root, current_head)
    if problem:
        return EquivalenceDecision(False, f"provenance: {problem}")
    bindings["provenance"] = provenance

    # Issue a new current-HEAD-bound decision referencing the original proof.
    binding = EquivalenceBinding(
        repository=bindings["repository"],
        pr_number=pr_number,
        current_head=current_head,
        source_proof_head=source_proof_head,
        base_sha=base_sha,
        tested_tree_digest=bindings["tested_tree_digest"],
        dependency_identity=bindings["dependency_identity"],
        workflow_definition_identity=bindings["workflow_definition_identity"],
        toolchain_identity=bindings["toolchain_identity"],
        environment_identity=bindings["environment_identity"],
        trusted_workflow=bindings["trusted_workflow"],
        run_attempt=run_attempt,
        job_identity=bindings["job_identity"],
        proof_digest=bindings["proof_digest"],
        provenance=bindings["provenance"],
    )

    return EquivalenceDecision(
        True,
        f"cross-HEAD proof equivalence verified: current head {current_head[:10]} bound to "
        f"source proof head {source_proof_head[:10]}",
        binding=binding,
    )


def _source_proof_bindings(
    repository: str,
    token: str,
    source_head: str,
    *,
    now: datetime | None = None,
) -> tuple[int, int, str, str]:
    """Derive the authoritative run/attempt, job and proof digest for the source proof.

    The digest is produced by the existing Canonical Proof Outcome Authority
    (``hunter_validation_reuse._canonical_job_proof``); this module never mints
    its own proof. Any missing, ambiguous, stale or invalid hosted job evidence
    fails closed. Freshness is enforced by the canonical receipt verifier over
    the canonical completion time, never by a caller-supplied age estimate.
    """
    if not _HEX_SHA.fullmatch(source_head):
        return 0, 0, "", "source proof head is not an exact 40-hex commit SHA"
    try:
        payload = _fetch(
            repository, token, f"actions/runs?head_sha={quote(source_head, safe='')}&event=push&per_page=100"
        )
        if not isinstance(payload, dict) or not isinstance(payload.get("workflow_runs"), list):
            return 0, 0, "", "source proof run evidence is malformed"
        run, problem = trusted_branch_preflight_run(payload["workflow_runs"], source_head)
        if run is None or problem:
            return 0, 0, "", f"source proof run is not authoritative ({problem})"
        produced_at, problem = _run_produced_at(run)
        if produced_at is None:
            return 0, 0, "", f"source proof completion time is unavailable ({problem})"
        freshness_receipt = receipts.ValidationReceipt(
            lane=receipts.FULL_LANE,
            result=receipts.PASSED,
            head_sha=source_head,
            content_identity="",
            definition_identity="",
            toolchain_identity="",
            produced_at=produced_at,
            produced_by=PRODUCED_BY,
        )
        expected = receipts.ValidationIdentity(content="", definition="", toolchain="")
        blocker = receipts.verify(freshness_receipt, expected, head_sha=source_head, now=now)
        if blocker is not None:
            return 0, 0, "", f"source proof freshness refused: {blocker}"
        attempt = int(run.get("run_attempt", 1))
        run_id = int(run["id"])
        # A single jobs snapshot is fetched and reused for both the canonical
        # digest and the authoritative job identity. Contradictory successive
        # reads are therefore structurally impossible on this path.
        jobs_payload = _fetch(repository, token, f"actions/runs/{run_id}/attempts/{attempt}/jobs?per_page=100")
        if not isinstance(jobs_payload, dict) or not isinstance(jobs_payload.get("jobs"), list):
            return 0, 0, "", "source proof job evidence is malformed"
        digest, blocker = _canonical_job_proof(repository, token, run, source_head, None, jobs_payload=jobs_payload)
        if not digest:
            return 0, 0, "", f"canonical proof outcome digest unavailable ({blocker})"
        authoritative_jobs = [
            job
            for job in jobs_payload["jobs"]
            if isinstance(job, dict) and job.get("name") == "Hunter Pre-PR Preflight"
        ]
        if len(authoritative_jobs) != 1:
            return 0, 0, "", "source proof must have exactly one authoritative preflight job"
        job_id = int(authoritative_jobs[0]["id"])
        if job_id <= 0 or authoritative_jobs[0].get("run_id") != run_id:
            return 0, 0, "", "source proof job/run binding is invalid"
        mode, mode_problem = proof_execution_mode(authoritative_jobs[0])
        if mode_problem:
            return 0, 0, "", mode_problem
        if mode != PROOF_MODE_FULL:
            return 0, 0, "", f"source proof is {mode}, not a fresh full-suite proof"
        return attempt, job_id, digest, ""
    except Exception as exc:  # noqa: BLE001 - any failure fails closed
        return 0, 0, "", f"source proof bindings unavailable ({type(exc).__name__}: {exc})"


def verify_for_candidate(
    root: Path,
    *,
    repository: str,
    pr_number: int,
    current_head: str,
    base_sha: str,
    token: str,
    source_proof_head: str | None = None,
) -> EquivalenceDecision:
    """Verify cross-HEAD equivalence for a metadata-only candidate HEAD.

    This is the enforcement entry point used by the trusted reuse decision. It
    locates (or is given) the immutable source proof HEAD, derives that proof's
    authoritative run/attempt/job/digest from the *existing* canonical proof
    authority, and verifies every equivalence identity against the current
    HEAD. A successful result is a NEW current-HEAD-bound decision referencing
    the original proof -- never a copied old-HEAD success.
    """
    if not _HEX_SHA.fullmatch(current_head):
        return EquivalenceDecision(False, "current head is not an exact 40-hex commit SHA")
    if not _HEX_SHA.fullmatch(base_sha):
        return EquivalenceDecision(False, "base SHA is not an exact 40-hex commit SHA")
    if pr_number <= 0:
        return EquivalenceDecision(False, "PR number must be positive")
    if source_proof_head is not None and not _HEX_SHA.fullmatch(source_proof_head):
        return EquivalenceDecision(False, "source proof head is not an exact 40-hex commit SHA")

    if source_proof_head is None:
        source_proof_head, problem = find_previous_proven_head(repository, token, current_head, root=root)
        if problem:
            return EquivalenceDecision(False, f"no source proof: {problem}")

    # Caller-supplied labels are never trusted as proof: the canonical authority
    # derives the source run/attempt/job/digest from immutable hosted evidence.
    attempt, job_id, digest, problem = _source_proof_bindings(repository, token, source_proof_head)
    if problem:
        return EquivalenceDecision(False, problem)

    return verify_equivalence(
        root,
        repository=repository,
        pr_number=pr_number,
        current_head=current_head,
        source_proof_head=source_proof_head,
        base_sha=base_sha,
        token=token,
        run_attempt=attempt,
        job_id=job_id,
        proof_digest=digest,
    )


def reusable_preventive_unit(
    manifest: Mapping[str, Any],
    prior: Mapping[str, Any] | None,
    *,
    base: str,
    source_verified: bool,
    now: datetime | None = None,
) -> dict[str, Any] | None:
    """Resolve one authenticated local unit; never satisfy a Hosted proof consumer.

    The caller must authenticate the signed checkpoint and independently rederive
    source commit/tree/ancestry. Matching the new manifest is not proof by itself.
    """
    if not source_verified or prior is None or manifest.get("qualified") is not True:
        return None
    try:
        stamp = datetime.fromisoformat(prior["source_created_at"])
        moment = now or datetime.now(UTC)
        age = (moment - stamp).total_seconds()
        if (
            prior.get("result") != "passed"
            or prior.get("base") != base
            or not receipts.is_object_sha(prior.get("source_head", ""))
            or prior.get("manifest") != manifest
            or prior.get("unit_digest") != receipts.preventive_unit_digest(manifest)
            or not 0 <= age <= receipts.DEFAULT_MAX_AGE_SECONDS
            or not isinstance(prior.get("cases"), list)
            or not prior["cases"]
            or not all(
                isinstance(row, list) and len(row) == 2 and all(isinstance(v, str) and v for v in row)
                for row in prior["cases"]
            )
        ):
            return None
        return dict(prior)
    except (KeyError, ValueError, TypeError, OverflowError):
        return None


class LocalPreventiveRun:
    """Existing local pre-push boundary's partial execution checkpoint.

    The same signed bundle survives process/agent restart. Source HEAD/tree,
    ancestry, base, freshness and unit manifest are checked independently.
    No result from this class is full or Hosted proof.
    """

    def __init__(
        self, root: Path, base: str, head: str, signer: receipts.PreventiveSigner, definition: str, environment: str
    ):
        self.root, self.base, self.head, self.signer = root, base, head, signer
        self.definition, self.environment = definition, environment
        self.content = receipts.preventive_content_identity(root)
        self.workspace = hashlib.sha256(
            (str(root.resolve()) + "\0" + receipts._run_preventive_git(root, "rev-parse", "--git-common-dir")).encode()
        ).hexdigest()
        prior, self.checkpoint_writer = receipts.open_preventive_checkpoint(root, signer)
        if prior is None and (
            receipts.preventive_checkpoint_path(root).exists() or receipts.preventive_checkpoint_path(root).is_symlink()
        ):
            raise receipts.ValidationEvidenceUnavailable("existing signed checkpoint failed authentication")
        prior_valid = False
        if prior is not None and prior.get("workspace") == self.workspace:
            prior_base = prior.get("base")
            # An independently authenticated previous checkpoint may span a
            # canonical Base advance. Preserve original per-unit Base and
            # plan identities; only an exact ancestor relation admits it.
            try:
                prior_valid = (
                    isinstance(prior_base, str)
                    and receipts.is_object_sha(prior_base)
                    and receipts.is_object_sha(base)
                    and (
                        prior_base == base
                        or receipts._run_preventive_git(root, "merge-base", prior_base, base) == prior_base
                    )
                )
            except (OSError, ValueError, receipts.ValidationEvidenceUnavailable, subprocess.SubprocessError):
                prior_valid = False
        self.units: dict[str, Any] = dict(prior["units"]) if prior_valid and prior is not None else {}
        if not prior_valid:
            self.checkpoint_writer.reset_inputs()
        self._dirty_units: set[str] = set()
        self._dirty_current: set[str] = set()
        self._plan_ref_counts: dict[str, int] = {}
        for row in self.units.values():
            self._adjust_plan_reference(row, 1)
        plans = prior.get("plans", {}) if prior_valid and prior is not None else {}
        self.source_plans: dict[str, Any] = (
            {
                digest: plan
                for digest, plan in plans.items()
                if isinstance(digest, str)
                and isinstance(plan, dict)
                and receipts.preventive_unit_digest(plan) == digest
            }
            if isinstance(plans, dict)
            else {}
        )
        # Current plan is already in the signed document. Index it once in
        # memory instead of serializing an identical second full inventory.
        current = prior.get("current", {}) if prior_valid and prior is not None else {}
        if isinstance(current, dict):
            current_plan = current.get("plan")
            current_digest = current.get("plan_sha256")
            if (
                isinstance(current_plan, dict)
                and isinstance(current_digest, str)
                and receipts.preventive_unit_digest(current_plan) == current_digest
            ):
                self.source_plans[current_digest] = current_plan
        self.checkpoint_writer.retain_plans(set(self.source_plans))
        self.independent_observations: dict[str, Any] = (
            dict(prior["independent_observations"])
            if prior_valid and prior is not None and isinstance(prior.get("independent_observations"), dict)
            else {}
        )
        self.verified_independent_observations = {
            digest: row
            for digest, envelope in self.independent_observations.items()
            if isinstance(digest, str)
            and (row := receipts.authenticated_preventive_observation(root, signer, digest, envelope)) is not None
        }
        self.environment_state: dict[str, str] = (
            dict(prior["environment_state"])
            if prior_valid and prior is not None and isinstance(prior.get("environment_state"), dict)
            else {}
        )
        self.effective_env: dict[str, str] | None = None
        self.environment_issue = ""
        self.sources: dict[str, str | None] = {}
        self.delta_resolver: Callable[[str], tuple[frozenset[str], bool]] | None = None
        self.package_delta_resolver: Callable[[str, Mapping[str, Any]], bool] | None = None
        self.delta_cache: dict[str, tuple[frozenset[str], bool]] = {}
        self.current: dict[str, dict[str, Any]] = {}
        self.package_sha256 = ""
        self.checkpoint_seconds = 0.0
        self.checkpoint_writes = 0
        self.checkpoint_failures = 0
        self.authentication_seconds = 0.0
        self.reused_units = 0
        self.reused_cases = 0

    @classmethod
    def open(cls, root: Path, base: str, head: str, env: Mapping[str, str]) -> LocalPreventiveRun | None:
        began = time.monotonic()
        try:
            signer = receipts.preventive_signer(root, head)
            if signer is None or receipts._run_preventive_git(root, "rev-parse", "HEAD") != head:
                return None
            run = cls(root, base, head, signer, receipts.definition_identity(root), "")
            run.effective_env = dict(env)
            try:
                run.environment_state = receipts.preventive_environment_snapshot(env, root, run.environment_state)
                run.environment = run.environment_state["identity"]
            except (OSError, ValueError, receipts.ValidationEvidenceUnavailable) as exc:
                run.environment_state = {}
                run.environment_issue = (
                    str(exc) if isinstance(exc, receipts.ValidationEvidenceUnavailable) else type(exc).__name__
                )
            run.authentication_seconds = time.monotonic() - began
            return run
        except (OSError, ValueError, receipts.ValidationEvidenceUnavailable, subprocess.SubprocessError):
            return None

    def _source_valid(self, row: Mapping[str, Any]) -> bool:
        source = row.get("source_head")
        source_base = row.get("base")
        if (
            not isinstance(source, str)
            or not receipts.is_object_sha(source)
            or not isinstance(source_base, str)
            or not receipts.is_object_sha(source_base)
        ):
            return False
        # The signed unit's original Base is never relabelled. Admit only
        # independently verified ancestry of both source and current Base.
        # Cache each exact pair, separately from the verified source tree.
        bases = self.__dict__.setdefault("_verified_source_bases", {})
        pair = (source_base, source)
        if pair not in bases:
            try:
                if source_base != self.base and "_current_base_verified" not in self.__dict__:
                    self._current_base_verified = (
                        receipts._run_preventive_git(self.root, "merge-base", self.base, self.head) == self.base
                    )
                bases[pair] = (
                    source_base == self.base
                    or (
                        self._current_base_verified
                        and receipts._run_preventive_git(self.root, "merge-base", source_base, self.base) == source_base
                    )
                ) and receipts._run_preventive_git(self.root, "merge-base", source_base, source) == source_base
            except (OSError, ValueError, receipts.ValidationEvidenceUnavailable, subprocess.SubprocessError):
                bases[pair] = False
        if not bases[pair]:
            return False
        if source not in self.sources:
            try:
                # The record signer is not an admission authority. Reverify the
                # actual signed source Git object under the local signers policy.
                receipts._run_preventive_git(
                    self.root,
                    "-c",
                    "gpg.format=ssh",
                    "-c",
                    "gpg.ssh.program=/usr/bin/ssh-keygen",
                    "-c",
                    f"gpg.ssh.allowedSignersFile={self.signer.signers}",
                    "verify-commit",
                    source,
                )
                self.sources[source] = (
                    receipts.tree_identity(receipts._run_preventive_git(self.root, "rev-parse", f"{source}^{{tree}}"))
                    if receipts._run_preventive_git(self.root, "merge-base", source, self.head) == source
                    else None
                )
            except (OSError, ValueError, receipts.ValidationEvidenceUnavailable, subprocess.SubprocessError):
                self.sources[source] = None
        try:
            return self.sources[source] is not None and row.get("source_tree") == self.sources[source]
        except (OSError, ValueError, receipts.ValidationEvidenceUnavailable, subprocess.SubprocessError):
            return False

    def freeze_plan(
        self,
        manifests: Mapping[str, Mapping[str, Any]],
        inputs: Mapping[str, Sequence[tuple[str, str]]],
        contracts: Mapping[str, Sequence[Mapping[str, Any]]],
    ) -> bool:
        """Freeze DPM's complete pre-body functional contract inventory, in the same receipt."""
        if self.current or getattr(self, "package_plan", None) is not None:
            return False
        self.plan_refused = True
        if not manifests or set(manifests) != set(inputs) or set(manifests) != set(contracts):
            return False
        table = sorted({entry for members in inputs.values() for entry in members})
        raw_inputs = [(path, value) for path, value in table if not value.startswith("functional-python ")]
        if len({path for path, _ in raw_inputs}) != len(raw_inputs):
            return False
        for key, members in inputs.items():
            projected = [(path, value) for path, value in members if value.startswith("functional-python ")]
            manifest = manifests[key]
            projections = manifest.get("source_projections")
            if projections is not None:
                if (
                    not isinstance(projections, dict)
                    or any(
                        not isinstance(name, str)
                        or not isinstance(descriptor, dict)
                        or not isinstance(descriptor.get("sha256"), str)
                        or len(descriptor["sha256"]) != 64
                        or any(ch not in "0123456789abcdef" for ch in descriptor["sha256"])
                        or (
                            descriptor.get("kind") == "selected-test"
                            and (set(descriptor) != {"kind", "sha256"} or name != manifest.get("test_file", key))
                        )
                        or (
                            descriptor.get("kind") in {"module-surface", "facade-surface"}
                            and (
                                set(descriptor) - {"kind", "sha256", "symbols", "literal_commands"}
                                or not {"kind", "sha256", "symbols"} <= set(descriptor)
                                or (
                                    "literal_commands" in descriptor
                                    and (
                                        descriptor["kind"] != "module-surface"
                                        or not isinstance(descriptor["literal_commands"], dict)
                                        or len(descriptor["literal_commands"]) != 1
                                        or not set(descriptor["literal_commands"]) <= set(descriptor.get("symbols", ()))
                                        or any(
                                            not isinstance(commands, (list, tuple))
                                            or not commands
                                            or not all(
                                                isinstance(command, str)
                                                and re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_-]*", command)
                                                for command in commands
                                            )
                                            or list(commands) != sorted(set(commands))
                                            for commands in descriptor["literal_commands"].values()
                                        )
                                    )
                                )
                                or not isinstance(descriptor.get("symbols"), list)
                                or not all(isinstance(s, str) and s for s in descriptor["symbols"])
                                or descriptor["symbols"] != sorted(set(descriptor["symbols"]))
                            )
                        )
                        or descriptor.get("kind") not in {"selected-test", "module-surface", "facade-surface"}
                        for name, descriptor in projections.items()
                    )
                    or sorted(projected)
                    != sorted(
                        (name, f"functional-python {descriptor['sha256']}") for name, descriptor in projections.items()
                    )
                ):
                    return False
            elif projected and (
                len(projected) != 1
                or projected[0] != (manifest.get("test_file"), f"functional-python {manifest.get('source_projection')}")
            ):
                return False
            if len({name for name, _ in members}) != len(members):
                return False
        table_index = {entry: i for i, entry in enumerate(table)}
        packages = {}
        for path, manifest in sorted(manifests.items()):
            known = list(inputs[path])
            obligations = list(contracts[path])
            if (
                len(set(known)) != len(known)
                or manifest.get("dependency_manifest")
                != {"count": len(known), "sha256": receipts.preventive_unit_digest({"inputs": known})}
                or manifest.get("contracts") != receipts.preventive_unit_digest({"applicable": obligations})
                or not isinstance(manifest.get("argv"), list)
                or not isinstance(manifest.get("collection"), list)
                or not manifest["collection"]
            ):
                return False
            # Preserve the signed full provenance digest above. The only
            # fields outside the local operational responsibility below are
            # the validated registry selection paths and finding references.
            # An unknown field must never silently become metadata.
            if any(
                set(item) - {"id", "families", "selectors", "consumer_selectors", "changed_paths", "finding_ids"}
                for item in obligations
            ):
                return False
            responsibility = [
                {
                    "id": item["id"],
                    "families": list(item.get("families", ())),
                    "selectors": list(item.get("selectors", ())),
                    "consumer_selectors": list(item.get("consumer_selectors", ())),
                }
                for item in obligations
            ]
            identity = {
                "test_file": manifest.get("test_file", path),
                "functional_contracts": responsibility,
                "argv": manifest["argv"],
                "tests": manifest["collection"],
            }
            packages[path] = {
                **identity,
                "package_id": receipts.preventive_unit_digest(identity),
                "manifest_sha256": receipts.preventive_unit_digest(manifest),
                "input_indices": [table_index[entry] for entry in known],
                "qualified_for_reuse": manifest.get("qualified") is True,
            }
        # Known failing package first, then the native inventory size proxy.
        order: list[str] = sorted(
            packages,
            key=lambda path: (
                self.units.get(path, {}).get("result") != "failed",
                len(packages[path]["tests"]),
                path,
            ),
        )
        self.package_plan = {
            "schema": "hunter.preventive-package-plan.v1",
            "base": self.base,
            "head": self.head,
            "tree": self.content,
            "definition": self.definition,
            "environment": self.environment,
            "input_table": table,
            "acceptance": {
                "pytest_returncode": 0,
                "exact_native_collection": True,
                "complete_selected_contract_evidence": True,
                "all_cases_passed_without_skip": True,
            },
            "packages": packages,
            "order": order,
        }
        self.package_plan_sha256 = receipts.preventive_unit_digest(self.package_plan)
        self.plan_refused = False
        if not self.seal("planned"):
            self.plan_refused = True
            return False
        return True

    def _planned_manifest(self, path: str, manifest: Mapping[str, Any]) -> bool:
        if getattr(self, "plan_refused", False):
            return False
        plan = getattr(self, "package_plan", None)
        if plan is None:
            # Legacy evidence readers and lower-level tests may inspect prior
            # units, but native signed DPM requires freeze_plan before bodies.
            return True
        package = plan["packages"].get(path)
        return bool(package and package["manifest_sha256"] == receipts.preventive_unit_digest(manifest))

    def _source_plan_valid(self, path: str, row: Mapping[str, Any]) -> bool:
        digest = row.get("source_plan_sha256")
        if digest is None:
            # Authentic historical units predate the aggregate pre-plan.
            # They remain eligible only through ordinary source/manifest and
            # strict execution-definition migration verification.
            return row.get("base") == self.base and "source_package_id" not in row
        if not isinstance(digest, str):
            return False
        plan = self.source_plans.get(digest)
        if not isinstance(plan, dict) or not isinstance(plan.get("packages"), dict):
            return False
        package = plan["packages"].get(path)
        return bool(
            isinstance(package, dict)
            and plan.get("head") == row.get("source_head")
            and plan.get("tree") == row.get("source_tree")
            and plan.get("base") == row.get("base")
            and package.get("manifest_sha256") == row.get("unit_digest")
            and package.get("package_id") == row.get("source_package_id")
        )

    def definition_compatible_source(self, source: str) -> bool:
        # Source is already independently verified by reuse() before this
        # capability is used. Cache one exact-source adjudication per run.
        cache: dict[str, bool] = getattr(self, "_definition_compatibility", {})
        self._definition_compatibility = cache
        if source not in cache:
            definitions = {
                row["manifest"].get("definition")
                for row in self.units.values()
                if isinstance(row, dict)
                and row.get("source_head") == source
                and isinstance(row.get("manifest"), dict)
                and isinstance(row["manifest"].get("definition"), str)
            }
            cache[source] = len(definitions) == 1 and receipts.local_preventive_definition_compatible(
                self.root, source, self.head, next(iter(definitions))
            )
        return cache[source]

    def _plan_inputs(self, plan: Mapping[str, Any], path: str, manifest: Mapping[str, Any]) -> dict[str, str] | None:
        """Recover exact dependency inputs from the authenticated frozen plan."""
        try:
            package = plan["packages"][path]
            table = plan["input_table"]
            entries = []
            for index in package["input_indices"]:
                if type(index) is not int or not 0 <= index < len(table):
                    return None
                name, value = table[index]
                if not isinstance(name, str) or not isinstance(value, str):
                    return None
                entries.append((name, value))
            if len(dict(entries)) != len(entries) or manifest.get("dependency_manifest") != {
                "count": len(entries),
                "sha256": receipts.preventive_unit_digest({"inputs": entries}),
            }:
                return None
            return dict(entries)
        except (KeyError, ValueError, TypeError, IndexError):
            return None

    def reuse(self, path: str, manifest: Mapping[str, Any]) -> dict[str, Any] | None:
        row = self.units.get(path)
        if not self._planned_manifest(path, manifest) or not isinstance(row, dict):
            return None
        began = time.monotonic()
        try:
            source_verified = self._source_valid(row) and self._source_plan_valid(path, row)
            old_manifest = row.get("manifest")
            admitted_manifest = manifest
            if (
                source_verified
                and isinstance(old_manifest, dict)
                and isinstance(old_manifest.get("definition"), str)
                and manifest.get("definition") == self.definition
                and old_manifest["definition"] != self.definition
                and self.definition_compatible_source(row["source_head"])
            ):
                # Keep the original signed definition and unit digest intact.
                # All other current manifest fields must still match exactly.
                admitted_manifest = {**manifest, "definition": old_manifest["definition"]}
            source_base = row.get("base")
            if not isinstance(source_base, str):
                return None
            prior = reusable_preventive_unit(admitted_manifest, row, base=source_base, source_verified=source_verified)
            source = row.get("source_head")
            if not isinstance(source, str):
                return None
            # A newly proved effective surface may differ from the old full
            # inventory. Never rewrite its original receipt/digest. For exact
            # native invocation and contract equality, independently compare
            # both authenticated pre-body input tables and source bytes.
            proof_manifest: Mapping[str, Any] = manifest
            migrated = False
            source_plan_digest = row.get("source_plan_sha256")
            old_plan = self.source_plans.get(source_plan_digest) if isinstance(source_plan_digest, str) else None
            current_plan = getattr(self, "package_plan", None)
            if (
                source_verified
                and isinstance(old_manifest, dict)
                and isinstance(old_plan, dict)
                and isinstance(current_plan, dict)
                and source != self.head
            ):
                excluded = {"dependency_manifest", "source_projection", "source_projections", "test_file"}
                if admitted_manifest.get("contracts") != old_manifest.get("contracts"):
                    # Full selection/provenance remains signed in both
                    # manifests. Reconstruct it from their exact Git registry
                    # generations, then compare the independently signed
                    # package responsibility rather than global trigger paths
                    # or finding references. No input or execution proof is
                    # waived by this narrower contract comparison.
                    from hunter_workflow_state import _registry_obligations_with_derived

                    registry_cache: dict[str, dict[str, Any]] = self.__dict__.setdefault(
                        "_package_contract_registry_cache", {}
                    )

                    def registry_at(commit: str) -> dict[str, Any]:
                        if not receipts.is_object_sha(commit):
                            raise ValueError("unverified registry revision")
                        if commit not in registry_cache:
                            document = json.loads(
                                receipts._run_preventive_git(self.root, "show", f"{commit}:docs/DEFECT_REGISTRY.json")
                            )
                            entries, error = _registry_obligations_with_derived(document)
                            if error:
                                raise ValueError(error)
                            registry_cache[commit] = {item["id"]: item for item in entries}
                        return registry_cache[commit]

                    def authenticated_responsibility(
                        plan: Mapping[str, Any], package_manifest: Mapping[str, Any]
                    ) -> dict[str, Any] | None:
                        try:
                            package = plan["packages"][path]
                            identity = {
                                name: package[name] for name in ("test_file", "functional_contracts", "argv", "tests")
                            }
                            if (
                                receipts.preventive_unit_digest(identity) != package["package_id"]
                                or package["manifest_sha256"] != receipts.preventive_unit_digest(package_manifest)
                                or identity["test_file"] != package_manifest.get("test_file", path)
                                or identity["argv"] != package_manifest["argv"]
                                or identity["tests"] != package_manifest["collection"]
                                or not isinstance(identity["functional_contracts"], list)
                            ):
                                return None
                            at_head, at_base = registry_at(plan["head"]), registry_at(plan["base"])
                            reconstructed = []
                            for responsibility in identity["functional_contracts"]:
                                if not isinstance(responsibility, dict) or set(responsibility) != {
                                    "id",
                                    "families",
                                    "selectors",
                                    "consumer_selectors",
                                }:
                                    return None
                                entry = at_head.get(responsibility["id"]) or at_base.get(responsibility["id"])
                                if (
                                    not isinstance(entry, dict)
                                    or set(entry)
                                    != {
                                        "id",
                                        "families",
                                        "selectors",
                                        "consumer_selectors",
                                        "changed_paths",
                                        "finding_ids",
                                    }
                                    or list(entry["families"]) != responsibility["families"]
                                ):
                                    return None
                                reconstructed.append({**entry, **responsibility})
                            if receipts.preventive_unit_digest({"applicable": reconstructed}) != package_manifest.get(
                                "contracts"
                            ):
                                return None
                            return identity
                        except (
                            KeyError,
                            TypeError,
                            ValueError,
                            OSError,
                            UnicodeError,
                            subprocess.SubprocessError,
                            receipts.ValidationEvidenceUnavailable,
                        ):
                            return None

                    old_responsibility = authenticated_responsibility(old_plan, old_manifest)
                    new_responsibility = authenticated_responsibility(current_plan, manifest)
                    if old_responsibility is not None and old_responsibility == new_responsibility:
                        excluded.add("contracts")
                same_contract = {k: v for k, v in admitted_manifest.items() if k not in excluded} == {
                    k: v for k, v in old_manifest.items() if k not in excluded
                }
                same_file = manifest.get("test_file", path) == old_manifest.get("test_file", path)
                if same_contract and same_file:
                    old_inputs = self._plan_inputs(old_plan, path, old_manifest)
                    new_inputs = self._plan_inputs(current_plan, path, manifest)
                    if old_inputs is not None and new_inputs is not None:
                        proof_manifest = {
                            **manifest,
                            "_prior_inputs": old_inputs,
                            "_current_inputs": new_inputs,
                            "_prior_manifest": old_manifest,
                            "_projection_cache": self.__dict__.setdefault("_package_projection_cache", {}),
                        }
                        if prior is None:
                            prior = reusable_preventive_unit(
                                old_manifest, row, base=source_base, source_verified=source_verified
                            )
                            migrated = prior is not None
            if prior is None:
                return None
            if source != self.head:
                if self.delta_resolver is None:
                    return None
                if source not in self.delta_cache:
                    self.delta_cache[source] = self.delta_resolver(source)
                affected, unknown = self.delta_cache[source]
                if unknown:
                    return None
                if migrated or path in affected or manifest.get("test_file", path) in affected:
                    if self.package_delta_resolver is None or not self.package_delta_resolver(source, proof_manifest):
                        return None
            return prior
        finally:
            self.authentication_seconds += time.monotonic() - began

    def _adjust_plan_reference(self, row: Any, delta: int) -> None:
        if isinstance(row, dict) and isinstance(digest := row.get("source_plan_sha256"), str):
            count = self._plan_ref_counts.get(digest, 0) + delta
            if count > 0:
                self._plan_ref_counts[digest] = count
            else:
                self._plan_ref_counts.pop(digest, None)

    def remember(
        self,
        path: str,
        manifest: dict[str, Any],
        cases: list[list[str]],
        *,
        passed: bool,
    ) -> bool:
        # Capture even successful but non-qualified units for history; they are
        # never eligible for reuse. Every completed batch is atomically durable.
        if not self._planned_manifest(path, manifest):
            return False
        previous = self.units.get(path)
        previous_current = self.current.get(path)
        adjusted = False
        try:
            previous = self.units.get(path, {})
            self.units[path] = {
                "source_head": self.head,
                "source_tree": self.content,
                "base": self.base,
                "source_created_at": datetime.now(UTC).isoformat(),
                "manifest": manifest,
                "unit_digest": receipts.preventive_unit_digest(manifest),
                "cases": cases,
                "result": "passed" if passed else "failed",
            }
            plan = getattr(self, "package_plan", None)
            if plan is not None:
                self.units[path]["source_plan_sha256"] = self.package_plan_sha256
                self.units[path]["source_package_id"] = plan["packages"][path]["package_id"]
            self.current[path] = {
                "outcome": "executed" if passed else "failed",
                "source_head": self.head,
                "unit_digest": self.units[path]["unit_digest"],
            }
            self._adjust_plan_reference(previous, -1)
            self._adjust_plan_reference(self.units[path], 1)
            adjusted = True
            self._dirty_units.add(path)
            self._dirty_current.add(path)
            if self.seal("partial"):
                return True
        except (OSError, ValueError, receipts.ValidationEvidenceUnavailable, subprocess.SubprocessError):
            self.checkpoint_failures += 1
        # A refused write cannot later turn into a newly signed successful
        # unit merely because a different checkpoint write succeeds.
        if adjusted:
            self._adjust_plan_reference(self.units.get(path), -1)
            self._adjust_plan_reference(previous, 1)
        if previous:
            self.units[path] = previous
        else:
            self.units.pop(path, None)
        if previous_current:
            self.current[path] = previous_current
        else:
            self.current.pop(path, None)
        return False

    def remember_reuse(self, path: str, prior: Mapping[str, Any]) -> None:
        self.current[path] = {
            "outcome": "reused",
            "source_head": prior["source_head"],
            "unit_digest": prior["unit_digest"],
        }
        self._dirty_current.add(path)

    def seal(self, state: str) -> bool:
        began = time.monotonic()
        try:
            plan = getattr(self, "package_plan", None)
            if getattr(self, "plan_refused", False) or (
                plan is not None
                and state == "passed"
                and (
                    set(self.current) != set(plan["packages"])
                    or any(row["outcome"] not in {"executed", "reused"} for row in self.current.values())
                )
            ):
                self.checkpoint_failures += 1
                return False
            if (
                receipts._run_preventive_git(self.root, "rev-parse", "HEAD") != self.head
                or receipts.preventive_content_identity(self.root) != self.content
            ):
                self.checkpoint_failures += 1
                return False
            if state in {"passed", "blocked"} and self.effective_env is not None and self.environment_state:
                # The same final seal checks even a wholly fresh native run.
                # Only this positive terminal witness permits a later metadata
                # change to reuse an independently rehashed semantic context.
                stamp, _, _, semantic = receipts._preventive_environment_inventory(self.effective_env, self.root)
                if stamp != self.environment_state.get("stat") or semantic != self.environment_state.get("semantic"):
                    self.checkpoint_failures += 1
                    return False
                # The signed writer interns immutable snapshot objects.
                self.environment_state = {**self.environment_state, "terminal_stable": "yes"}
            document: dict[str, Any] = {
                "schema": receipts.PREVENTIVE_CHECKPOINT_SCHEMA,
                "trusted_proof": False,
                "base": self.base,
                "workspace": self.workspace,
                "units": self.units,
                "environment_state": self.environment_state,
                "current": {"head": self.head, "tree": self.content, "state": state, "units": self.current},
            }
            if self.independent_observations:
                document["independent_observations"] = self.independent_observations
            if plan is not None:
                document["current"]["plan"] = plan
                document["current"]["plan_sha256"] = self.package_plan_sha256
                self.source_plans[self.package_plan_sha256] = plan
            if self.source_plans:
                active = set(self._plan_ref_counts)
                if plan is not None:
                    active.discard(self.package_plan_sha256)
                # Retain exactly the source plans needed by held evidence.
                # The current plan is already authenticated in current.plan.
                document["plans"] = {key: value for key, value in self.source_plans.items() if key in active}
            if not receipts.store_preventive_checkpoint(
                self.root,
                document,
                self.signer,
                self.checkpoint_writer,
                self._dirty_units,
                self._dirty_current,
                state in {"planned", "passed", "blocked"},
            ):
                self.checkpoint_failures += 1
                return False
            self._dirty_units.clear()
            self._dirty_current.clear()
            self.package_sha256 = self.checkpoint_writer.last_digest
            self.checkpoint_writes += 1
            return True
        except (OSError, ValueError, receipts.ValidationEvidenceUnavailable, subprocess.SubprocessError):
            self.checkpoint_failures += 1
            return False
        finally:
            self.checkpoint_seconds += time.monotonic() - began
