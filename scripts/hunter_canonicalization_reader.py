"""Read-only Canonicalization planning; the existing Writer remains sole publication authority."""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
import tempfile
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from hunter_readiness_handoff import (
    _HANDOFF_WORKFLOW_PATH,
    BASE_BRANCH,
    REVIEW_RELATIVE_PATH,
    CanonicalizationCandidatePrError,
    _canonical_digest,
    _sha40,
)

from hunter.evidence_intelligence import controlled_learning_integration as learning
from hunter.evidence_intelligence.incremental_knowledge_learning import LearningLedgerError, build_learning_ledger

if TYPE_CHECKING:
    from hunter.automation.issue_agent_knowledge import KnowledgeView

DEDICATED_BRANCH = "canonicalization/defect-registry-auto"
ACTIVE_BRANCH_PREFIX = "fix/hunter-canonicalization-"
REGISTRY_RELATIVE_PATH = "docs/DEFECT_REGISTRY.json"
DISPOSITIONS_RELATIVE_PATH = "docs/REVIEWER_FINDING_DISPOSITIONS.json"
RunCommand = Callable[[Sequence[str]], "subprocess.CompletedProcess[str]"]


@dataclass(frozen=True)
class CanonicalizationPlan:
    """The pure, git-free decision of what this run would do."""

    changed: bool
    integrated_proposal_ids: tuple[str, ...]
    skipped_items: int
    registry_bytes: bytes
    pending_adjudication: int = 0


def compute_plan(
    *,
    pr: int,
    head: str,
    base: str,
    observations: list[dict[str, object]],
    origin_registry_bytes: bytes,
    verified_knowledge: KnowledgeView | None = None,
) -> CanonicalizationPlan:
    """Compute the canonicalization delta against a supplied registry snapshot.

    Pure and git-free: no filesystem outside a private temp registry copy, no
    subprocess, no network. The Reader calls the same pure integration
    authority as the Writer, without changing shared canonical file paths.
    """

    with tempfile.TemporaryDirectory(prefix="hunter-canonicalization-plan-") as scratch:
        scratch_path = Path(scratch)
        registry_path = scratch_path / "DEFECT_REGISTRY.json"
        registry_path.write_bytes(origin_registry_bytes)

        # The ledger must be built against the exact same registry snapshot it
        # is later replayed against (`registry_path`, holding
        # `origin_registry_bytes`) -- never against whatever
        # `learning.CANONICAL_DEFECT_REGISTRY` happens to point at on disk
        # right now. Building it against a different snapshot than the one
        # `materialize_learning_ledger` replays against would bind the
        # proposal's `registry_digest` to the wrong content and fail closed
        # with "stale registry snapshot" the moment the two diverge (as they
        # do once `origin_registry_bytes` is an accumulated candidate rather
        # than the pristine on-disk registry).
        try:
            ledger = build_learning_ledger(pr, head, base, observations, registry_path)
        except LearningLedgerError as exc:
            raise CanonicalizationCandidatePrError(f"observations rejected: {exc}") from exc
        try:
            result = learning.integrate_learning_ledger(
                ledger, origin_registry_bytes, verified_knowledge=verified_knowledge
            )
        except learning.ControlledLearningIntegrationError as exc:
            raise CanonicalizationCandidatePrError(f"canonicalization rejected: {exc}") from exc

        final_bytes = result.registry_bytes if result.changed else origin_registry_bytes
        return CanonicalizationPlan(
            changed=result.changed,
            integrated_proposal_ids=result.integrated_proposal_ids,
            skipped_items=result.skipped_items,
            registry_bytes=final_bytes,
            pending_adjudication=result.pending_adjudication,
        )


def capture_reviewer_findings(
    *, observations: list[dict[str, object]], origin_bytes: bytes
) -> tuple[bytes, tuple[str, ...]]:
    """Append authenticated review observations as unvalidated durable findings.

    Capture is deliberately weaker than validation: seeing an authority-review
    finding is enough to make it impossible to disappear, but never enough to
    call it confirmed/resolved.  Validation/canonicalization remains governed by
    the existing replayable evidence path. Stable provider event identity makes
    duplicate review events a byte-identical no-op.

    The captured record also carries the finding's own substantive content
    (message, and path/line when the observation has them) under
    ``finding_evidence``. Provenance alone (reviewer/PR/event id/source SHA) is
    not enough: the transient lifecycle artifact that also holds this content
    expires after 90 days, and the source GitHub comment can itself be deleted
    (Codex P1, PR #530) -- without this, the durable RFD record would outlive
    every copy of what the finding actually said.
    """
    try:
        document = json.loads(origin_bytes)
    except json.JSONDecodeError as exc:
        raise CanonicalizationCandidatePrError("reviewer disposition registry is unreadable") from exc
    findings = document.get("findings") if isinstance(document, dict) else None
    if document.get("version") != 1 or not isinstance(findings, list):
        raise CanonicalizationCandidatePrError("reviewer disposition registry is malformed")
    existing = {str(item.get("id")) for item in findings if isinstance(item, dict)}
    added: list[str] = []
    for observation in observations:
        if observation.get("source") != "github-review" or observation.get("provider") != "github-review":
            continue
        event_id = observation.get("event_id")
        # Only inline comments are findings; overview reviews are not.
        if not isinstance(event_id, str) or not event_id.startswith("review-comment-"):
            continue
        reviewer = observation.get("reviewer")
        source_pr = observation.get("source_pr")
        message = observation.get("message")
        if (
            not isinstance(event_id, str)
            or not event_id.strip()
            or not isinstance(reviewer, str)
            or not reviewer.strip()
            or type(source_pr) is not int
            or not isinstance(message, str)
            or not message.strip()
        ):
            raise CanonicalizationCandidatePrError("review finding capture evidence is malformed")
        finding_id = f"RFD-AUTO-{source_pr}-{event_id}"
        if finding_id in existing:
            continue
        source_head = observation.get("source_event_head_sha") or observation.get("reviewed_head_sha")
        finding_evidence: dict[str, object] = {"message": message}
        path = observation.get("path")
        if path is not None:
            finding_evidence["path"] = path
        line = observation.get("line")
        if line is not None:
            finding_evidence["line"] = line
        findings.append(
            {
                "id": finding_id,
                "source_provenance": {
                    "reviewer": reviewer,
                    "pr_number": source_pr,
                    "reference": f"GitHub authority review event {event_id}; source_head={source_head}",
                },
                "finding_evidence": finding_evidence,
                "validation_state": "unvalidated",
            }
        )
        existing.add(finding_id)
        added.append(finding_id)
    rendered = (json.dumps(document, indent=2, ensure_ascii=False) + "\n").encode()
    return rendered, tuple(added)


def _run(run: RunCommand, command: Sequence[str], *, what: str) -> str:
    try:
        completed = run(command)
    except subprocess.CalledProcessError as exc:
        raise CanonicalizationCandidatePrError(f"{what} failed: {exc.stderr or exc}") from exc
    return completed.stdout


def _committed_blob(run: RunCommand, root: str, revision: str, path: str) -> bytes:
    """Read an exact regular Git blob without materializing unrelated components."""
    if not _sha40(revision):
        raise CanonicalizationCandidatePrError("invalid planning revision")
    entry = _run(
        run, ["git", "-C", root, "ls-tree", "-z", revision, "--", path], what="resolve committed planning input"
    )
    fields = entry.removesuffix("\0").split("\t")
    if len(fields) != 2 or not entry.endswith("\0") or fields[1] != path:
        raise CanonicalizationCandidatePrError("committed planning input missing or ambiguous")
    metadata = fields[0].split()
    if (
        len(metadata) != 3
        or metadata[0] not in {"100644", "100755"}
        or metadata[1] != "blob"
        or not _sha40(metadata[2])
    ):
        raise CanonicalizationCandidatePrError("committed planning input is not a regular Git blob")
    try:
        # Keep raw bytes: text-mode Git output can normalize line endings and
        # would change the exact digest used by the signed handoff.
        return subprocess.run(
            ["git", "-C", root, "cat-file", "blob", metadata[2]],
            check=True,
            capture_output=True,
        ).stdout
    except (OSError, subprocess.CalledProcessError) as exc:
        raise CanonicalizationCandidatePrError("committed planning input unavailable") from exc


def _recoverable_candidate_delta(run: RunCommand, root: str, main_sha: str, previous_sha: str) -> bool:
    """Reject stale squash-merged branches and non-knowledge orphan recovery.

    An ancestry test alone cannot identify a squash merge: the old tip is
    unreachable even when all its knowledge changes landed on main.
    """
    merge_base = _run(
        run,
        ["git", "-C", root, "merge-base", main_sha, previous_sha],
        what="resolve candidate fork point",
    ).strip()
    introduced = set(
        _run(
            run,
            ["git", "-C", root, "diff", "--name-only", merge_base, previous_sha],
            what="inspect candidate-introduced paths",
        ).splitlines()
    )
    knowledge_paths = {REGISTRY_RELATIVE_PATH, DISPOSITIONS_RELATIVE_PATH}
    allowed = knowledge_paths | {REVIEW_RELATIVE_PATH}
    unexpected = introduced - allowed
    if unexpected:
        raise CanonicalizationCandidatePrError(
            "orphan canonicalization branch contains non-knowledge changes: " + ", ".join(sorted(unexpected))
        )
    # Compare *contents* with current main independently: the old candidate
    # may be unreachable after a squash merge but carry no new knowledge.
    remaining = set(
        _run(
            run,
            ["git", "-C", root, "diff", "--name-only", main_sha, previous_sha, "--", *sorted(knowledge_paths)],
            what="verify remaining candidate knowledge content",
        ).splitlines()
    )
    return bool(introduced & knowledge_paths and remaining)


def _is_ancestor(run: RunCommand, root: str, ancestor_sha: str, descendant_sha: str) -> bool:
    """True when ``ancestor_sha`` is reachable from ``descendant_sha``.

    Decides whether the dedicated branch's previous tip has already been
    fully incorporated into ``main`` (a stale branch nothing depends on
    anymore, safe to rebuild fresh) or still carries an unmerged candidate
    proposal (must be built ON TOP of, never replaced -- otherwise a second
    finding processed before the first one's PR merges would silently
    overwrite the first finding's proposal instead of accumulating both,
    which is exactly the "concurrent processing must not lose evidence"
    property this script has to hold). Exit code 1 from
    ``git merge-base --is-ancestor`` means "not an ancestor" and is an
    expected outcome, not a failure; any other nonzero exit is a real error.
    """

    try:
        run(["git", "-C", root, "merge-base", "--is-ancestor", ancestor_sha, descendant_sha])
    except subprocess.CalledProcessError as exc:
        if exc.returncode == 1:
            return False
        raise CanonicalizationCandidatePrError(f"ancestor check failed: {exc.stderr or exc}") from exc
    return True


def _merged_candidate_tip(run: RunCommand, branch: str, previous_sha: str) -> bool:
    """A squash-merged historical branch is not an orphan to resurrect.

    Require GitHub's merged PR evidence bound to the exact remote branch tip;
    a similarly named or older merged PR cannot excuse a newer unmerged tip.
    """
    output = _run(
        run,
        [
            "gh",
            "pr",
            "list",
            "--head",
            branch,
            "--state",
            "merged",
            "--limit",
            "100",
            "--json",
            "headRefOid",
            "--jq",
            ".[].headRefOid",
        ],
        what="check merged candidate branch identity",
    )
    return previous_sha in output.splitlines()


def _existing_open_pr_number(run: RunCommand, branch: str) -> int | None:
    # Do not trust unqualified --head: a fork can use the same branch name.
    output = _run(
        run,
        [
            "gh",
            "pr",
            "list",
            "--state",
            "open",
            "--limit",
            "100",
            "--json",
            "number,headRefName,isCrossRepository,headRepositoryOwner,baseRefName",
            "--jq",
            '.[] | select(.headRefName == "'
            + branch
            + '" and .isCrossRepository == false and .headRepositoryOwner.login == "fafa33" and .baseRefName == "main") | .number',
        ],
        what="check trusted same-repository candidate PR",
    )
    numbers = output.splitlines()
    if len(numbers) > 1:
        raise CanonicalizationCandidatePrError("ambiguous owner candidate PR")
    return int(numbers[0]) if numbers else None


def _remote_generation_sha(run: RunCommand, root: str, repo: str, branch: str) -> str:
    output = _run(
        run, ["git", "-C", root, "ls-remote", "--heads", repo, branch], what="resolve remote candidate generation"
    )
    rows = output.splitlines()
    if len(rows) != 1 or not rows[0].endswith("refs/heads/" + branch):
        raise CanonicalizationCandidatePrError("ambiguous candidate remote ref")
    return rows[0].split()[0]


def _candidate_remote_generations(run: RunCommand, root: str, repo: str) -> list[str]:
    output = _run(
        run,
        ["git", "-C", root, "ls-remote", "--heads", repo, ACTIVE_BRANCH_PREFIX + "*"],
        what="discover existing owner-repository candidate branches",
    )
    return sorted(
        {
            line.split("refs/heads/", 1)[1]
            for line in output.splitlines()
            if "refs/heads/" in line and line.split("refs/heads/", 1)[1].startswith(ACTIVE_BRANCH_PREFIX)
        }
    )


def derive_reader_plan(
    *,
    pr: int,
    head: str,
    base: str,
    observations: list[dict[str, object]],
    repo: str,
    root: str,
    run: RunCommand,
    handoff: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], CanonicalizationPlan | None, bytes, bytes, bytes]:
    """Derive exact read-only claims and their retained source bytes."""
    # Anti-PR-sprawl invariant: review activity on work that is still open may
    # collect/upload evidence, but it must not create branches, commits, pushes,
    # or follow-on PRs. Canonicalization is continuation work and starts only
    # after the source PR has actually merged.
    identity = _run(
        run,
        ["gh", "pr", "view", str(pr), "--json", "state,mergedAt,headRefOid,baseRefOid"],
        what="authenticate exact source PR",
    )
    try:
        source = json.loads(identity)
        if not isinstance(source, dict) or source.get("headRefOid") != head or source.get("baseRefOid") != base:
            raise ValueError("revision mismatch")
    except (ValueError, TypeError) as exc:
        raise CanonicalizationCandidatePrError("source PR exact HEAD/Base cannot be authenticated") from exc
    if source.get("state") != "MERGED" or not source.get("mergedAt"):
        return {"state": "DEFERRED", "source_pr": pr, "head": head, "base": base}, None, b"", b"", b""

    _run(run, ["git", "-C", root, "fetch", repo, BASE_BRANCH], what="fetch base branch")
    main_sha = _run(run, ["git", "-C", root, "rev-parse", "FETCH_HEAD"], what="resolve base branch tip").strip()
    if handoff is not None:
        # The artifact is merely transport. Re-anchor both executed trusted
        # revisions in current main, independently of the manifest.
        reader_sha, workflow_sha = handoff["reader_sha"], handoff["workflow_sha"]
        if not all(_sha40(sha) and _is_ancestor(run, root, sha, main_sha) for sha in (reader_sha, workflow_sha)):
            raise CanonicalizationCandidatePrError("handoff producer is not in trusted main history")
        if _run(
            run,
            ["git", "-C", root, "show", f"{reader_sha}:{_HANDOFF_WORKFLOW_PATH}"],
            what="verify reader workflow",
        ) != _run(
            run,
            ["git", "-C", root, "show", f"{workflow_sha}:{_HANDOFF_WORKFLOW_PATH}"],
            what="verify executed workflow definition",
        ):
            raise CanonicalizationCandidatePrError("handoff workflow definition is not bound to reader checkout")

    # A single active generation is shared by all source PRs. After merge,
    # the next generation is named from the new main tip. Unlike the old
    # fixed branch, no generation ever requires a non-fast-forward push.
    remote_generations = _candidate_remote_generations(run, root, repo)
    active = [name for name in remote_generations if _existing_open_pr_number(run, name) is not None]
    orphans = [
        name
        for name in remote_generations
        if name not in active and not _merged_candidate_tip(run, name, _remote_generation_sha(run, root, repo, name))
    ]
    if len(active) > 1 or len(orphans) > 1 or (active and orphans):
        raise CanonicalizationCandidatePrError("ambiguous canonicalization generations; refusing new proposal")
    branch = (active or orphans or [ACTIVE_BRANCH_PREFIX + main_sha[:16]])[0]

    # Best-effort: the dedicated branch may not exist yet (first run ever).
    # Fetching it (rather than only `ls-remote`) also pulls its tree/blob
    # objects into this repository's shared object store, which the
    # exact committed input reader and ancestry checks require locally.
    previous_sha: str | None = None
    # An absent ref is established by authenticated ls-remote, not by an
    # arbitrary fetch exception (which could be authentication or I/O).
    remote_ref = _run(
        run,
        ["git", "-C", root, "ls-remote", "--heads", repo, branch],
        what="authenticate dedicated branch presence",
    ).splitlines()
    if remote_ref:
        if len(remote_ref) != 1 or not remote_ref[0].endswith("refs/heads/" + branch):
            raise CanonicalizationCandidatePrError("ambiguous candidate remote ref")
        observed_tip = remote_ref[0].split()[0]
        if re.fullmatch(r"[0-9a-f]{40}", observed_tip) is None:
            raise CanonicalizationCandidatePrError("invalid candidate remote ref")
        _run(run, ["git", "-C", root, "fetch", repo, branch], what="fetch dedicated branch")
        previous_sha = _run(
            run, ["git", "-C", root, "rev-parse", "FETCH_HEAD"], what="resolve dedicated branch tip"
        ).strip()
        if previous_sha != observed_tip:
            raise CanonicalizationCandidatePrError("candidate remote ref changed during fetch")
    elif branch in remote_generations:
        raise CanonicalizationCandidatePrError("candidate remote ref disappeared during inspection")

    # A merged PR can leave a squash-unreachable branch with historical
    # implementation changes. Never treat that exact merged tip as a live
    # orphan or use it as the next proposal base. Preserve its SHA for the
    # later compare-and-swap push lease.
    historical_merged_tip = (
        previous_sha is not None
        and _existing_open_pr_number(run, branch) is None
        and _merged_candidate_tip(run, branch, previous_sha)
    )

    # Accumulate onto the dedicated branch's own tip when it still carries
    # an unmerged candidate (not yet an ancestor of main); rebuild fresh
    # from main only for the first run ever, or once the branch's prior
    # content has already landed on main. Basing this unconditionally on
    # `main_sha` would let a second finding silently overwrite a first,
    # still-unmerged finding's proposal on the same branch/PR.
    base_sha = main_sha
    if previous_sha is not None and not historical_merged_tip and not _is_ancestor(run, root, previous_sha, main_sha):
        # A squash-merged candidate is not a Git ancestor of main. Only
        # accumulate a branch that still carries actual knowledge changes.
        if _recoverable_candidate_delta(run, root, main_sha, previous_sha):
            base_sha = previous_sha

    origin_registry_bytes = _committed_blob(run, root, base_sha, REGISTRY_RELATIVE_PATH)
    origin_dispositions_bytes = _committed_blob(run, root, base_sha, DISPOSITIONS_RELATIVE_PATH)
    captured_bytes, _ = capture_reviewer_findings(observations=observations, origin_bytes=origin_dispositions_bytes)
    dispositions_changed = captured_bytes != origin_dispositions_bytes
    plan = compute_plan(
        pr=pr,
        head=head,
        base=base,
        observations=observations,
        origin_registry_bytes=origin_registry_bytes,
    )
    # The isolated reader has no publication authority. Even a
    # recoverable orphan must be handed to the existing owner path.
    existing_pr = _existing_open_pr_number(run, branch) if previous_sha is not None else None
    orphan = (
        previous_sha is not None
        and not historical_merged_tip
        and not _is_ancestor(run, root, previous_sha, main_sha)
        and _recoverable_candidate_delta(run, root, main_sha, previous_sha)
        and existing_pr is None
    )
    state = (
        "PENDING_ORPHAN"
        if orphan
        else (
            "PENDING_DELTA"
            if plan.changed
            else "PENDING_ADJUDICATION" if dispositions_changed or plan.pending_adjudication else "NO-OP"
        )
    )
    current_plan = {
        "state": state,
        "source_pr": pr,
        "head": head,
        "base": base,
        "main": main_sha,
        "branch": branch,
        "previous_sha": previous_sha,
        "planning_base": base_sha,
        "existing_pr": existing_pr,
        "observations_sha256": _canonical_digest(observations),
        "registry_sha256": hashlib.sha256(origin_registry_bytes).hexdigest(),
        "dispositions_sha256": hashlib.sha256(origin_dispositions_bytes).hexdigest(),
        "planned_registry_sha256": hashlib.sha256(plan.registry_bytes).hexdigest(),
        "planned_dispositions_sha256": hashlib.sha256(captured_bytes).hexdigest(),
        "raw_disposition_delta": dispositions_changed,
        "integrated_proposal_ids": list(plan.integrated_proposal_ids),
    }
    return current_plan, plan, origin_registry_bytes, origin_dispositions_bytes, captured_bytes


def propose(
    *,
    pr: int,
    head: str,
    base: str,
    observations: list[dict[str, object]],
    repo: str,
    run: RunCommand,
    repo_root: Path | None = None,
    read_only: bool = False,
) -> str:
    if not read_only:
        raise CanonicalizationCandidatePrError("publication requires the authenticated owner handoff")
    plan, _, _, _, _ = derive_reader_plan(
        pr=pr,
        head=head,
        base=base,
        observations=observations,
        repo=repo,
        root=str(repo_root) if repo_root is not None else ".",
        run=run,
    )
    return json.dumps(plan, sort_keys=True)
