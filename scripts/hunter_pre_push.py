"""The repository-owned push boundary.

This boundary is where Issue #412 requires provenance and evidence-lifecycle
defects to be caught: *before* any remote mutation, with an actionable
diagnosis, rather than after a hosted push has already created a state that
needs a rewind to escape.

Issue #415 sharpened what that means. The boundary owns exactly the defects
whose discovery *after* publication would force a history rewrite or a
force-push -- commit identity, a stale authorization receipt, a ref that is not
the checked-out head -- plus the cheap deterministic gates, which fail fast and
cost seconds. It does not own the full repository test suite: a failing test is
repaired by the next commit with no rewind, so paying nine minutes here to
learn ten minutes early was duplicating, not protecting. The authoritative
exact-head full repository proof belongs to the hosted branch preflight, which
is the evidence trusted candidate admission has always actually required and
which no writer on any channel can mint. ``docs/VALIDATION_STAGE_CONTRACT.json``
is the machine-readable form of that ownership split.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tempfile
from collections.abc import Iterable
from pathlib import Path
from typing import Any

import hunter_connector_write_ingress as ingress
import hunter_pre_ready_review as review
import hunter_validation_receipt as receipts
import hunter_writer_provenance as provenance

ZERO_SHA = "0" * 40
NORMAL_MODE = "normal"
TESTS_FIRST_RED_MODE = "tests-first-red"
MODE_MARKER = Path(".hunter-preflight-mode")


def _run_git(*args: str) -> str:
    completed = subprocess.run(
        ("git", *args),
        check=False,
        capture_output=True,
        text=True,
    )
    if completed.returncode != 0:
        detail = completed.stderr.strip() or completed.stdout.strip() or "git command failed"
        raise RuntimeError(detail)
    return completed.stdout.strip()


def _parse_updates(lines: Iterable[str]) -> list[tuple[str, str, str]]:
    updates: list[tuple[str, str, str]] = []
    for raw in lines:
        line = raw.strip()
        if not line:
            continue
        parts = line.split()
        if len(parts) != 4:
            raise ValueError("malformed pre-push ref update")
        local_ref, local_sha, remote_ref, _remote_sha = parts
        if local_sha == ZERO_SHA:
            continue
        updates.append((local_ref, local_sha, remote_ref))
    return updates


def _require_clean_tree() -> None:
    if _run_git("status", "--porcelain=v1", "--untracked-files=normal"):
        raise RuntimeError("working tree must be clean before push preflight")


#: Reject actual OS-managed temporary roots, not all world-writable sticky
#: directories. Permissions alone do not imply macOS will purge a directory.
def _macos_temporary_roots() -> tuple[Path, ...]:
    roots = [Path(os.sep) / "private" / "tmp", Path(tempfile.gettempdir())]
    # Darwin's per-user temporary root is independent of TMPDIR overrides.
    try:
        user_temp = os.confstr("CS_DARWIN_USER_TEMP_DIR")
    except (AttributeError, OSError, ValueError):
        user_temp = None
    if user_temp:
        roots.append(Path(user_temp))
    return tuple(root.resolve() for root in roots)


def _require_persistent_worktree(
    repo_root: Path, platform: str | None = None, temporary_roots: tuple[Path, ...] | None = None
) -> None:
    if (sys.platform if platform is None else platform) != "darwin":
        return
    try:
        resolved = repo_root.resolve()
        roots = (
            _macos_temporary_roots() if temporary_roots is None else tuple(root.resolve() for root in temporary_roots)
        )
    except OSError as exc:
        raise RuntimeError(f"cannot verify that worktree {repo_root} is in a persistent directory: {exc}") from exc
    for root in roots:
        if resolved == root or root in resolved.parents:
            raise RuntimeError(
                f"worktree {resolved} is under the macOS purge-managed temporary directory {root}; "
                "create the worktree in a persistent directory (for example ~/hunter-wt-<issue>) and push from there"
            )


def _require_exact_head(updates: list[tuple[str, str, str]], head_sha: str) -> None:
    branch_updates = [
        (remote_ref, local_sha) for _local_ref, local_sha, remote_ref in updates if remote_ref.startswith("refs/heads/")
    ]
    if not branch_updates:
        return
    mismatched = [(remote_ref, local_sha) for remote_ref, local_sha in branch_updates if local_sha != head_sha]
    if mismatched:
        refs = ", ".join(remote_ref for remote_ref, _local_sha in mismatched)
        raise RuntimeError(
            "pre-push enforcement only authorizes the checked-out exact HEAD; "
            f"checkout the branch being pushed first: {refs}"
        )


def _committed_marker(head_sha: str) -> str | None:
    marker_spec = f"{head_sha}:{MODE_MARKER.as_posix()}"
    exists = subprocess.run(
        ("git", "cat-file", "-e", marker_spec),
        check=False,
        capture_output=True,
        text=True,
    )
    if exists.returncode != 0:
        return None
    return _run_git("show", marker_spec)


def _select_preflight_mode(head_sha: str) -> str:
    raw = _committed_marker(head_sha)
    if raw is None:
        return NORMAL_MODE
    mode = raw.rstrip("\n")
    if mode != TESTS_FIRST_RED_MODE:
        raise RuntimeError("committed .hunter-preflight-mode must contain exactly tests-first-red")
    return mode


def _preflight_command(mode: str) -> tuple[str, ...]:
    return ("python", "scripts/hunter_pr_preflight.py", "--mode", mode)


def _run_push_safety_lane() -> int:
    """Run the deterministic gates that must pass before any network mutation.

    Uses aggregate execution mode over PUSH_SAFETY_GATES so all independent
    failures are collected in a single pre-push run.
    Every gate here is cheap, so formatting, linting, or registry defects
    are reported together in seconds instead of behind sequential restarts.
    The full repository test suite is deliberately not among them.
    """
    import hunter_pr_preflight as preflight

    # The Mac push hook has shown nondeterministic Black multiprocessing results
    # on an unchanged file. Preserve the full repository check and trusted
    # quality contract; serialize only this local pre-push Black invocation.
    push_gates = tuple(
        (name, (*command[:-1], "--workers", "4", command[-1])) if name == "Black" else (name, command)
        for name, command in preflight.PUSH_SAFETY_GATES
    )
    # The six push-safety gates are independent and read-only. Running them on
    # three workers removes serial idle time without changing any command,
    # dependency or pass/fail decision; the report keeps canonical gate order.
    exit_code, _report = preflight.run_aggregate_gates(push_gates, timeout_seconds=180, parallel_workers=3)
    return exit_code


def _test_subprocess_environment() -> dict[str, str]:
    """Keep git-push hook repository bindings out of nested test repositories."""
    from hunter_ci_impact import repository_independent_environment

    return repository_independent_environment()


def _run_preventive_obligations(head_sha: str, *, include_local_stage_contracts: bool = True) -> int:
    """Execute applicable known-defect obligations at the existing push boundary.

    This is not a new gate and not trusted proof: it is the deterministic local
    pre-publication check that refuses a candidate whose focused preventive
    obligations were not actually executed successfully. Hosted exact-HEAD
    verification remains independently authoritative.
    """
    from hunter_ci_impact import enforce_preventive_obligations

    base = provenance.resolve_governed_base(head_sha)
    return enforce_preventive_obligations(base, head_sha, include_local_stage_contracts=include_local_stage_contracts)


def _lane_label(mode: str) -> str:
    if mode == TESTS_FIRST_RED_MODE:
        return "canonical tests-first-red preflight"
    return "push-safety lane"


def report_full_repository_proof_ownership(repo_root: Path, head_sha: str, mode: str) -> None:
    """Say who owns the full repository proof for this head -- and never re-run it.

    A recorded local receipt for this exact identity is reported rather than
    repeated: Issue #415 forbids validating one immutable candidate with the
    same suite twice. Without one, the hosted exact-head branch preflight owns
    that proof and trusted candidate admission fails closed until it lands, so
    nothing is being skipped here -- only moved to the boundary that owns it.
    """

    if mode == TESTS_FIRST_RED_MODE:
        print(
            "[Hunter Pre-Push] DRAFT-ONLY: tests-first-red proves a declared RED result, "
            "which is never full repository proof."
        )
        return

    try:
        blocker = receipts.reuse_blocker(repo_root, head_sha=head_sha)
    except Exception as exc:  # noqa: BLE001 - reporting must never block an otherwise authorized push
        print(f"[Hunter Pre-Push] NOTE: full repository proof ownership is unreportable ({exc})")
        return
    if blocker is None:
        print(
            f"[Hunter Pre-Push] LOCAL-FULL-PROOF: a recorded receipt already covers exact HEAD {head_sha}; "
            "the full lane is not re-run."
        )
        return
    print(
        f"[Hunter Pre-Push] HOSTED-OWNS-FULL-PROOF: {blocker}. "
        "Hunter / Pre-PR Preflight validates this exact head and candidate admission fails closed without it."
    )


def _validate_writer_provenance(head_sha: str) -> None:
    """Refuse to publish a range whose commit identity is not authorization-bound.

    The mismatch PR #411 hit -- commits recorded under an implementation agent's
    Git identity instead of the authorization-bound writer -- is only repairable
    by rewriting the commits, so discovering it after the push is what forces a
    rewind. Checked here, the repair is local and free.
    """

    problem = provenance.check_range(head_sha)
    if problem is not None:
        raise RuntimeError(problem)


def _validate_receipt_freshness(head_sha: str) -> None:
    """The connector receipt is the final mutation, so a stale one blocks the push.

    Applicable only to a receipt *this candidate wrote*. A merged connector
    contribution leaves its receipt on the base branch, so every later candidate
    inherits the file at its head; reading mere presence as a claim about the
    current range would refuse every ordinary push for a receipt belonging to
    already-merged work. When the candidate does write one, its bound change set
    must still describe the exact governed range: any content edited after the
    receipt was minted invalidates it, and pushing it would publish claims that
    trusted admission will reject anyway.
    """

    try:
        base = provenance.resolve_governed_base(head_sha)
        changes = review.local_changes(base, head_sha)
    except (provenance.GitEvidenceUnavailable, review.GitEvidenceUnavailable) as exc:
        raise RuntimeError(f"receipt freshness evidence is unavailable ({exc})") from exc

    # Both governance-evidence artifacts sit outside the receipt's authorized
    # content set, matching what the trusted controller re-derives at admission.
    evidence_paths = {ingress.AUTHORIZATION_RECEIPT_PATH, review.REVIEW_RELATIVE_PATH}
    renamed_onto_evidence = sorted(
        change.previous_path for change in changes if change.status == "renamed" and change.path in evidence_paths
    )
    if renamed_onto_evidence:
        # Mirrors what trusted admission refuses. Without it, renaming a file
        # onto an evidence path would remove it from the receipt-bound set and
        # carry its disappearance out of the governed range unnoticed.
        raise RuntimeError(
            "a governance evidence path may not be used as a rename destination: " + ", ".join(renamed_onto_evidence)
        )

    written = [
        change
        for change in changes
        if change.path == ingress.AUTHORIZATION_RECEIPT_PATH and change.status in {"added", "modified"}
    ]
    if not written:
        # Either the candidate does not touch the receipt at all, or it retires
        # one inherited from the base branch. Retiring is not a claim about this
        # range, so there is nothing to hold to the range; a connector candidate
        # that removes its own receipt is refused by trusted admission instead,
        # which requires a namespace candidate to carry one.
        return

    receipt_path = Path(ingress.AUTHORIZATION_RECEIPT_PATH)
    if not receipt_path.is_file():
        raise RuntimeError(
            f"{ingress.AUTHORIZATION_RECEIPT_PATH} is in this candidate's change set but missing from the tree"
        )
    try:
        document = json.loads(receipt_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"{ingress.AUTHORIZATION_RECEIPT_PATH} is unreadable ({type(exc).__name__}: {exc})") from exc

    authorization, parse_error = ingress.ConnectorWriteAuthorization.from_document(document)
    if authorization is None:
        raise RuntimeError(f"{ingress.AUTHORIZATION_RECEIPT_PATH} is not a valid receipt ({parse_error})")

    governed = tuple(change for change in changes if change.path not in evidence_paths)
    if ingress.normalize_changes(governed) != ingress.normalize_changes(authorization.changes):
        raise RuntimeError(
            f"{ingress.AUTHORIZATION_RECEIPT_PATH} is stale: content changed after the receipt was minted. "
            "Regenerate the receipt as the final mutation, after code, tests, formatting and review fixes."
        )


def _governing_issue_criteria(updates: Iterable[tuple[str, str, str]]) -> tuple[str, tuple[str, ...] | None, str]:
    """The governing Issue's normalized acceptance criteria, from trusted evidence.

    Returns ``(issue, criteria, failure_reason)``. ``criteria`` is ``None`` only
    when coverage against the governing Issue cannot be proven; ``failure_reason``
    is empty exactly when no governing Issue exists to measure against (so a push
    with genuinely nothing to cover is not blocked). The derivation mirrors hosted
    Candidate Admission: the Issue a branch binds is the Issue the *pushed remote
    branch ref* binds -- the head ref of the pull request this push creates -- not
    the name of the checked-out local branch, which can differ from it and hosts
    nothing; the Issue body is read from the canonical repository on GitHub (never
    from the candidate); and the criteria are parsed with the same parser the
    hosted gate uses. A single pre-push invocation that reaches for multiple
    remote branches bound to *different* Issues is ambiguous: hosted Candidate
    Admission evaluates each pushed head independently, so the same review
    would be admitted for one head and rejected for another, and no single
    claimed Issue can make that mix Ready. Review evidence that is unreadable
    or structurally invalid is evidence that cannot be measured, so it fails
    closed as a coverage doubt instead of ever claiming READY-ELIGIBLE or
    crashing the push boundary.
    """

    try:
        claim: Any = review.read_review_document()
    except review.GitEvidenceUnavailable as exc:
        return "", None, f"the pre-ready hostile review evidence is unreadable ({exc})"
    if claim is not None and not isinstance(claim, dict):
        return "", None, "the pre-ready hostile review evidence is not a JSON object"
    claims = claim.get("claims") if isinstance(claim, dict) else None
    if claims is not None and not isinstance(claims, dict):
        return "", None, "the pre-ready hostile review evidence claims are not an object"
    claimed_issue = str((claims or {}).get("issue") or "").strip().lstrip("#")

    from hunter_governance_review_v2 import issue_for_branch, read_issue_acceptance_criteria

    pushed_issues = sorted(
        {
            issue_for_branch(remote_ref)
            for _local_ref, _local_sha, remote_ref in updates
            if remote_ref.startswith("refs/heads/")
        }
        - {None}
    )
    if len(pushed_issues) > 1:
        return (
            "",
            None,
            "the push reaches for multiple remote branches binding different Issues "
            f"({', '.join(f'#{issue}' for issue in pushed_issues)}); hosted Candidate Admission evaluates each "
            "pushed head independently, so readiness is ambiguous and acceptance-criteria coverage cannot be "
            "proven for the mix",
        )
    if claimed_issue and pushed_issues and claimed_issue not in pushed_issues:
        return (
            claimed_issue,
            None,
            (
                f"the pre-ready hostile review claims Issue #{claimed_issue}, but the pushed branch binds "
                f"Issue #{', '.join(pushed_issues)}; hosted Candidate Admission binds the pushed head ref"
            ),
        )
    if claimed_issue.isdigit():
        issue = claimed_issue
    elif len(pushed_issues) == 1:
        issue = pushed_issues[0]
    else:
        issue = ""
    if not issue:
        return "", None, ""

    token = receipts.github_access_token()
    if not token:
        return issue, None, "no GitHub token is available to read the governing Issue's acceptance criteria"
    repository = receipts.repository_from_remotes()
    if not repository:
        return issue, None, "the GitHub repository could not be derived from git remotes"

    state, criteria, criteria_error = read_issue_acceptance_criteria(repository, token, issue)
    if state != "present":
        return issue, None, f"governing Issue #{issue} acceptance-criteria evidence is unavailable ({criteria_error})"
    return issue, criteria, ""


def require_current_review_request_if_present(head_sha: str, updates: Iterable[tuple[str, str, str]]) -> None:
    """Do not make review-request freshness a push prerequisite.

    A missing or stale review-request document must never deadlock code push
    or deterministic merge authority. Issue #534 (root cause 2): nothing in
    this repository auto-generates or regenerates a review-request document --
    `hunter_review_orchestrator.ensure_current` only ever consumes an existing
    valid one, it never produces one. The contributor commits it via
    `python scripts/hunter_pre_ready_review.py --request`, and until that
    lands at the exact head, trusted review orchestration has nothing valid to
    act on: no orchestration cycle can be published and the reviewer
    opportunity cannot start. `report_pre_ready_review_state` below prints an
    actionable NOTE for exactly this state; nothing here blocks the push.
    """
    return


def report_pre_ready_review_state(head_sha: str, updates: Iterable[tuple[str, str, str]]) -> None:
    """Report review-request/review freshness without gating a push."""
    try:
        base = provenance.resolve_governed_base(head_sha)
        _issue, issue_criteria, _criteria_reason = _governing_issue_criteria(updates)
        verdict = review.verify_local(base, head_sha, issue_criteria=issue_criteria)
    except Exception as exc:
        print(f"[Hunter Pre-Push] NOTE: optional external review state is unknown ({exc})")
        return
    if verdict.ok:
        print(f"[Hunter Pre-Push] OPTIONAL-REVIEW-CURRENT: {verdict.reason}")
        return
    actionable = (
        " Once this candidate is Ready for Review, no reviewer opportunity can start until a review "
        "request for this exact head is committed (python scripts/hunter_pre_ready_review.py --request "
        "<judgement.json> --issue <N> --base <base-sha>); nothing regenerates it automatically."
        if verdict.state == "missing"
        else ""
    )
    print(
        f"[Hunter Pre-Push] NOTE: optional external review is {verdict.state} ({verdict.reason}); "
        f"this does not block push or deterministic merge authority.{actionable}",
        flush=True,
    )


def _run_hgcc_contract_check(repository: str) -> subprocess.CompletedProcess[str]:
    """Isolate live-contract invocation from the existing push-safety runner seam."""
    return subprocess.run(
        (sys.executable, "scripts/hunter_github_contract.py", repository),
        check=False,
        capture_output=True,
        text=True,
    )


def enforce_credential_free_candidate_safety(lines: Iterable[str]) -> int:
    """Check unsigned candidate content without treating it as an authorized push.

    This entrypoint is selected only by the trusted validator invocation. It
    retains exact-HEAD, clean-tree, immutable-base mode and deterministic
    push-safety gates. Writer signatures, receipts and live GitHub contracts
    belong to the signed publication/admission boundary, not an unsigned
    credential-free candidate clone. It never grants push authority.
    """
    updates = _parse_updates(lines)
    if not updates:
        raise RuntimeError("candidate safety requires one exact branch update")
    if len(updates) != 1 or not updates[0][2].startswith("refs/heads/"):
        raise RuntimeError("candidate safety requires exactly one branch update")
    repo_root = Path(_run_git("rev-parse", "--show-toplevel")).resolve()
    os.chdir(repo_root)
    head = _run_git("rev-parse", "HEAD")
    _require_clean_tree()
    _require_exact_head(updates, head)
    if _select_preflight_mode(head) != NORMAL_MODE:
        raise RuntimeError("candidate safety refuses tests-first-red mode")
    result = _run_push_safety_lane()
    if result != 0:
        return result or 1
    preventive = _run_preventive_obligations(head, include_local_stage_contracts=True)
    if preventive != 0:
        return preventive or 1
    _require_clean_tree()
    if _run_git("rev-parse", "HEAD") != head:
        raise RuntimeError("candidate safety HEAD changed during validation")
    _require_exact_head(updates, head)
    print(f"[Hunter Candidate Safety] PASS: exact unsigned HEAD {head} passed deterministic safety gates")
    return 0


def _local_push_completion(root: Path, head: str, updates: list[tuple[str, str, str]], *, record: bool = False) -> bool:
    """Consume only the existing signed terminal DPM root, not a second proof authority."""
    from hunter_ci_impact import preventive_environment

    try:
        signer = receipts.preventive_signer(root, head)
        if signer is None:
            return False
        document, writer = receipts.open_preventive_checkpoint(root, signer)
        if document is None:
            return False
        current = document.get("current")
        prior_env = document.get("environment_state")
        if not isinstance(current, dict) or not isinstance(prior_env, dict):
            return False
        plan = current.get("plan")
        units = current.get("units")
        if not isinstance(plan, dict) or not isinstance(units, dict) or not isinstance(plan.get("packages"), dict):
            return False
        base = provenance.resolve_governed_base(head)
        tree = receipts.preventive_content_identity(root)
        definition = receipts.definition_identity(root)
        environment = receipts.preventive_environment_snapshot(preventive_environment(), root, prior_env)["identity"]
        workspace = hashlib.sha256(
            (str(root.resolve()) + "\0" + receipts._run_preventive_git(root, "rev-parse", "--git-common-dir")).encode()
        ).hexdigest()
        if (
            document.get("workspace") != workspace
            or current.get("state") != "passed"
            or current.get("head") != head
            or current.get("tree") != tree
            or document.get("base") != base
            or prior_env.get("terminal_stable") != "yes"
            or plan.get("head") != head
            or plan.get("base") != base
            or plan.get("tree") != tree
            or plan.get("definition") != definition
            or plan.get("environment") != environment
            or receipts.preventive_unit_digest(plan) != current.get("plan_sha256")
            or set(units) != set(plan["packages"])
            or any(
                not isinstance(row, dict) or row.get("outcome") not in {"executed", "reused"} for row in units.values()
            )
        ):
            return False
        expected = {
            "head": head,
            "tree": tree,
            "base": base,
            "definition": definition,
            "environment": environment,
            "plan_sha256": current["plan_sha256"],
            "updates": [list(item) for item in sorted(updates)],
            "mode": NORMAL_MODE,
        }
        if not record:
            return current.get("local_push_completion") == expected
        # Only the existing complete normal pre-push path calls record=True,
        # after all mandatory local gates AND signed DPM packages passed.
        current["local_push_completion"] = expected
        return receipts.store_preventive_checkpoint(root, document, signer, writer, set(), set(), True)
    except (
        OSError,
        ValueError,
        TypeError,
        KeyError,
        receipts.ValidationEvidenceUnavailable,
        subprocess.SubprocessError,
    ):
        return False


def enforce_pre_push(lines: Iterable[str]) -> int:
    # Routing information is not a test/runtime input or proof. It can only
    # require the existing signed completion; it never grants an exemption.
    transport_phase = os.environ.pop("HUNTER_PUSH_TRANSPORT_PHASE", "") == "1"
    prevalidate = os.environ.pop("HUNTER_PUSH_PREVALIDATE", "") == "1"
    push_lines = list(lines)
    updates = _parse_updates(push_lines)
    if not updates:
        return 0

    repo_root = Path(_run_git("rev-parse", "--show-toplevel")).resolve()
    _require_persistent_worktree(repo_root)
    os.chdir(repo_root)
    before_head = _run_git("rev-parse", "HEAD")
    _require_clean_tree()
    _require_exact_head(updates, before_head)
    # Issue #545: the signed publication boundary governs only newly pushed
    # commits, not unrelated historical commits already on the remote ref.
    for raw_update in push_lines:
        fields = raw_update.split()
        if len(fields) != 4:
            raise RuntimeError("malformed pre-push ref update")
        local_ref, local_sha, remote_ref, remote_sha = fields
        if local_sha == ZERO_SHA:
            continue
        problem = provenance.check_publish_range(local_sha, remote_sha)
        if problem:
            raise RuntimeError(problem)
    _validate_receipt_freshness(before_head)
    # HGCC-1: shared read-only GitHub contract observation for every agent using
    # the repository-owned push boundary. No independent status publisher.
    repository = receipts.repository_from_remotes()
    if not repository:
        raise RuntimeError("HGCC-1 cannot determine GitHub repository")
    contract_check = _run_hgcc_contract_check(repository)
    if contract_check.returncode:
        raise RuntimeError(f"HGCC-1 contract unavailable: {contract_check.stderr.strip()}")
    print("[Hunter Pre-Push] HGCC-1: live GitHub rulesets observed")
    mode = _select_preflight_mode(before_head)

    # Diagnose the immutable request before spending the validation budget.
    # This is advisory; the hosted review authority still verifies its own evidence.
    report_pre_ready_review_state(before_head, updates)

    if mode == NORMAL_MODE and _local_push_completion(repo_root, before_head, updates):
        # Live signature, ref, GitHub contract and review checks still run.
        # The original hook remains the sole admission path.
        _require_clean_tree()
        if _run_git("rev-parse", "HEAD") != before_head:
            return 2
        _require_exact_head(updates, before_head)
        require_current_review_request_if_present(before_head, updates)
        print(f"[Hunter Pre-Push] PASS: authenticated local completion for exact HEAD {before_head}")
        return 0
    if transport_phase:
        print(
            "[Hunter Pre-Push] BLOCKED: no exact signed local completion; validate outside the transport",
            file=sys.stderr,
        )
        return 2
    if prevalidate and (mode != NORMAL_MODE or receipts.preventive_signer(repo_root, before_head) is None):
        # No body has executed. The launcher retains the original full hook for
        # modes without the existing signed reusable completion contract.
        return 75

    if mode == TESTS_FIRST_RED_MODE:
        returncode = subprocess.run(
            _preflight_command(mode), check=False, env=_test_subprocess_environment()
        ).returncode
    else:
        returncode = _run_push_safety_lane()
    if returncode != 0:
        print(
            f"[Hunter Pre-Push] BLOCKED: {_lane_label(mode)} exited {returncode}",
            file=sys.stderr,
        )
        return returncode or 1

    if mode == NORMAL_MODE:
        preventive_result = _run_preventive_obligations(before_head)
        if preventive_result != 0:
            print("[Hunter Pre-Push] BLOCKED: applicable preventive obligations failed", file=sys.stderr)
            return preventive_result

    after_head = _run_git("rev-parse", "HEAD")
    if after_head != before_head:
        print("[Hunter Pre-Push] BLOCKED: HEAD changed during preflight", file=sys.stderr)
        return 2
    try:
        _require_clean_tree()
        _require_exact_head(updates, after_head)
    except RuntimeError as error:
        print(f"[Hunter Pre-Push] BLOCKED: {error}", file=sys.stderr)
        return 2

    report_full_repository_proof_ownership(repo_root, after_head, mode)
    require_current_review_request_if_present(after_head, updates)
    if mode == NORMAL_MODE:
        recorded = _local_push_completion(repo_root, after_head, updates, record=True)
        if prevalidate and not recorded:
            print("[Hunter Pre-Push] BLOCKED: completed validation could not seal exact local proof", file=sys.stderr)
            return 2
    print(f"[Hunter Pre-Push] PASS: exact HEAD {after_head} passed the {_lane_label(mode)}")
    return 0


def main() -> int:
    try:
        return enforce_pre_push(sys.stdin)
    except (RuntimeError, ValueError) as error:
        print(f"[Hunter Pre-Push] BLOCKED: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
