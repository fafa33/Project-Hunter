"""Trusted Candidate Orchestrator Replay Harness.

Resolves the trust-boundary bootstrap deadlock: ``hunter_review_orchestrator.py``,
``hunter_reviewer_collector.py`` and ``hunter_governance_review_v2.py`` execute
only from the trusted default branch, by deliberate design, so a candidate PR
that changes this controller logic can never exercise its own change from its
own live CI. This harness replays the candidate's controller modules against
fixed, offline, deterministic scenario fixtures inside two jobs (``run`` then
``verify-digests``) that never hold a write permission, a secret, or a
status-publishing token -- see
``.github/workflows/hunter-trusted-orchestrator-replay-validate.yml``, which is
deliberately triggered by ``pull_request``, never ``pull_request_target``, so
there is nothing for the untrusted candidate code both jobs execute (inside a
further credential-blanked, process-isolated subprocess) to escalate. A
separate, privileged workflow --
``.github/workflows/hunter-trusted-orchestrator-replay-publish.yml``, triggered
by ``workflow_run`` and always resolved from the default branch -- never
checks out candidate content at all: it re-derives every other trusted-side
digest itself and publishes a status (``validate``), taking the candidate
module digest result from the unprivileged ``verify-digests`` job rather than
trusting either job's own account of what it did.

What a green replay proves, and what it does not
-------------------------------------------------
PROVEN by a passing replay:
  * The candidate's ``independent_review_opportunity_seconds`` is derived from,
    and covers, its own real reviewer-pool configuration (scenario A).
  * The candidate's ``ensure_collector`` dispatches an exact-head collector at
    most once under a modeled read-your-write-stale reconcile race, and
    recovers cleanly once the read catches up (scenario B).
  * The candidate's real WAITING_FOR_REVIEWER -> pending classification path,
    end to end from ``pending_review_authority_state`` through
    ``review_orchestration_state``, resolves correctly for absent, in-progress
    and malformed cycle evidence (scenario G).

NOT proven, and never claimed, by a passing replay:
  * Real GitHub API latency or propagation delay.
  * Real reviewer-provider (Codex/Copilot/Gemini/Groq) response latency or
    availability.
  * Real webhook delivery timing.
  * Anything about behavior outside the three fixed scenarios above.
These remain live, post-merge canary evidence: only a real merged head,
observed running the real workflows against real GitHub state, can establish
them. This harness never publishes, and no production authority resolver
(Merge Readiness, Governance Review, candidate admission) may ever consult,
a claim that replay success is equivalent to that live evidence.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import runpy
import subprocess
import sys
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
WORKER_PATH = ROOT / "scripts" / "hunter_trusted_orchestrator_replay_worker.py"
DEFINITION_PATH = ROOT / "scripts" / "hunter_trusted_orchestrator_replay_definition.json"
#: Every file whose content the privileged publish workflow must be able to
#: independently re-derive `trusted_harness_definition_digest` from -- by
#: fetching each one's raw bytes as inert data via the read-only GitHub
#: Contents API, never by checking out or executing repository code (see
#: hunter-trusted-orchestrator-replay-publish.yml). The scenario invariants
#: and fixture live in DEFINITION_PATH specifically so that publisher can
#: obtain their actual values the same inert way, instead of duplicating
#: them as a second, hand-maintained literal copy inside the workflow file.
TRUSTED_DEFINITION_FILES: tuple[str, ...] = (
    "scripts/hunter_trusted_orchestrator_replay.py",
    "scripts/hunter_trusted_orchestrator_replay_worker.py",
    "scripts/hunter_trusted_orchestrator_replay_definition.json",
)

_DEFINITION: dict[str, Any] = json.loads(DEFINITION_PATH.read_text(encoding="utf-8"))
RECEIPT_SCHEMA = _DEFINITION["schema"]
SCENARIO_SET_ID = _DEFINITION["scenario_set_id"]
REQUIRED_SCENARIO_IDS: tuple[str, ...] = tuple(_DEFINITION["required_scenario_ids"])
SCENARIO_INVARIANTS: dict[str, str] = _DEFINITION["scenario_invariants"]
#: Fixed, deterministic, offline scenario input. Part of the trusted
#: definition: a candidate cannot supply its own fixture, and no field here
#: depends on wall-clock time, network state, or repository content outside
#: what each scenario explicitly reads from the candidate checkout.
FIXTURE: dict[str, Any] = _DEFINITION["fixture"]
#: Sanity bound on one scenario's own wall-clock duration. Generous: this
#: guards against a receipt claiming instantaneous or reversed timing, not
#: against ordinary CI variance.
MAX_SCENARIO_SECONDS = _DEFINITION["max_scenario_seconds"]
# The worker permits one full startup window and a fresh execution window
# after the trusted started sentinel, then up to 10 seconds of child cleanup.
# Keep the outer subprocess budget strictly larger so its supervisor cannot
# preempt the worker's structured timeout result.
WORKER_STARTUP_TIMEOUT_SECONDS = 60
WORKER_EXECUTION_TIMEOUT_SECONDS = 60
WORKER_CLEANUP_TIMEOUT_SECONDS = 10
WORKER_SUPERVISOR_MARGIN_SECONDS = 10
WORKER_TIMEOUT_SECONDS = (
    WORKER_STARTUP_TIMEOUT_SECONDS
    + WORKER_EXECUTION_TIMEOUT_SECONDS
    + WORKER_CLEANUP_TIMEOUT_SECONDS
    + WORKER_SUPERVISOR_MARGIN_SECONDS
)


def _digest(payload: Any) -> str:
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def trusted_harness_definition_digest() -> str:
    payload = {relative: (ROOT / relative).read_text(encoding="utf-8") for relative in TRUSTED_DEFINITION_FILES}
    return _digest(payload)


def scenario_set_digest() -> str:
    return _digest({"scenario_set_id": SCENARIO_SET_ID, "invariants": SCENARIO_INVARIANTS})


def fixture_digest() -> str:
    return _digest(FIXTURE)


def _trusted_harness_sha() -> str:
    result = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout.strip()


#: The only variables candidate code is given: enough to run the interpreter, nothing the runner injects
#: (``ACTIONS_*`` tokens, ``GITHUB_*`` context, secrets). Anything not listed here is dropped.
WORKER_ENV_ALLOWLIST = ("PATH", "LANG", "LC_ALL", "LD_LIBRARY_PATH", "PYTHONHASHSEED", "TZ")


def _isolated_env() -> dict[str, str]:
    env = {name: os.environ[name] for name in WORKER_ENV_ALLOWLIST if name in os.environ}
    env["HOME"] = "/tmp"  # NOSONAR S108 - the worker's HOME is the sandbox's private tmpfs, never the runner's
    env["GITHUB_TOKEN"] = ""
    env["GH_TOKEN"] = ""
    return env


def _reject_unsafe_relative(relative: str, *, label: str) -> Path:
    """First line of defense for every externally supplied path argument on
    this CLI (candidate root, receipt, digest-check, fixture, output paths):
    reject an absolute path or any literal '..' traversal component before
    any filesystem access happens at all.
    """

    relative_path = Path(relative)
    if relative_path.is_absolute():
        raise ValueError(f"{label} {relative!r} must be a relative path, not absolute")
    if ".." in relative_path.parts:
        raise ValueError(f"{label} {relative!r} must not contain '..' traversal")
    if not relative_path.parts:
        raise ValueError(f"{label} must be a non-empty relative path")
    return relative_path


#: A candidate_sha is an *identifier* (bound to trusted event fields via
#: ``validate_receipt_trusted_fields``), never a filesystem path. GitHub's own
#: ``pull_request.head.sha`` / ``workflow_run.head_sha`` are always exactly
#: this shape; anything else is rejected before it enters trusted execution
#: or the published receipt, rather than trusted to stay inert just because
#: nothing downstream currently happens to build a path from it.
CANDIDATE_SHA_PATTERN = re.compile(r"^[0-9a-fA-F]{40}$")


def validate_candidate_sha(raw: str, *, label: str = "--candidate-sha") -> str:
    if not CANDIDATE_SHA_PATTERN.fullmatch(raw):
        raise ValueError(f"{label} {raw!r} must be exactly 40 hexadecimal characters (a git commit SHA), not a path")
    return raw


#: A GitHub pull request number is a small, positive, per-repository sequential
#: integer. This ceiling is generous headroom, not a real domain limit -- it
#: exists only to fail closed on a value that could not plausibly be one
#: (e.g. a stray timestamp or an unrelated large integer), the same way
#: validate_candidate_sha fails closed on a value that could not plausibly be
#: a git commit SHA.
MIN_PR_NUMBER = 1
MAX_PR_NUMBER = 10_000_000


def _validate_pr_number(raw: int, *, label: str = "--pr") -> int:
    if not (MIN_PR_NUMBER <= raw <= MAX_PR_NUMBER):
        raise ValueError(f"{label} {raw!r} must be between {MIN_PR_NUMBER} and {MAX_PR_NUMBER}")
    return raw


@dataclass(frozen=True)
class TrustedReplayIdentity:
    """A validated, normalized identity for one replay run.

    Constructed exactly once, at CLI ingress, from validated primitives --
    never carried forward as the raw ``argparse.Namespace`` values a caller
    supplied. Every downstream use (``build_receipt``, the persisted receipt,
    trusted-field comparison) reads from this object, so there is no
    execution path in which an unvalidated ``args.pr``/``args.candidate_sha``
    reaches trusted execution or the filesystem-writing sink.
    """

    pr_number: int
    candidate_sha: str


def parse_trusted_replay_identity(*, raw_pr: int, raw_candidate_sha: str) -> TrustedReplayIdentity:
    return TrustedReplayIdentity(
        pr_number=_validate_pr_number(raw_pr),
        candidate_sha=validate_candidate_sha(raw_candidate_sha),
    )


def resolve_workspace_root(raw: str | None) -> Path:
    """The one trusted root every other path argument is confined under.

    Defaults to the current working directory, which in the hosted workflow
    is always the fixed ``$GITHUB_WORKSPACE`` the job's own trusted checkout
    steps populated -- never a location a candidate PR controls.
    """

    root = Path(raw) if raw else Path.cwd()
    resolved = root.resolve(strict=True)
    if not resolved.is_dir():
        raise ValueError(f"--workspace-root {raw!r} does not resolve to a directory")
    return resolved


def resolve_confined_existing(workspace_root: Path, relative: str, *, must_be_dir: bool, label: str) -> Path:
    """Resolve an existing file/directory named `relative` under the trusted
    `workspace_root`, failing closed on any escape attempt. Confinement is
    checked against the fully symlink-resolved path, so a `relative` name
    that is itself a symlink pointing outside the workspace root is rejected
    exactly like a literal '../' traversal would be -- resolving through
    symlinks and then re-checking containment is what actually closes that
    gap; checking the unresolved path alone would not.
    """

    relative_path = _reject_unsafe_relative(relative, label=label)
    resolved = (workspace_root / relative_path).resolve(strict=True)
    try:
        resolved.relative_to(workspace_root)
    except ValueError:
        raise ValueError(f"{label} {relative!r} resolves outside the trusted workspace root {workspace_root}") from None
    if must_be_dir and not resolved.is_dir():
        raise ValueError(f"{label} {relative!r} does not resolve to a directory")
    if not must_be_dir and not resolved.is_file():
        raise ValueError(f"{label} {relative!r} does not resolve to a file")
    return resolved


def resolve_confined_output(workspace_root: Path, relative: str, *, label: str) -> Path:
    """Resolve a not-yet-existing output path named `relative` under the
    trusted `workspace_root`. The file itself need not exist yet, but its
    parent directory must already exist inside the workspace root and must
    not itself be a symlink escaping it.
    """

    relative_path = _reject_unsafe_relative(relative, label=label)
    candidate = workspace_root / relative_path
    resolved_parent = candidate.parent.resolve(strict=True)
    try:
        resolved_parent.relative_to(workspace_root)
    except ValueError:
        raise ValueError(f"{label} {relative!r} resolves outside the trusted workspace root {workspace_root}") from None
    return resolved_parent / candidate.name


def resolve_candidate_root(workspace_root: Path, raw: str) -> Path:
    """Resolve and confine the --candidate-root argument to the trusted
    workspace root before it reaches any subprocess argv or file read.
    """

    return resolve_confined_existing(workspace_root, raw, must_be_dir=True, label="--candidate-root")


# Mount point of the sandbox's own tmpfs. It lives in bwrap's private mount namespace, so it is never the host's
# /tmp: nothing written there can reach the host or the trusted workspace.
SANDBOX_TMP = "/tmp"  # NOSONAR S108 - private tmpfs in the sandbox mount namespace, reviewed safe


def _network_isolated_worker_command(worker_args: list[str]) -> list[str]:
    """Fail closed when hosted replay requires an OS-enforced network namespace.

    The binary path is fixed, not resolved through candidate-controlled PATH.
    Bubblewrap creates the namespace before Python can import candidate code.
    """
    if os.environ.get("HUNTER_REPLAY_REQUIRE_NETNS") != "1":
        return worker_args
    sandbox = Path("/usr/bin/bwrap")
    if not sandbox.is_file() or not os.access(sandbox, os.X_OK):
        raise RuntimeError("trusted replay requires executable /usr/bin/bwrap")
    return [
        str(sandbox),
        "--die-with-parent",
        "--unshare-net",
        "--unshare-pid",
        "--unshare-ipc",
        "--unshare-uts",
        "--new-session",
        "--cap-drop",
        "ALL",
        "--ro-bind",
        "/",
        "/",
        "--dev",
        "/dev",
        "--proc",
        "/proc",
        # Mask the host's /run (and /var/run, which resolves to it) so the candidate cannot reach host Unix
        # sockets such as the Docker or agent sockets; --unshare-net does not block filesystem sockets.
        "--tmpfs",
        "/run",
        "--tmpfs",
        SANDBOX_TMP,
        "--",
        *worker_args,
    ]


def _run_scenario(
    scenario_id: str, candidate_root: Path, fixture_path: Path, *, workspace_root: Path
) -> dict[str, Any]:
    if scenario_id not in REQUIRED_SCENARIO_IDS:
        raise ValueError(f"scenario_id {scenario_id!r} is not one of the canonical {REQUIRED_SCENARIO_IDS}")
    # The workspace is writable inside the sandbox, so a previous scenario's candidate code could have rewritten
    # the fixture. Restore the canonical bytes (replacing any file or symlink) before every worker launch.
    fixture_path.unlink(missing_ok=True)
    fixture_path.write_text(json.dumps(FIXTURE, sort_keys=True), encoding="utf-8")
    started = datetime.now(UTC)
    process = subprocess.run(
        _network_isolated_worker_command(
            [
                sys.executable,
                str(WORKER_PATH),
                "--workspace-root",
                str(workspace_root),
                "--candidate-root",
                str(candidate_root.relative_to(workspace_root)),
                "--scenario",
                scenario_id,
                "--fixture",
                str(fixture_path.relative_to(workspace_root)),
            ]
        ),
        cwd=str(ROOT),
        env=_isolated_env(),
        capture_output=True,
        text=True,
        timeout=WORKER_TIMEOUT_SECONDS,
    )
    finished = datetime.now(UTC)
    lines = [line for line in process.stdout.splitlines() if line.strip()]
    if process.returncode != 0 or not lines:
        return {
            "scenario_id": scenario_id,
            "invariant": SCENARIO_INVARIANTS[scenario_id],
            "outcome": "fail",
            "measurements": {},
            "error": f"worker exited {process.returncode}: {process.stderr.strip()[-2000:]}",
            "candidate_module_digest": "",
            "started_at": started.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
            "finished_at": finished.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
        }
    payload = json.loads(lines[-1])
    payload["invariant"] = SCENARIO_INVARIANTS[scenario_id]
    payload["started_at"] = started.strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    payload["finished_at"] = finished.strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    return payload


def build_receipt(*, candidate_root: Path, pr_number: int, candidate_sha: str, workspace_root: Path) -> dict[str, Any]:
    fixture_path = candidate_root.parent / ".hunter-orchestrator-replay-fixture.json"
    fixture_path.write_text(json.dumps(FIXTURE, sort_keys=True), encoding="utf-8")
    try:
        scenario_results = [
            _run_scenario(sid, candidate_root, fixture_path, workspace_root=workspace_root)
            for sid in REQUIRED_SCENARIO_IDS
        ]
    finally:
        fixture_path.unlink(missing_ok=True)

    overall = "pass" if all(result["outcome"] == "pass" for result in scenario_results) else "fail"
    return {
        "schema": RECEIPT_SCHEMA,
        "candidate_pr": pr_number,
        "candidate_sha": candidate_sha,
        "trusted_harness_sha": _trusted_harness_sha(),
        "trusted_harness_definition_digest": trusted_harness_definition_digest(),
        "scenario_set_id": SCENARIO_SET_ID,
        "scenario_set_digest": scenario_set_digest(),
        "input_fixture_digest": fixture_digest(),
        "scenario_results": scenario_results,
        "overall_result": overall,
    }


def _parse_timestamp(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=UTC)
    except ValueError:
        return None


def _index_scenario_results(results: list[Any]) -> dict[str, dict[str, Any]]:
    by_id: dict[str, dict[str, Any]] = {}
    for entry in results:
        if isinstance(entry, dict) and isinstance(entry.get("scenario_id"), str):
            by_id[entry["scenario_id"]] = entry
    return by_id


def _scenario_result_errors(results: list[Any]) -> list[str]:
    """Reject malformed or duplicate scenario entries before any lookup.

    ``_index_scenario_results`` collapses entries by last-write-wins, so a
    candidate-controlled receipt carrying an earlier failing or malformed result
    behind a later passing duplicate of the same ``scenario_id`` would satisfy a
    set-membership check while hiding the real result. Every entry must be a
    well-formed object with a unique, non-empty string ``scenario_id``, and the
    number of results must equal the canonical scenario count -- no duplicate,
    substitution, omission or malformed entry.
    """

    errors: list[str] = []
    if len(results) != len(REQUIRED_SCENARIO_IDS):
        errors.append(
            f"receipt scenario_results must contain exactly {len(REQUIRED_SCENARIO_IDS)} entries "
            f"(one per required scenario), found {len(results)}"
        )
    seen: set[str] = set()
    for index, entry in enumerate(results):
        if not isinstance(entry, dict):
            errors.append(f"receipt scenario_results[{index}] is not a JSON object")
            continue
        scenario_id = entry.get("scenario_id")
        if not isinstance(scenario_id, str) or not scenario_id:
            errors.append(f"receipt scenario_results[{index}] has a missing or non-string scenario_id")
            continue
        if scenario_id in seen:
            errors.append(f"receipt scenario_results contains a duplicate scenario_id {scenario_id!r}")
            continue
        seen.add(scenario_id)
    return errors


def verify_candidate_module_digests(receipt: Any, candidate_root: Path) -> list[str]:
    """The one part of receipt validation that needs candidate file access.

    Independently recomputes each scenario's ``candidate_module_digest`` from
    this call's own candidate checkout -- never trusting the receipt's claim.
    Kept as its own function (and, in the hosted workflow, its own job with no
    write permission) so that the job which publishes a status never also
    needs to check out untrusted candidate content.
    """

    if not isinstance(receipt, dict):
        return ["receipt is not a JSON object"]
    results = receipt.get("scenario_results")
    if not isinstance(results, list):
        return ["receipt scenario_results must be a list"]
    by_id = _index_scenario_results(results)

    errors = _scenario_result_errors(results)

    import hunter_trusted_orchestrator_replay_worker as worker

    for scenario_id in REQUIRED_SCENARIO_IDS:
        entry = by_id.get(scenario_id)
        if entry is None:
            continue
        try:
            expected_module_digest = worker.candidate_module_digest(candidate_root, scenario_id)
        except OSError as exc:
            errors.append(f"scenario {scenario_id} candidate module files could not be read for verification: {exc}")
            continue
        if entry.get("candidate_module_digest") != expected_module_digest:
            errors.append(
                f"scenario {scenario_id} candidate_module_digest does not match this job's own "
                "independent recomputation from the candidate checkout"
            )
    return errors


def validate_receipt_trusted_fields(
    receipt: Any,
    *,
    pr_number: int,
    candidate_sha: str,
) -> list[str]:
    """Fail-closed validation of everything checkable without candidate
    checkout access. Every trusted quantity is recomputed here, never trusted
    from the receipt's own account of it; every candidate-controlled quantity
    (paths, filenames, scenario definitions, expected results, status context
    names) is likewise never taken from the receipt. Candidate module digests
    are verified separately by ``verify_candidate_module_digests``.
    """

    errors: list[str] = []
    if not isinstance(receipt, dict):
        return ["receipt is not a JSON object"]

    # 1. schema
    if receipt.get("schema") != RECEIPT_SCHEMA:
        errors.append(f"receipt schema {receipt.get('schema')!r} != {RECEIPT_SCHEMA!r}")
    # 2. candidate_pr bound to the trusted event's own PR number, never the receipt's say-so alone
    if receipt.get("candidate_pr") != pr_number:
        errors.append(f"receipt candidate_pr {receipt.get('candidate_pr')!r} != trusted PR #{pr_number}")
    # 3. candidate_sha bound to the trusted event's own head sha
    if receipt.get("candidate_sha") != candidate_sha:
        errors.append(f"receipt candidate_sha {receipt.get('candidate_sha')!r} != trusted head {candidate_sha!r}")
    # 4. trusted_harness_sha must equal this job's own trusted checkout HEAD
    try:
        expected_harness_sha = _trusted_harness_sha()
    except Exception as exc:  # noqa: BLE001
        return errors + [f"trusted harness SHA could not be resolved: {exc}"]
    if receipt.get("trusted_harness_sha") != expected_harness_sha:
        errors.append(
            f"receipt trusted_harness_sha {receipt.get('trusted_harness_sha')!r} != "
            f"this job's own trusted checkout {expected_harness_sha!r}"
        )
    # 5. trusted_harness_definition_digest recomputed from this job's own trusted files
    expected_definition_digest = trusted_harness_definition_digest()
    if receipt.get("trusted_harness_definition_digest") != expected_definition_digest:
        errors.append("receipt trusted_harness_definition_digest does not match the trusted harness definition")
    # 6. scenario_set_digest recomputed from the trusted canonical invariants, never from the receipt
    expected_scenario_digest = scenario_set_digest()
    if receipt.get("scenario_set_digest") != expected_scenario_digest:
        errors.append("receipt scenario_set_digest does not match the trusted canonical scenario definitions")
    # 7. input_fixture_digest recomputed from the trusted fixed fixture
    expected_fixture_digest = fixture_digest()
    if receipt.get("input_fixture_digest") != expected_fixture_digest:
        errors.append("receipt input_fixture_digest does not match the trusted fixed fixture")

    results = receipt.get("scenario_results")
    if not isinstance(results, list):
        return errors + ["receipt scenario_results must be a list"]

    by_id = _index_scenario_results(results)
    # 8. every entry well-formed, and exactly the required scenario ids with no
    # duplicate, substitution or omission (count must equal the canonical count)
    errors.extend(_scenario_result_errors(results))
    if set(by_id) != set(REQUIRED_SCENARIO_IDS):
        errors.append(
            f"receipt scenario_results must cover exactly {sorted(REQUIRED_SCENARIO_IDS)}, found {sorted(by_id)}"
        )

    for scenario_id in REQUIRED_SCENARIO_IDS:
        entry = by_id.get(scenario_id)
        if entry is None:
            continue
        # 9. invariant text must match the trusted canonical wording verbatim
        if entry.get("invariant") != SCENARIO_INVARIANTS[scenario_id]:
            errors.append(f"scenario {scenario_id} invariant text does not match the trusted canonical invariant")
        # 10. outcome must actually be pass
        if entry.get("outcome") != "pass":
            errors.append(f"scenario {scenario_id} outcome is {entry.get('outcome')!r}, not 'pass'")
        # 11. timestamps must be present, parseable, non-reversed and boundedly short
        started = _parse_timestamp(entry.get("started_at"))
        finished = _parse_timestamp(entry.get("finished_at"))
        if started is None or finished is None:
            errors.append(f"scenario {scenario_id} timestamps are missing or unparseable")
        elif finished < started:
            errors.append(f"scenario {scenario_id} finished_at precedes started_at")
        elif (finished - started).total_seconds() > MAX_SCENARIO_SECONDS:
            errors.append(f"scenario {scenario_id} duration exceeds the {MAX_SCENARIO_SECONDS}s sanity ceiling")

    # 12. overall_result must be internally consistent with the individual scenario outcomes
    all_pass = bool(by_id) and all(by_id.get(sid, {}).get("outcome") == "pass" for sid in REQUIRED_SCENARIO_IDS)
    expected_overall = "pass" if all_pass else "fail"
    if receipt.get("overall_result") != expected_overall:
        errors.append(
            f"receipt overall_result {receipt.get('overall_result')!r} is inconsistent with its own "
            f"scenario outcomes (expected {expected_overall!r})"
        )

    return errors


def validate_receipt(
    receipt: Any,
    *,
    candidate_root: Path,
    pr_number: int,
    candidate_sha: str,
) -> list[str]:
    """Combines trusted-fields validation with candidate module digest
    verification in one call, for a caller that has both trusted and
    candidate access in the same process (direct callers, tests). The hosted
    workflow instead runs these two checks in separate jobs with different
    privilege levels -- see ``verify_candidate_module_digests``'s docstring.
    """

    errors = validate_receipt_trusted_fields(receipt, pr_number=pr_number, candidate_sha=candidate_sha)
    if isinstance(receipt, dict):
        errors = errors + verify_candidate_module_digests(receipt, candidate_root)
    return errors


def _cmd_run(args: argparse.Namespace) -> int:
    # Constructed once, from validated primitives, before anything else
    # runs: build_receipt and the persisted receipt below read only this
    # normalized identity, never the raw CLI-supplied fields it came from
    # (see TrustedReplayIdentity's docstring).
    identity = parse_trusted_replay_identity(raw_pr=args.pr, raw_candidate_sha=args.candidate_sha)
    workspace_root = resolve_workspace_root(args.workspace_root)
    candidate_root = resolve_candidate_root(workspace_root, args.candidate_root)
    out_path = resolve_confined_output(workspace_root, args.out, label="--out")
    receipt = build_receipt(
        candidate_root=candidate_root,
        pr_number=identity.pr_number,
        candidate_sha=identity.candidate_sha,
        workspace_root=workspace_root,
    )
    out_path.write_text(json.dumps(receipt, indent=2, sort_keys=True), encoding="utf-8")
    print(f"wrote replay receipt to {out_path}: overall_result={receipt['overall_result']}")
    return 0 if receipt["overall_result"] == "pass" else 1


def _cmd_verify_digests(args: argparse.Namespace) -> int:
    """Runs in the unprivileged, candidate-touching job: recomputes each
    scenario's candidate_module_digest and writes the result for the
    status-publishing job to consume, without ever giving that job candidate
    access itself."""

    try:
        workspace_root = resolve_workspace_root(args.workspace_root)
        out_path = resolve_confined_output(workspace_root, args.out, label="--out")
    except (OSError, ValueError) as exc:
        print(f"DIGEST VERIFICATION FAILED: workspace/output path is invalid: {exc}", file=sys.stderr)
        return 1
    try:
        receipt_path = resolve_confined_existing(workspace_root, args.receipt, must_be_dir=False, label="--receipt")
        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        out_path.write_text(
            json.dumps({"errors": [f"replay receipt is unreadable, invalid, or malformed: {exc}"]}), encoding="utf-8"
        )
        return 1
    try:
        candidate_root = resolve_candidate_root(workspace_root, args.candidate_root)
    except (OSError, ValueError) as exc:
        out_path.write_text(json.dumps({"errors": [f"candidate root is invalid: {exc}"]}), encoding="utf-8")
        return 1
    errors = verify_candidate_module_digests(receipt, candidate_root)
    out_path.write_text(json.dumps({"errors": errors}, indent=2), encoding="utf-8")
    if errors:
        for error in errors:
            print(f"DIGEST VERIFICATION FAILED: {error}", file=sys.stderr)
        return 1
    print("DIGEST VERIFICATION PASSED")
    return 0


def _cmd_validate(args: argparse.Namespace) -> int:
    """Runs in the status-publishing job, which never checks out candidate
    content: it validates every trusted field itself and takes the candidate
    module digest result from ``verify-digests`` (a separate, unprivileged
    job), rather than trusting either the receipt or a self-report."""

    try:
        # Same normalized-identity construction as _cmd_run: everything below
        # reads this identity, never the raw CLI-supplied fields directly.
        identity = parse_trusted_replay_identity(raw_pr=args.pr, raw_candidate_sha=args.candidate_sha)
    except ValueError as exc:
        print(f"REPLAY VALIDATION FAILED: {exc}", file=sys.stderr)
        return 1
    try:
        workspace_root = resolve_workspace_root(args.workspace_root)
    except (OSError, ValueError) as exc:
        print(f"REPLAY VALIDATION FAILED: workspace root is invalid: {exc}", file=sys.stderr)
        return 1
    try:
        receipt_path = resolve_confined_existing(workspace_root, args.receipt, must_be_dir=False, label="--receipt")
        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"replay receipt is unreadable, invalid, or malformed: {exc}", file=sys.stderr)
        return 1
    errors = validate_receipt_trusted_fields(
        receipt, pr_number=identity.pr_number, candidate_sha=identity.candidate_sha
    )

    try:
        digest_check_path = resolve_confined_existing(
            workspace_root, args.digest_check, must_be_dir=False, label="--digest-check"
        )
        digest_check = json.loads(digest_check_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        errors.append(f"candidate module digest verification result is unreadable, invalid, or malformed: {exc}")
        digest_check = None
    if digest_check is not None:
        digest_errors = digest_check.get("errors") if isinstance(digest_check, dict) else None
        if not isinstance(digest_errors, list):
            errors.append("candidate module digest verification result is malformed")
        else:
            errors.extend(str(error) for error in digest_errors)

    if errors:
        for error in errors:
            print(f"REPLAY VALIDATION FAILED: {error}", file=sys.stderr)
        return 1
    print("REPLAY VALIDATION PASSED")
    return 0


def replay_scope_required(
    base_root: Path, candidate_root: Path, base: str, head: str, *, on_demand: bool = False
) -> bool:
    """Only a complete, known disjoint diff may omit advisory Replay.

    The worker binds the entire candidate scripts tree, not just its three
    entry modules. The protected policy and DFF-040 are lower bounds; reuse
    the existing engineering dependency graph for indirect consumers.
    """
    if on_demand or not re.fullmatch(r"[0-9a-f]{40}", base) or not re.fullmatch(r"[0-9a-f]{40}", head):
        return True
    try:
        # Fixed commands and exact object names; neither candidate configuration
        # nor replacement refs are allowed to redefine the comparison.
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        env["GIT_NO_REPLACE_OBJECTS"] = "1"

        def exact_clean(root: Path, sha: str) -> str | None:
            revision = subprocess.check_output(("git", "rev-parse", "HEAD"), cwd=root, env=env)
            tracked_delta = subprocess.check_output(
                ("git", "status", "--porcelain=v1", "--untracked-files=no"), cwd=root, env=env
            )
            observed = revision.strip().decode("ascii")
            if tracked_delta or not re.fullmatch(r"[0-9a-f]{40}", observed) or observed != sha:
                return None
            return observed

        # CLI revisions are expectations only. Git receives the actual
        # canonical object IDs read from the two exact, clean checkouts.
        observed_base = exact_clean(base_root, base)
        observed_head = exact_clean(candidate_root, head)
        if observed_base is None or observed_head is None:
            return True
        ancestor = subprocess.check_output(
            ("git", "merge-base", "--end-of-options", observed_base, observed_head), cwd=candidate_root, env=env
        )
        if ancestor.strip().decode("ascii") != observed_base:
            return True
        raw = subprocess.check_output(
            (
                "git",
                "diff",
                "--raw",
                "--no-ext-diff",
                "--no-textconv",
                "--no-renames",
                "--abbrev=40",
                "-z",
                "--end-of-options",
                observed_base,
                observed_head,
                "--",
            ),
            cwd=candidate_root,
            env=env,
        )
        fields = raw.split(b"\0")
        if not raw or fields[-1] != b"" or len(fields) % 2 != 1:
            return True
        changed = []
        for meta, name in zip(fields[0:-1:2], fields[1:-1:2], strict=True):
            if not re.fullmatch(rb":100644 100644 [0-9a-f]{40} [0-9a-f]{40} M", meta):
                return True  # additions, deletions, renames, type/mode changes
            path = name.decode("utf-8")
            if not path or Path(path).as_posix() != path or Path(path).is_absolute() or ".." in Path(path).parts:
                return True
            changed.append(path)
        # All scripts are part of the existing candidate digest. Workflows,
        # configuration, and unknown non-Python data can influence execution.
        if any(not path.startswith(("src/", "tests/")) or not path.endswith(".py") for path in changed):
            return True
        from hunter_validation_receipt import is_definition_path

        if any(is_definition_path(path) for path in changed):
            return True
        registry = json.loads((base_root / "docs/DEFECT_REGISTRY.json").read_text(encoding="utf-8"))
        family = next(f for f in registry["families"] if f["id"] == "DFF-040")
        policy = json.loads((base_root / "docs/CODE_WRITE_POLICY.json").read_text(encoding="utf-8"))
        scopes = family["applicability"]["changed_paths"]
        roots = policy["connector_write_ingress"]["root_of_trust_paths"]
        if not isinstance(scopes, list) or not scopes or not isinstance(roots, list) or not roots:
            return True
        seeds = (*scopes, *roots)
        if not seeds or not all(isinstance(s, str) and s for s in seeds):
            return True
        # The imported package initializer pulls in optional product dependencies.
        # Load the same stdlib-only authority from the fixed trusted checkout,
        # without importing the candidate or installing any additional package.
        authority = runpy.run_path(str(ROOT / "src/hunter/evidence_intelligence/engineering_context_authority.py"))
        graph = authority["dependency_impact"](base_root, changed)
        if graph.full_required or not exact_clean(base_root, base) or not exact_clean(candidate_root, head):
            return True
        affected = set(graph.affected_paths)
        from hunter.task_scope import path_matches_scope_entry

        return any(
            path.startswith(("scripts/", ".github/", ".githooks/"))
            or is_definition_path(path)
            or any(path_matches_scope_entry(path, seed) for seed in seeds)
            for path in affected
        )
    except (OSError, ValueError, KeyError, TypeError, StopIteration, ImportError, subprocess.SubprocessError):
        return True


def _cmd_scope(args: argparse.Namespace) -> int:
    required = replay_scope_required(
        ROOT, ROOT / "candidate", args.base_sha, args.candidate_sha, on_demand=args.on_demand
    )
    print("full" if required else "unrelated")
    return 0


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(description="Trusted candidate orchestrator replay harness")
    sub = result.add_subparsers(dest="command", required=True)

    scope = sub.add_parser("scope")
    scope.add_argument("--base-sha", required=True)
    scope.add_argument("--candidate-sha", required=True)
    scope.add_argument("--on-demand", action="store_true")

    run = sub.add_parser("run")
    run.add_argument("--workspace-root")
    run.add_argument("--candidate-root", required=True)
    run.add_argument("--pr", type=int, required=True)
    run.add_argument("--candidate-sha", required=True)
    run.add_argument("--out", required=True)

    verify_digests = sub.add_parser("verify-digests")
    verify_digests.add_argument("--workspace-root")
    verify_digests.add_argument("--receipt", required=True)
    verify_digests.add_argument("--candidate-root", required=True)
    verify_digests.add_argument("--out", required=True)

    validate = sub.add_parser("validate")
    validate.add_argument("--workspace-root")
    validate.add_argument("--receipt", required=True)
    validate.add_argument("--digest-check", required=True)
    validate.add_argument("--pr", type=int, required=True)
    validate.add_argument("--candidate-sha", required=True)

    return result


def main() -> int:
    args = parser().parse_args()
    if args.command == "scope":
        return _cmd_scope(args)
    if args.command == "run":
        return _cmd_run(args)
    if args.command == "verify-digests":
        return _cmd_verify_digests(args)
    return _cmd_validate(args)


if __name__ == "__main__":
    raise SystemExit(main())
