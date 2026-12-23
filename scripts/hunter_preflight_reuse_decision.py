"""Whether the trusted candidate lane may reuse the exact-head host proof.

Issue #580: ``Hunter / Pre-PR Preflight`` (the authoritative hosted full-proof
lane) and ``Trusted Candidate Preflight Validation`` ran the identical full
Pytest suite on the identical candidate head, one after the other. The trusted
candidate lane exists to verify changes a candidate makes to the validation
definition itself -- the files whose edits the hosted push proof cannot
self-attest. When a candidate changes none of those files, the trusted lane's
full-suite run establishes nothing the hosted exact-head proof did not.

This decision is made by trusted default-branch code, never by candidate code,
and every failure mode refuses reuse:

1. **Changed-file evidence.** The candidate's changed paths are read from the
   pull-request API by the trusted controller. Unavailable or malformed evidence
   runs the full trusted gates.
2. **Trusted definition paths.** If any changed path is a trusted validation
   definition path, the candidate is carrying a definition the hosted proof
   cannot attest, so the full trusted gates run.
3. **The hosted exact-head proof.** Otherwise the reuse adjudicator verifies that
   a completed, successful exact-head ``Hunter / Pre-PR Preflight`` push run
   exists for the same immutable head SHA, with matching content, definition and
   toolchain identity, and that this runner matches the tree's pinned toolchain.
   Reuse is refused -- and the full trusted gates run -- on any mismatch, on an
   absent or still-running proof, on a tests-first-red head, or on any evidence
   unavailability.

Refusing reuse always runs the full trusted gates. It costs time, never proof.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import re
import stat
import subprocess
import time
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from importlib import metadata
from pathlib import Path

import hunter_ci_impact as impact
import hunter_governance_review_v2 as governance
import hunter_validation_receipt as receipts
import hunter_validation_reuse as reuse

#: Paths a candidate may not touch and still reuse the hosted exact-head proof.
#: The hosted push proof cannot attest changes to these files: the candidate's
#: own branch would execute them, so the trusted controller must re-run the
#: full gates against them. Base is the admission routing authority
#: (``PREFLIGHT_OWNED_PATHS``) plus the pytest/validation definition surfaces
#: the trusted structure guard already owns.
TRUSTED_DEFINITION_PATHS = frozenset(receipts.DEFINITION_PATHS) | receipts.TOOL_CONFIG_BASENAMES
TRUSTED_DEFINITION_PREFIXES = receipts.DEFINITION_PREFIXES


def is_trusted_definition_path(path: str) -> bool:
    """Only proof-producing definition paths require a second, fresh proof."""
    return receipts.is_definition_path(path)


def changed_paths_between(root: Path, source_head: str, current_head: str) -> tuple[list[str] | None, str]:
    """The exact commit delta between the source proof HEAD and the current HEAD.

    The pull-request files API reports the cumulative base-to-head diff, which
    can hide an ordinary code commit behind an earlier metadata-only commit.
    Equivalence must instead classify only what changed since the source proof.
    """
    if not re.fullmatch(r"[0-9a-f]{40}", source_head) or not re.fullmatch(r"[0-9a-f]{40}", current_head):
        return None, "source/current proof heads must be exact 40-hex commit IDs"
    try:
        completed = subprocess.run(
            ("git", "diff", "--name-only", "--diff-filter=ACDMRTUXB", source_head, current_head, "--"),
            cwd=root,
            check=False,
            capture_output=True,
            text=True,
        )
    except OSError as exc:
        return None, f"source-to-current diff unavailable ({type(exc).__name__}: {exc})"
    if completed.returncode != 0:
        return None, f"source-to-current diff unavailable ({completed.stderr.strip() or 'git diff failed'})"
    return completed.stdout.splitlines(), ""


@dataclass(frozen=True)
class PushLaneDecision:
    """A current-HEAD-bound push-lane outcome, never a fresh full proof claim."""

    reusable: bool
    reason: str
    execution_mode: str
    proof_digest: str = ""
    binding: reuse.EquivalenceBinding | None = None


def emit(
    reusable: bool,
    reason: str,
    *,
    execution_mode: str = reuse.PROOF_MODE_FULL,
    proof_digest: str = "",
) -> None:
    # Diagnostics may contain untrusted API bodies/paths. They must never add
    # records to the machine channel that decides whether gates can be skipped.
    reason = " ".join(reason.splitlines())
    print(f"[Preflight Reuse Decision] {'REUSE' if reusable else 'RUN-FRESH'}: {reason}")
    output = os.environ.get("GITHUB_OUTPUT")
    if not output:
        return
    with open(output, "a", encoding="utf-8") as handle:
        handle.write(f"reusable={'true' if reusable else 'false'}\n")
        handle.write(f"reason={reason}\n")
        handle.write(f"execution_mode={execution_mode}\n")
        handle.write(f"proof_digest={proof_digest}\n")


def _pr_identity_still_matches(
    repository: str, token: str, pr_number: int, head_sha: str, base_sha: str
) -> tuple[bool, str]:
    """Recheck the live PR after a reuse decision, before the gate can be skipped."""
    try:
        latest = governance.request_json(repository, token, "GET", f"pulls/{pr_number}")
        if (
            not isinstance(latest, dict)
            or not isinstance(latest.get("head"), dict)
            or latest["head"].get("sha") != head_sha
        ):
            return False, "PR head changed during proof adjudication"
        latest_base = latest.get("base")
        if not isinstance(latest_base, dict) or latest_base.get("sha") != base_sha:
            return False, "PR base changed during proof adjudication"
    except Exception as exc:  # noqa: BLE001 - fail closed
        return False, f"PR head recheck unavailable ({type(exc).__name__}: {exc})"
    return True, ""


def decide_push(git_root: Path, *, head_sha: str, repository: str, token: str) -> PushLaneDecision:
    """Adjudicate push-lane cross-HEAD reuse from trusted default-branch code.

    The push workflow checks out trusted code and calls this function with a
    read-only token. Candidate code neither decides reuse nor receives that
    token. A successful result is a NEW current-HEAD-bound equivalence decision
    that references the immutable source proof; it never claims fresh execution.
    Any absent, conflicting, stale or unverifiable identity runs the full suite.
    """
    if not re.fullmatch(r"[0-9a-f]{40}", head_sha):
        return PushLaneDecision(False, "push head is not an exact 40-hex commit ID", reuse.PROOF_MODE_FULL)
    if not isinstance(repository, str) or repository.count("/") != 1 or not all(repository.split("/")):
        return PushLaneDecision(False, "repository identity is malformed", reuse.PROOF_MODE_FULL)

    try:
        containing = governance.request_json(repository, token, "GET", f"commits/{head_sha}/pulls")
    except Exception as exc:  # noqa: BLE001 - unavailable PR identity must run full
        return PushLaneDecision(False, f"push PR identity unavailable ({type(exc).__name__})", reuse.PROOF_MODE_FULL)
    if not isinstance(containing, list) or len(containing) != 1 or not isinstance(containing[0], dict):
        return PushLaneDecision(False, "push HEAD has no unique PR identity", reuse.PROOF_MODE_FULL)
    pr = containing[0]
    if str(pr.get("state") or "") != "open":
        return PushLaneDecision(False, "push HEAD PR is not open", reuse.PROOF_MODE_FULL)
    pr_number = pr.get("number")
    if not isinstance(pr_number, int) or isinstance(pr_number, bool) or pr_number <= 0:
        return PushLaneDecision(False, "push PR number is malformed", reuse.PROOF_MODE_FULL)
    head = pr.get("head")
    base = pr.get("base")
    if not isinstance(head, dict) or str(head.get("sha") or "") != head_sha:
        return PushLaneDecision(False, "live PR head differs from the pushed exact HEAD", reuse.PROOF_MODE_FULL)
    head_repo = head.get("repo")
    if head_repo is not None:
        if not isinstance(head_repo, dict) or str(head_repo.get("full_name") or "").lower() != repository.lower():
            return PushLaneDecision(False, "fork/non-repository PR never authorizes reuse", reuse.PROOF_MODE_FULL)
    if (
        not isinstance(base, dict)
        or not isinstance(base.get("sha"), str)
        or not re.fullmatch(r"[0-9a-f]{40}", base["sha"])
    ):
        return PushLaneDecision(False, "push PR base identity is unavailable or malformed", reuse.PROOF_MODE_FULL)
    base_sha = base["sha"]

    source_head, problem = reuse.find_previous_proven_head(repository, token, head_sha, root=git_root)
    if not source_head:
        return PushLaneDecision(
            False, f"metadata-only candidate has no usable source proof ({problem})", reuse.PROOF_MODE_FULL
        )
    delta_paths, problem = changed_paths_between(git_root, source_head, head_sha)
    if problem:
        return PushLaneDecision(False, problem, reuse.PROOF_MODE_FULL)
    if not impact.classify_review_metadata_only(delta_paths or []):
        return PushLaneDecision(
            False, "candidate HEAD delta since the source proof is not metadata-only", reuse.PROOF_MODE_FULL
        )

    equivalent = reuse.verify_for_candidate(
        git_root,
        repository=repository,
        pr_number=pr_number,
        current_head=head_sha,
        base_sha=base_sha,
        token=token,
        source_proof_head=source_head,
    )
    if not equivalent.equivalent or equivalent.binding is None:
        return PushLaneDecision(False, f"cross-HEAD equivalence refused: {equivalent.reason}", reuse.PROOF_MODE_FULL)
    binding = equivalent.binding
    if (
        binding.current_head != head_sha
        or binding.source_proof_head != source_head
        or binding.base_sha != base_sha
        or binding.pr_number != pr_number
        or binding.repository != repository
        or not binding.proof_digest
    ):
        return PushLaneDecision(
            False, "equivalence binding does not match the pushed exact HEAD/PR", reuse.PROOF_MODE_FULL
        )
    still_matches, reason = _pr_identity_still_matches(repository, token, pr_number, head_sha, base_sha)
    if not still_matches:
        return PushLaneDecision(False, reason, reuse.PROOF_MODE_FULL)
    return PushLaneDecision(
        True,
        f"cross-HEAD proof reuse: {equivalent.reason}",
        reuse.PROOF_MODE_REUSE,
        binding.proof_digest,
        binding,
    )


def _near_completion_wait_budget(repository: str, token: str, head_sha: str) -> float:
    """Wait briefly only when the exact-HEAD hosted full proof is already mature.

    This is scheduling evidence, NOT proof authority. Any malformed/missing API
    response returns zero wait; canonical reuse.resolve still decides validity.
    """
    try:
        data = governance.request_json(repository, token, "GET", f"commits/{head_sha}/check-runs?per_page=100")
        checks = data.get("check_runs") if isinstance(data, dict) else None
        if not isinstance(checks, list):
            return 0.0
        matches = [
            c
            for c in checks
            if isinstance(c, dict)
            and c.get("name") == "Hunter Pre-PR Preflight"
            and c.get("head_sha") == head_sha
            and c.get("status") == "in_progress"
        ]
        if len(matches) != 1:
            return 0.0
        started = matches[0].get("started_at")
        if not isinstance(started, str):
            return 0.0
        elapsed = (datetime.now(UTC) - datetime.fromisoformat(started.replace("Z", "+00:00"))).total_seconds()
        # Observed full jobs normally need ~10–17 minutes. Starting together
        # must NOT impose a 120-second idle delay before the trusted suite.
        return 30.0 if 600 <= elapsed <= 1200 else 0.0
    except Exception:  # noqa: BLE001 - optional scheduling
        return 0.0


def decide(
    candidate_root: Path,
    *,
    head_sha: str,
    repository: str,
    pr_number: int,
    token: str,
    fetch: reuse.Fetch | None = None,
    wait_seconds: float = 0,
    poll_seconds: float = 15,
    trusted_definition_root: Path | None = None,
) -> tuple[bool, str]:
    """Whether the trusted candidate lane may stand on the hosted exact-head proof."""
    try:
        current = governance.request_json(repository, token, "GET", f"pulls/{pr_number}")
        if (
            not isinstance(current, dict)
            or not isinstance(current.get("head"), dict)
            or current["head"].get("sha") != head_sha
        ):
            return False, "PR current head differs from event exact head"
        base = current.get("base")
        base_sha = base.get("sha") if isinstance(base, dict) else None
        if not isinstance(base_sha, str) or not re.fullmatch(r"[0-9a-f]{40}", base_sha):
            return False, "PR base identity unavailable or malformed"
        ok, changed_paths, error = governance.read_pr_changed_paths(repository, token, pr_number)
    except Exception as exc:  # noqa: BLE001 - any failure must run the full trusted gates
        return False, f"changed-file evidence is unavailable ({type(exc).__name__}: {exc})"
    if not ok or changed_paths is None:
        return False, f"changed-file evidence is unavailable ({error or 'no evidence'})"

    touched = sorted(path for path in changed_paths if is_trusted_definition_path(path))
    if touched:
        return False, f"candidate changes trusted validation definition paths: {', '.join(touched)}"

    if trusted_definition_root is not None:
        try:
            if receipts.resolve_head_sha(trusted_definition_root) != base_sha:
                return False, "trusted definition checkout does not match the exact PR base"
            verified = reuse.resolve(
                candidate_root,
                event_name="pull_request",
                head_sha=head_sha,
                repository=repository,
                token=token,
                fetch=fetch,
                trusted_definition_root=trusted_definition_root,
            )
        except (OSError, receipts.ValidationEvidenceUnavailable) as exc:
            return False, f"trusted definition evidence unavailable ({exc})"
        if not verified.reusable:
            return False, verified.reason
        still_matches, reason = _pr_identity_still_matches(repository, token, pr_number, head_sha, base_sha)
        if not still_matches:
            return False, reason
        try:
            live_base = governance.request_json(repository, token, "GET", "git/ref/heads/main")
            if (
                not isinstance(live_base, dict)
                or live_base.get("ref") != "refs/heads/main"
                or not isinstance(live_base.get("object"), dict)
                or live_base["object"].get("sha") != base_sha
            ):
                return False, "protected main moved or base evidence is unavailable"
        except Exception as exc:  # noqa: BLE001 - unavailable identity is never reusable
            return False, f"protected main recheck unavailable ({type(exc).__name__})"
        return True, verified.reason

    # Issue #606: a metadata-only HEAD change (e.g. a review-request-only
    # commit) leaves the tested inputs unchanged. The metadata classification
    # applies to the source-proof-to-current commit delta, not to the cumulative
    # PR diff: an earlier metadata commit must not disguise a later code change.
    # Reuse is permitted only when the Canonical Proof Outcome Authority verifies
    # cross-HEAD equivalence and issues a NEW current-HEAD-bound decision.
    # Every missing/ambiguous identity fails closed into a fresh run.
    equivalence_refusal = ""
    # Ordinary code changes cannot reuse a *previous* HEAD, but may reuse a
    # concurrently completing full proof for this exact HEAD. Only the hosted
    # bounded-wait path (not existing zero-wait callers) takes that route.
    if changed_paths and impact.classify_review_metadata_only(changed_paths):
        source_head, source_problem = reuse.find_previous_proven_head(repository, token, head_sha)
        if not source_head:
            return False, f"metadata-only candidate has no usable source proof ({source_problem})"
        delta_paths, problem = changed_paths_between(candidate_root, source_head, head_sha)
        if problem:
            return False, problem
        if not impact.classify_review_metadata_only(delta_paths or []):
            return False, "candidate HEAD delta since the source proof is not metadata-only"
        equivalent = reuse.verify_for_candidate(
            candidate_root,
            repository=repository,
            pr_number=pr_number,
            current_head=head_sha,
            base_sha=base_sha,
            token=token,
            source_proof_head=source_head,
        )
        if equivalent.equivalent:
            # A successful equivalence skips the trusted gate chain, so it must
            # pass exactly the same live HEAD/base recheck as ordinary reuse.
            still_matches, reason = _pr_identity_still_matches(repository, token, pr_number, head_sha, base_sha)
            if not still_matches:
                return False, reason
            return True, f"cross-HEAD proof reuse: {equivalent.reason}"
        # Cross-HEAD equivalence is an additional opportunity, not a regression:
        # a metadata-only HEAD may already have its own valid exact-head proof.
        # Fall through to the existing exact-head resolver before running fresh.
        equivalence_refusal = equivalent.reason

    decision = reuse.resolve(
        candidate_root,
        event_name="pull_request",
        head_sha=head_sha,
        repository=repository,
        token=token,
        fetch=fetch,
    )
    # A concurrent push proof may still be running when pull_request_target
    # starts. Wait only a bounded interval; no candidate code or token executes
    # here. Every poll uses the existing canonical exact-head authority.
    deadline = time.monotonic() + max(0.0, wait_seconds)
    while not decision.reusable and time.monotonic() < deadline:
        time.sleep(min(max(0.1, poll_seconds), deadline - time.monotonic()))
        still_matches, reason = _pr_identity_still_matches(repository, token, pr_number, head_sha, base_sha)
        if not still_matches:
            return False, reason
        decision = reuse.resolve(
            candidate_root,
            event_name="pull_request",
            head_sha=head_sha,
            repository=repository,
            token=token,
            fetch=fetch,
        )
    if decision.reusable:
        still_matches, reason = _pr_identity_still_matches(repository, token, pr_number, head_sha, base_sha)
        if not still_matches:
            return False, reason
        return True, decision.reason
    if equivalence_refusal:
        return False, f"cross-HEAD proof reuse refused (run fresh): {equivalence_refusal}"
    return False, decision.reason


def _read_shadow_bytes(path: Path) -> bytes:
    # Diagnostic paths are still untrusted. Never follow symlinks or read an
    # unbounded file after candidate execution.
    if path.is_symlink() or path.parent.is_symlink() or not path.is_file():
        return b""
    try:
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as handle:
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                return b""
            data = handle.read(8_000_001)
        return data if len(data) <= 8_000_000 else b""
    except OSError:
        return b""


def _shadow_document(data: bytes) -> dict:
    try:
        value = json.loads(data)
        return value if isinstance(value, dict) else {}
    except (ValueError, UnicodeError):
        return {}


def _shadow_runner_directory() -> Path:
    """Mint the diagnostic directory only from the trusted runner root."""
    raw = os.environ.get("RUNNER_TEMP")
    if not raw:
        raise ValueError("trusted RUNNER_TEMP is required")
    root = Path(raw)
    if not root.is_absolute() or ".." in root.parts or root.resolve(strict=True) != root or not root.is_dir():
        raise ValueError("RUNNER_TEMP is not a canonical directory")
    directory = root / "hunter-incremental-shadow"
    if directory.is_symlink():
        raise ValueError("shadow directory is indirect")
    return directory


def prepare_incremental_shadow(
    root: Path,
    trusted_root: Path,
    directory: Path,
    *,
    repository: str,
    pr: int,
    base: str,
    head: str,
    previous: str,
    run_id: int,
    attempt: int,
    token: str,
) -> None:
    """Existing trusted job, read-only preparation; no verdict or reuse output."""
    if receipts.resolve_head_sha(trusted_root) != base or receipts.resolve_head_sha(root) != head:
        raise ValueError("exact checkout binding unavailable")
    # Preparation may create only a fresh directory, never reuse or follow
    # an existing candidate-controlled directory.
    directory.mkdir(mode=0o700, exist_ok=False)
    closure, inputs = impact.incremental_shadow_bundle(root, base, previous, head)
    # These are observed environment identities, not a certificate that an
    # arbitrary unit has no time/network/random/order dependency.
    environment = {
        "platform": platform.platform(),
        "python": platform.python_version(),
        "toolchain": receipts.measured_toolchain(),
        "lane": os.environ.get("HUNTER_SHADOW_LANE", ""),
        "runner_image": os.environ.get("ImageVersion", ""),
        "runner_os": os.environ.get("ImageOS", ""),
        "hash_seed": os.environ.get("PYTHONHASHSEED", ""),
        "worker_capacity": os.cpu_count(),
        "installed_packages": sorted(
            (str(dist.metadata.get("Name", "")), dist.version) for dist in metadata.distributions()
        ),
        "allowlisted_environment": {
            key: os.environ.get(key, "")
            for key in (
                "PYTHONPATH",
                "PYTEST_PLUGINS",
                "PYTEST_DISABLE_PLUGIN_AUTOLOAD",
                "TZ",
                "LANG",
                "LC_ALL",
                "RUNNER_OS",
                "RUNNER_ARCH",
            )
        },
    }
    definition = receipts.definition_identity(trusted_root).removeprefix("sha256:")
    environment_digest = hashlib.sha256(json.dumps(environment, sort_keys=True).encode()).hexdigest()

    def bind(values: dict[str, str]) -> dict[str, str]:
        return {
            unit: hashlib.sha256(
                json.dumps([digest, definition, environment_digest], separators=(",", ":")).encode()
            ).hexdigest()
            for unit, digest in values.items()
        }

    current_inputs, previous_inputs = bind(inputs["current"]), bind(inputs["previous"])
    affected = set(closure["affected_paths"])
    common = any(
        current_inputs[node] == previous_inputs[node] and node.split("::", 1)[0] not in affected
        for node in current_inputs.keys() & previous_inputs.keys()
    )
    source = (
        reuse.find_shadow_source(repository, token, pr, base, previous)
        if closure["linear"] and not closure["full_required"] and common
        else None
    )
    observation = reuse.download_shadow_artifact(repository, token, source) if source else None
    source_data = (
        json.dumps(observation, sort_keys=True, separators=(",", ":"), allow_nan=False).encode() if observation else b""
    )
    if len(source_data) > 8_000_000:
        source_data = b""
    if source_data:
        with (directory / "previous.json").open("xb") as handle:
            handle.write(source_data)
    plan = {
        "repository": repository,
        "pr": pr,
        "base_sha": base,
        "head_sha": head,
        "run_id": run_id,
        "run_attempt": attempt,
        "definition_digest": definition,
        "environment_digest": environment_digest,
        "impact": closure,
        "expected_source": source,
        "current_inputs": current_inputs,
        "previous_inputs": previous_inputs,
        "source_bytes_verified": bool(source_data),
        "source_observation_digest": hashlib.sha256(source_data).hexdigest() if source_data else "",
    }
    data = json.dumps(plan, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    if len(data) > 8_000_000:
        raise ValueError("shadow plan too large")
    with (directory / "plan.json").open("xb") as handle:
        handle.write(data)
    # GitHub captures the output of this step before candidate execution. The
    # finalize step receives the digest independently of the files writable
    # by candidate tests. It is not a trusted full-proof result.
    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as handle:
            handle.write(f"shadow_plan_digest={hashlib.sha256(data).hexdigest()}\n")


def finalize_incremental_shadow(directory: Path, expected_plan_digest: str) -> None:
    plan_data = _read_shadow_bytes(directory / "plan.json")
    if (
        not re.fullmatch(r"[0-9a-f]{64}", expected_plan_digest or "")
        or hashlib.sha256(plan_data).hexdigest() != expected_plan_digest
    ):
        print("[Hunter Incremental Shadow] pre-execution plan binding unavailable; full verdict unchanged")
        return
    plan = _shadow_document(plan_data)
    current = _shadow_document(_read_shadow_bytes(directory / "observation.json"))
    prior_data = _read_shadow_bytes(directory / "previous.json")
    previous = (
        _shadow_document(prior_data)
        if plan.get("source_bytes_verified") is True
        and hashlib.sha256(prior_data).hexdigest() == plan.get("source_observation_digest")
        else None
    )
    if previous is None:
        plan["source_bytes_verified"] = False
    if not plan or not current:
        print("[Hunter Incremental Shadow] observation unavailable; full verdict unchanged")
        return
    report = reuse.compare_shadow_observations(plan, current, previous)
    report["plan_digest"] = expected_plan_digest
    report["receipt_digest"] = receipts.incremental_shadow_receipt_digest(report)
    payload = json.dumps(report, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    if len(payload) > 8_000_000:
        print("[Hunter Incremental Shadow] report exceeds bound; full verdict unchanged")
        return
    with (directory / "shadow.json").open("xb") as handle:
        handle.write(payload)
    print(
        f"[Hunter Incremental Shadow] observed={len(report['units'])}; counterfactual={len(report['would_preserve'])}; escapes={len(report['observed_escapes'])}; actual reuse=0; full verdict unchanged",
        flush=True,
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Decide whether the trusted candidate lane may reuse the hosted exact-head "
            "branch preflight proof instead of re-running the identical full suite."
        )
    )
    parser.add_argument("--pr", type=int)
    parser.add_argument("--repository", required=True)
    parser.add_argument("--head-sha", required=True)
    parser.add_argument(
        "--push",
        action="store_true",
        help="Adjudicate the push lane from trusted default-branch code; the PR is resolved from the exact HEAD.",
    )
    parser.add_argument(
        "--candidate-root",
        type=Path,
        required=True,
        help="The exact candidate checkout the hosted exact-head proof validated.",
    )
    shadow_mode = parser.add_mutually_exclusive_group()
    shadow_mode.add_argument("--shadow-prepare", action="store_true")
    shadow_mode.add_argument("--shadow-finalize", action="store_true")
    parser.add_argument("--base-sha", default="")
    parser.add_argument("--previous-head", default="")
    args = parser.parse_args(argv)

    if args.shadow_prepare or args.shadow_finalize:
        try:
            directory = _shadow_runner_directory()
            trusted_root = Path(__file__).resolve().parents[1]
            candidate_root = trusted_root / "candidate"
            if (
                args.candidate_root not in (Path("candidate"), candidate_root)
                or candidate_root.resolve(strict=True) != candidate_root
                or not candidate_root.is_dir()
            ):
                raise ValueError("shadow candidate checkout is outside the trusted boundary")
            if args.shadow_prepare:
                prepare_incremental_shadow(
                    candidate_root,
                    trusted_root,
                    directory,
                    repository=args.repository,
                    pr=int(args.pr or 0),
                    base=args.base_sha,
                    head=args.head_sha,
                    previous=args.previous_head,
                    run_id=int(os.environ["GITHUB_RUN_ID"]),
                    attempt=int(os.environ["GITHUB_RUN_ATTEMPT"]),
                    token=os.environ.get("GITHUB_TOKEN", ""),
                )
            else:
                finalize_incremental_shadow(directory, os.environ.get("HUNTER_SHADOW_PLAN_DIGEST", ""))
        except (OSError, ValueError, TypeError, KeyError, RuntimeError) as error:
            print(f"[Hunter Incremental Shadow] unavailable ({type(error).__name__}); full verdict unchanged")
        return 0

    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or ""
    try:
        if args.push:
            decision = decide_push(
                args.candidate_root,
                head_sha=args.head_sha,
                repository=args.repository,
                token=token,
            )
            emit(
                decision.reusable,
                decision.reason,
                execution_mode=decision.execution_mode,
                proof_digest=decision.proof_digest,
            )
            return 0
        if not isinstance(args.pr, int) or args.pr <= 0:
            print("[Preflight Reuse Decision] FAIL: --pr must be a positive integer", flush=True)
            return 2
        reusable, reason = decide(
            args.candidate_root,
            head_sha=args.head_sha,
            repository=args.repository,
            pr_number=args.pr,
            token=token,
            wait_seconds=0,
            trusted_definition_root=Path(__file__).resolve().parents[1],
        )
    except Exception as exc:  # noqa: BLE001 - reuse is optional; full gates are the fail-closed path
        reusable, reason = False, f"reuse decision failed ({type(exc).__name__}: {exc})"
        if args.push:
            emit(False, reason, execution_mode=reuse.PROOF_MODE_FULL)
            return 0
    emit(reusable, reason, execution_mode=reuse.PROOF_MODE_REUSE if reusable else reuse.PROOF_MODE_FULL)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
