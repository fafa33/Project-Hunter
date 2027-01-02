"""GitHub-native Issue-agent lifecycle entry point: one subcommand per workflow job (ADR 0037 D1, S5).

Every subcommand loads the repository-pinned trust roots from the ``control_sha`` checkout **first**. While
they are unprovisioned (the S5 state) every job fails closed with ``MISSING_CONFIGURATION`` before it reads a
secret, the ledger or the network, so a label can never execute anything until the owner provisions S6.

Secrets reach a job only through step-scoped environment variables of its own trust domain and are never
accepted from argv. Public trust material (keys, anchor pin, writer) is never taken from the environment:
it is read from the pinned file and exported to the variables the existing constructors read.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import io
import json
import os
import re
import secrets
import sqlite3
import subprocess
import sys
import tempfile
import time
import zipfile
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey

from hunter.automation import issue_agent_authorize as authorize
from hunter.automation import issue_agent_control as control
from hunter.automation import issue_agent_fallback_policy as fallback_policy
from hunter.automation import issue_agent_knowledge as knowledge
from hunter.automation import issue_agent_remediation as remediation
from hunter.automation import issue_agent_roles as roles
from hunter.automation import issue_agent_state as state
from hunter.evidence_intelligence.smart_prompt_routing import (
    PromptTaskAuthorityError,
    VerifiedRuntimeCapacity,
    runtime_invocation_digest,
)

# Non-secret model-neutral evidence from the existing trusted runtime bootstrap.
# Only the repository-pinned existing authorization issuer may attest it.
RUNTIME_CAPACITY_EVIDENCE_ENV = "HUNTER_ISSUE_AGENT_RUNTIME_CAPACITY_EVIDENCE"
RUNTIME_CAPACITY_DOMAIN = b"hunter-issue-agent-runtime-capacity-v1:"
RUNTIME_NATIVE_CAPACITY_DOMAIN = b"hunter-issue-agent-runtime-capacity-v2:"
STATE_SIGNING_KEY_ENV = "HUNTER_ISSUE_AGENT_STATE_SIGNING_KEY"
HANDOFF_KEY_ENV = "HUNTER_ISSUE_AGENT_HANDOFF_KEY"
#: ADR 0041 F3: X_FB, held only by the fallback executor environment on the attested Mac.
FALLBACK_HANDOFF_KEY_ENV = "HUNTER_ISSUE_AGENT_FALLBACK_HANDOFF_KEY"
RESULT_KEY_ENV = "HUNTER_ISSUE_AGENT_RESULT_KEY"
MODEL_KEY_ENV = "HUNTER_ISSUE_AGENT_EXECUTOR_MODEL_API_KEY"
PUSH_TOKEN_ENV = "HUNTER_ISSUE_AGENT_PUBLISHER_PUSH_TOKEN"
#: Read-only credential (Administration: read + Metadata: read, this repository only) used solely to observe the
#: live ruleset contract. It has no push, PR or other authority and is never a fallback for, or from, any other token.
HGCC_TOKEN_ENV = "HUNTER_HGCC_READ_TOKEN"
#: The validate job's own job-scoped ``GITHUB_TOKEN`` (``actions: read`` only), handed to its trusted intake steps
#: solely for the ledger's run-provenance reads (AT-44). Anonymous reads share a 60/hour per-runner-IP budget that a
#: long ledger exhausts on its own (Issue #577). It is removed from the environment when read, so no subprocess,
#: and never the credential-free isolation uid, inherits it. Absent, the reads stay anonymous exactly as before.
PROVENANCE_TOKEN_ENV = "HUNTER_ISSUE_AGENT_PROVENANCE_TOKEN"
PUBLISHER_SIGNING_KEY_ENV = "HUNTER_ISSUE_AGENT_PUBLISHER_SIGNING_KEY"
#: K_AUTH: the issuer key that mints both an Issue authorization and a remediation authorization (ADR 0039 L4).
AUTHORIZATION_SIGNING_KEY_ENV = "HUNTER_ISSUE_AGENT_AUTHORIZATION_SIGNING_KEY"
ISOLATION_USER = "hunter-untrusted"
#: The trusted gate chain the validator runs at ``control_sha`` and the toolchain it runs on; their digests
#: are recorded so a receipt can never be reused after either changes (VALIDATION_STAGE_CONTRACT).
VALIDATION_DEFINITION_FILES = (".githooks/pre-push", "scripts/hunter_pre_push.py")
TOOLCHAIN_FILES = ("requirements/ci-constraints.txt", "pyproject.toml")
EXIT_REFUSED = 2
EXIT_NOOP = 0


class LifecycleRefused(RuntimeError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code


class PublicationContractRefused(LifecycleRefused):
    """The observed HGCC-1 contract definitively fails: terminal and uploaded as the publisher's REFUSED outcome."""

    def __init__(self, message: str) -> None:
        super().__init__("PUBLICATION_CONTRACT_REFUSED", message)


def _runtime_capacity_evidence(
    configuration: control.Configuration, *, argv: Sequence[str] | None = None
) -> VerifiedRuntimeCapacity | None:
    """Existing bootstrap/issuer trust, independently enforced by each role.

    This is signed capability evidence, not an Issue-controlled budget or
    provider credential. A missing fact remains None: new Authorizer release
    and runtime-bound handoff execution refuse it in their existing authority
    paths, while historical receipts remain independently readable.
    """
    raw = os.environ.get(RUNTIME_CAPACITY_EVIDENCE_ENV, "").strip()
    if not raw:
        return None
    try:
        if len(raw.encode()) > 16_384:
            raise ValueError("capability evidence too large")
        envelope = json.loads(raw)
        if (
            not isinstance(envelope, dict)
            or set(envelope) != {"schema_version", "repository", "repository_id", "capacity", "issuer_signature"}
            or state.canonical_json(envelope) != raw.encode()
        ):
            raise ValueError("noncanonical capability evidence")
        claims = {key: value for key, value in envelope.items() if key != "issuer_signature"}
        signature = envelope["issuer_signature"]
        version = claims["schema_version"]
        if (
            version not in {"hunter-issue-agent-runtime-capacity-v1", "hunter-issue-agent-runtime-capacity-v2"}
            or claims["repository"] != configuration.repository
            or type(claims["repository_id"]) is not int
            or claims["repository_id"] != configuration.repository_id
            or not isinstance(signature, str)
            or re.fullmatch(r"[0-9a-f]{128}", signature) is None
        ):
            raise ValueError("capability scope or signature mismatch")
        domain = (
            RUNTIME_NATIVE_CAPACITY_DOMAIN
            if version == "hunter-issue-agent-runtime-capacity-v2"
            else RUNTIME_CAPACITY_DOMAIN
        )
        Ed25519PublicKey.from_public_bytes(bytes.fromhex(configuration.authorization_verifying_key)).verify(
            bytes.fromhex(signature), domain + state.canonical_json(claims)
        )
        capacity = VerifiedRuntimeCapacity.from_document(claims["capacity"])
        if (capacity.native_admission_identity is not None) != (version == "hunter-issue-agent-runtime-capacity-v2"):
            raise ValueError("runtime admission method does not match signed proof version")
        capacity.require_current(datetime.now(UTC))
        if argv is not None and runtime_invocation_digest(argv) != capacity.invocation_sha256:
            raise ValueError("runtime invocation differs from attestation")
        return capacity
    except (ValueError, KeyError, TypeError, InvalidSignature, PromptTaskAuthorityError) as error:
        raise LifecycleRefused(
            "MISSING_CONFIGURATION", "runtime capacity evidence is invalid, expired or changed"
        ) from error


def _secret(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise LifecycleRefused("MISSING_CONFIGURATION", f"{name} is not provisioned for this job")
    return value


def _ed25519(name: str) -> Ed25519PrivateKey:
    try:
        return Ed25519PrivateKey.from_private_bytes(bytes.fromhex(_secret(name)))
    except ValueError:
        raise LifecycleRefused("MISSING_CONFIGURATION", f"{name} is not a 32-byte hex key") from None


def _x25519(name: str) -> X25519PrivateKey:
    try:
        return X25519PrivateKey.from_private_bytes(bytes.fromhex(_secret(name)))
    except ValueError:
        raise LifecycleRefused("MISSING_CONFIGURATION", f"{name} is not a 32-byte hex key") from None


def _run_context() -> tuple[int, int, str]:
    try:
        run_id, attempt = int(os.environ["GITHUB_RUN_ID"]), int(os.environ["GITHUB_RUN_ATTEMPT"])
    except (KeyError, ValueError):
        raise LifecycleRefused("MISSING_CONFIGURATION", "not running inside a GitHub Actions run") from None
    if attempt != 1:
        raise LifecycleRefused("RERUN_REFUSED", "lifecycle jobs never run on a workflow re-run")
    return run_id, attempt, os.environ.get("GITHUB_SHA", "")


def _output(**values: object) -> None:
    path = os.environ.get("GITHUB_OUTPUT")
    lines = ""
    for key, value in values.items():
        text = str(value)
        if "\n" in text or "\r" in text:
            delimiter = f"HUNTER_{key.upper()}"
            lines += f"{key}<<{delimiter}\n{text.rstrip(chr(10))}\n{delimiter}\n"
        else:
            lines += f"{key}={text}\n"
    if path:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(lines)
    else:
        sys.stdout.write(lines)


def _now() -> datetime:
    return datetime.now(UTC)


def _timestamp() -> str:
    return _now().strftime("%Y-%m-%dT%H:%M:%SZ")


def _remote(configuration: control.Configuration) -> str:
    return f"https://github.com/{configuration.repository}.git"


def _store(configuration: control.Configuration, *, authenticated: bool) -> state.GitLedgerStore:
    header = None
    if authenticated:
        token = _secret("GITHUB_TOKEN")
        header = "AUTHORIZATION: basic " + base64.b64encode(f"x-access-token:{token}".encode()).decode()
    return state.GitLedgerStore(_remote(configuration), auth_header=header)


def _github(configuration: control.Configuration, *, authenticated: bool = True) -> control.GitHubRest:
    return control.GitHubRest(configuration.repository, _secret("GITHUB_TOKEN") if authenticated else None)


def _writer(role: str, job: str, workflow: str = control.LIFECYCLE_WORKFLOW) -> control.Writer:
    run_id, attempt, head_sha = _run_context()
    return control.Writer(workflow, job, role, run_id, attempt, head_sha)


def _provenance_github(configuration: control.Configuration) -> control.GitHubRest:
    """The read client for one role step's ledger access: the job's read-only token when provisioned, else anonymous.

    The token is popped from the environment here, before any subprocess starts, so it lives only in this trusted
    process's request headers.
    """

    token = os.environ.pop(PROVENANCE_TOKEN_ENV, "").strip()
    return control.GitHubRest(configuration.repository, token or None)


def _ledger_access(
    configuration: control.Configuration, github: control.GitHubRest | None = None
) -> roles.LedgerAccess:
    """One verified-ledger reader. Callers that verify the chain more than once in a step share one instance, so each
    distinct writer run is observed once per step rather than once per verification (Issue #577)."""

    github = github or _provenance_github(configuration)
    return roles.LedgerAccess(
        _store(configuration, authenticated=False), configuration.trust, control.run_provenance(github, configuration)
    )


def _finding_provenance(
    configuration: control.Configuration, github: control.GitHubRest, finding_id: str
) -> Mapping[str, Any] | None:
    """The anchored, verified provenance of one ingested finding; ``None`` when the ledger does not hold it.

    The provenance is public reviewer-thread metadata the knowledge ledger already stores, so the promotion
    record carries provenance, not evidence bytes. A finding that is not in the verified ledger yields no
    promotion at all: the fix still publishes and the finding stays unresolved.
    """

    findings = _knowledge_view(configuration, github).findings
    item = findings.get(finding_id)
    if item is None:
        return None
    provenance = item.ingested["provenance"]
    return {
        "finding_id": finding_id,
        "path": item.path,
        "pull_request_number": int(provenance["pull_request_number"]),
        "reviewed_head_sha": str(provenance["reviewed_head_sha"]),
        "reviewer": str(provenance["reviewer"]),
        "comment_id": int(provenance["comment_id"]),
    }


def _promotion_port(configuration: control.Configuration, github: control.GitHubRest) -> roles.RemediationPort:
    """ADR 0039 L6 (RD-3): the one trusted promotion service, used by the validator *and* the publisher.

    Its only inputs are the validated result's proposal, the verified anchored finding provenance and the
    canonical registry at the reviewed head, so both roles derive byte-identical promotion bytes or neither
    does. A finding that is not in the verified ledger yields no promotion: the fix still publishes and the
    finding stays known and unresolved.
    """

    def promote(
        *, repo: Path, group: Mapping[str, Any], proposal: Mapping[str, Any], finding_id: str, **_rest: Any
    ) -> Mapping[str, bytes]:
        finding = _finding_provenance(configuration, github, finding_id)
        if finding is None:
            raise remediation.PromotionRefused("the proven finding is not in the verified knowledge ledger")
        return remediation.promote(repo=repo, group=group, proposal=proposal, finding=finding)

    return roles.RemediationPort(promote=promote)


# --- control jobs ------------------------------------------------------------------------------------------


def terminal_outcome_annotation(issue: int, decision: state.Decision) -> str | None:
    """A run-page error annotation for a signed terminal ``FAILED`` (Issue #577), never a job failure.

    The step job's success means only that the signed transition was written; the ledger, not the job
    conclusion, is the canonical outcome. Failing the job would change every downstream ``if:``, so the
    terminal outcome is surfaced as a GitHub ``::error`` annotation instead. Only the closed code is emitted.
    """

    if decision.action != "fail":  # the only decision that writes a terminal FAILED record (freeze raises)
        return None
    code = decision.code if decision.code in state.FAILURE_CODES else "UNKNOWN"  # the FAILED record's closed vocabulary
    return (
        f"::error title=Issue agent FAILED::issue {issue}: FAILED {code}. The signed ledger is the outcome; "
        "this run's job conclusions report orchestration only, not task completion."
    )


def cmd_step(configuration: control.Configuration, arguments: argparse.Namespace) -> int:
    workflow = {
        "reconcile": control.RECONCILE_WORKFLOW,
        "candidate-pr-record": control.CANDIDATE_PR_WORKFLOW,
    }.get(arguments.role, control.LIFECYCLE_WORKFLOW)
    job = {"candidate-pr-record": "record"}.get(arguments.role, arguments.role)
    if getattr(arguments, "job", None) == "bind-fallback":
        if arguments.role != "bind":
            raise LifecycleRefused("MISSING_CONFIGURATION", "bind-fallback writes only as the bind role")
        job = "bind-fallback"
    writer = _writer(arguments.role, job, workflow)
    github = _github(configuration)
    issues = [arguments.issue] if arguments.issue else _active_issues(configuration)
    for issue in issues:
        try:
            decision = control.step(
                github=github,
                configuration=configuration,
                store=_store(configuration, authenticated=True),
                signing_key=_ed25519(STATE_SIGNING_KEY_ENV),
                writer=writer,
                issue=issue,
                clock=_now,
                executor_advisory_code=arguments.advisory or None,
                executor_stderr_category=getattr(arguments, "stderr_category", "") or None,
                executor_probe_category=getattr(arguments, "probe_category", "") or None,
                fallback_attestation_sha256=getattr(arguments, "attestation_sha256", "") or None,
                executor_canary_refusal=_canary_refusal(arguments),
                fallback_model=_fallback_model(arguments),
            )
            print(f"issue {issue}: {decision.action} {decision.target_state or decision.code or ''}".rstrip())
            annotation = terminal_outcome_annotation(issue, decision)
            if annotation is not None:
                print(annotation, flush=True)
            if arguments.role == "bind":
                # Job success does not imply a bound result. Only the signed
                # transition permits the downstream validator to start, and only
                # the signed FALLBACK_AUTHORIZED record releases the fallback job.
                _output(
                    result_bound="true" if decision.target_state == state.RESULT_BOUND else "false",
                    fallback_authorized="true" if decision.target_state == state.FALLBACK_AUTHORIZED else "false",
                )
            if job == "record-validation":
                # The job can succeed while the signed transition is terminal FAILED.
                # Only an actual VALIDATED transition may release same-run publication.
                _output(publication_eligible="true" if decision.target_state == state.VALIDATED else "false")
                if decision.target_state == state.VALIDATED:
                    _record_proven_classification(configuration, github, writer, issue)
        except control.FactsUnavailable as error:
            print(f"issue {issue}: no-op ({error})")
    return 0


def _canary_refusal(arguments: argparse.Namespace) -> dict[str, Any] | None:
    """ADR 0041 F8: the primary job's gateway refusal outputs, in the ledger's closed form (untrusted until bound)."""
    primary, digest = getattr(arguments, "canary_primary_refusals", ""), getattr(arguments, "canary_refusal_digest", "")
    if not primary or not digest or not str(primary).isdigit():
        return None
    return {
        "provider_host": state.CANARY_PROVIDER_HOST,
        "primary_refusals": int(primary),
        "probe_refusals": 1,
        "refusal_digest": str(digest),
    }


def _fallback_model(arguments: argparse.Namespace) -> dict[str, Any] | None:
    """ADR 0041 F5a: the fallback job's model report (a JSON object), validated in the ledger's closed form."""
    raw = getattr(arguments, "fallback_model", "") or ""
    if not raw or len(raw) > 1024:
        return None
    try:
        value = json.loads(raw)
    except ValueError:
        return None
    return value if state.fallback_model_conforms(value) else None


def _record_proven_classification(
    configuration: control.Configuration, github: control.GitHubRest, writer: control.Writer, issue: int
) -> None:
    """ADR 0039 L3.2/L2: make a proven mapping permanent knowledge, from the ledger's own proof group.

    Only the classification is written here. The exact-head ``finding_proven`` proof and the thread resolution
    belong to the reconcile job that can observe the hosted preflight and the re-review at that head, so a
    classification can never imply that a thread was resolved.
    """

    store = _store(configuration, authenticated=True)
    provenance = control.run_provenance(github, configuration)
    _head, view = control.load_ledger(store, configuration, provenance, issue)
    authorization = view.authorizations.get(view.active or "")
    if authorization is None or state.VALIDATED not in authorization.evidence:
        return
    known = _knowledge_view(configuration, github)
    writes = remediation.proof_writes(
        known, authorization_id=authorization.authorization_id, validation=authorization.evidence[state.VALIDATED]
    )
    if not writes:
        return
    _, _, written = knowledge.append(
        store,
        writes,
        trust=configuration.trust,
        provenance=provenance,
        signing_key=_ed25519(STATE_SIGNING_KEY_ENV),
        recorded_by=writer.recorded_by(),
        recorded_at=_timestamp(),
    )
    print(f"issue {issue}: {written} proven-classification knowledge record(s)")


def _active_issues(configuration: control.Configuration) -> list[int]:
    """Every Issue ledger branch (the reconcile set). Only the verified index decides whether one is active."""

    completed = subprocess.run(
        ["git", "ls-remote", _remote(configuration), f"{state.LEDGER_REF_PREFIX}issue-*"],
        capture_output=True,
        text=True,
        check=True,
        timeout=120,
        env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "GIT_TERMINAL_PROMPT": "0"},
    )
    issues = []
    for line in completed.stdout.splitlines():
        ref = line.split("\t")[-1]
        suffix = ref.removeprefix(f"{state.LEDGER_REF_PREFIX}issue-")
        if suffix.isdigit():
            issues.append(int(suffix))
    return sorted(issues)


def _registry_applicability(checkout: Path) -> Callable[[str, str], bool | None]:
    """``(family_id, path)`` against the pinned registry: applicable, inapplicable, or no such family."""

    from hunter.evidence_intelligence.engineering_context_authority import _path_intersects

    registry = json.loads((checkout / "docs" / "DEFECT_REGISTRY.json").read_text(encoding="utf-8"))
    families = {
        str(family.get("id")): [str(p) for p in (family.get("applicability") or {}).get("changed_paths") or []]
        for family in registry.get("families", [])
        if isinstance(family, dict)
    }

    def applicability(family_id: str, path: str) -> bool | None:
        if family_id not in families:
            return None
        return any(_path_intersects(path, entry) for entry in families[family_id])

    return applicability


def _knowledge_view(configuration: control.Configuration, github: control.GitHubRest) -> Any:
    control.require_anchor(github, configuration, knowledge.KNOWLEDGE_LEDGER_REF)
    try:
        _, view = knowledge.read(
            _store(configuration, authenticated=False),
            trust=configuration.trust,
            provenance=control.run_provenance(github, configuration),
        )
    except state.LedgerCorruptError as error:
        raise control.Frozen("STATE_CORRUPT", str(error)) from None
    return view


# Owner-authorized Issue #586 historical replay. This immutable inventory is deliberately
# separate from the historical-assess allowlist: no caller can choose another PR/head/finding.
PR737_REPLAY_HEAD: Final = "2bb2bda4e183c89b139b85c349d8a3679a70b4ec"
PR737_REPLAY_BASE: Final = "080fd56b2653a5ce209d372aad7da1c061794b34"
PR737_REVIEWED_HEAD: Final = "a16037419c0d067319c8edbb4f5ebfcbf3c4ae42"
PR737_REPLAY_PATHS: Final = {
    "review-comment-4553826778": ".github/workflows/hunter-issue-agent-knowledge.yml",
    "review-comment-4553826901": "scripts/hunter_collect_learning_observations.py",
    "review-comment-4553826979": "scripts/hunter_issue_agent_lifecycle.py",
    "review-comment-4553827043": "scripts/hunter_merge_readiness_v2.py",
    "review-comment-4553827094": "scripts/hunter_merge_readiness_v2.py",
    "review-comment-4553827147": "scripts/hunter_merge_readiness_v2.py",
    "review-comment-4553827202": "src/hunter/automation/issue_agent_knowledge.py",
    "review-comment-4553827261": "src/hunter/automation/issue_agent_knowledge.py",
}


def _pr737_replay_scope(
    configuration: control.Configuration,
    pull: Mapping[str, Any],
    observations: Sequence[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Bind authenticated collector data to the one approved historical source before any write.

    No evidence is completed here: missing owner dispositions still produce missing receipts.
    Replays use the existing insert-only writer and cannot mint retrospective finding proof.
    """
    if (
        configuration.repository != "fafa33/Project-Hunter"
        or configuration.repository_id != 1292945327
        or pull.get("number") != 737
        or pull.get("state") != "closed"
        or not pull.get("merged_at")
        or pull.get("merge_commit_sha") != "08f565fd14e9ded796a63c9fc45dce6f8997aeff"
        or (pull.get("head") or {}).get("sha") != PR737_REPLAY_HEAD
        or (pull.get("base") or {}).get("sha") != PR737_REPLAY_BASE
        or ((pull.get("head") or {}).get("repo") or {}).get("id") != 1292945327
        or ((pull.get("base") or {}).get("repo") or {}).get("id") != 1292945327
    ):
        raise LifecycleRefused("INVALID_SCOPE", "PR #737 historical identity does not match authorization")
    selected = [item for item in observations if str(item.get("event_id", "")).startswith("review-comment-")]
    if len(selected) != 8 or {item["event_id"] for item in selected} != set(PR737_REPLAY_PATHS):
        raise LifecycleRefused("INVALID_SCOPE", "PR #737 requires exactly the eight authorized findings")
    for item in selected:
        if (
            item.get("source") != "github-review"
            or item.get("source_pr") != 737
            or item.get("reviewed_head_sha") != PR737_REPLAY_HEAD
            or item.get("reviewed_base_sha") != PR737_REPLAY_BASE
            or item.get("source_event_head_sha") not in {PR737_REVIEWED_HEAD, PR737_REPLAY_HEAD}
            or str(item.get("reviewer", "")).lower().removesuffix("[bot]")
            not in {"copilot", "copilot-pull-request-reviewer"}
            or item.get("path") != PR737_REPLAY_PATHS[item["event_id"]]
        ):
            raise LifecycleRefused("INVALID_SCOPE", "PR #737 finding provenance does not match authorization")
    return selected


def _plan_knowledge_ingestion(
    *,
    configuration: control.Configuration,
    view: knowledge.KnowledgeView,
    observations: Sequence[Mapping[str, Any]],
    trusted: frozenset[str],
    applicability: knowledge.FamilyApplicability,
    head: str,
    number: int,
    scoped_registry: Path | None = None,
    policy_registry: Path | None = None,
) -> tuple[list[knowledge.Write], list[str]]:
    """One existing lifecycle plan. Scoped emission is explicitly unavailable to the default caller.

    A future approved role supplies protected registry context, never a new Writer. The
    existing signed append additionally verifies native Git inclusion at its authenticated HEAD.
    """
    writes, refusals = knowledge.ingestion_writes(
        view,
        observations,
        repository_id=configuration.repository_id,
        trusted_reviewers=trusted,
        applicability=applicability,
        exact_head=head,
        pull_request_number=number,
    )
    if scoped_registry is None:
        receipts, receipt_refusals = knowledge.receipt_writes(
            view,
            observations,
            repository_id=configuration.repository_id,
            trusted_reviewers=trusted,
            applicability=applicability,
            exact_head=head,
            policy_registry=policy_registry,
        )
    else:
        receipts, receipt_refusals = knowledge.receipt_writes(
            view,
            observations,
            repository_id=configuration.repository_id,
            trusted_reviewers=trusted,
            applicability=applicability,
            exact_head=head,
            policy_registry=policy_registry,
            scoped_registry=scoped_registry,
            repository=configuration.repository,
            owner_login=configuration.owner_login,
        )
    writes.extend(receipts)
    refusals.extend(receipt_refusals)
    writes.extend(knowledge.proven_receipts_for_head(view, head, planned=writes))
    return writes, refusals


@dataclass(frozen=True)
class NativeLearningTarget:
    pr: int
    head: str
    base: str
    closed: bool
    source_run: int
    branch: str
    observations: tuple[dict[str, Any], ...] = ()
    pull: Mapping[str, Any] | None = None
    owner_id: int | None = None
    eligible: bool = True
    live_only: bool = False


def _native_event() -> Mapping[str, Any]:
    from hunter_resolution_reconcile_ingress import _workflow_input_path

    if os.environ.get("GITHUB_ACTIONS") != "true" or os.environ.get("GITHUB_EVENT_NAME") != "workflow_run":
        raise LifecycleRefused("INVALID_SCOPE", "native learning requires the Actions completion event")
    path = os.environ.get("GITHUB_EVENT_PATH")
    if not path:
        raise LifecycleRefused("MISSING_EVIDENCE", "native Actions event is unavailable")
    try:
        event = json.loads(_workflow_input_path(path, "native event").read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise LifecycleRefused("MISSING_EVIDENCE", "native Actions event is unreadable") from error
    if not isinstance(event, Mapping):
        raise LifecycleRefused("INVALID_SCOPE", "native Actions event is malformed")
    return event


def _native_pr(
    github: control.GitHub, configuration: control.Configuration, pr: int, head: str, base: str, *, closed: bool
) -> Mapping[str, Any]:
    pull = control.definitive(github.get(f"/repos/{configuration.repository}/pulls/{pr}"))
    if not isinstance(pull, Mapping):
        raise LifecycleRefused("MISSING_EVIDENCE", "native target PR unavailable")
    h, b = pull.get("head"), pull.get("base")
    repo = b.get("repo") if isinstance(b, Mapping) else None
    hrepo = h.get("repo") if isinstance(h, Mapping) else None
    if (
        pull.get("number") != pr
        or pull.get("state") != ("closed" if closed else "open")
        or pull.get("merged") is not closed
        or not isinstance(h, Mapping)
        or h.get("sha") != head
        or not isinstance(b, Mapping)
        or b.get("sha") != base
        or b.get("ref") != "main"
        or not isinstance(repo, Mapping)
        or repo.get("id") != configuration.repository_id
        or repo.get("full_name") != configuration.repository
        or not isinstance(hrepo, Mapping)
        or hrepo.get("id") != configuration.repository_id
    ):
        raise LifecycleRefused("INVALID_SCOPE", "native target is stale, foreign or not in the required PR state")
    return pull


def native_learning_target(
    configuration: control.Configuration,
    github: control.GitHub,
    event: Mapping[str, Any],
    *,
    purpose: str,
    archive_reader: Callable[[int], bytes] | None = None,
) -> NativeLearningTarget:
    """Authenticate an existing Reader/Knowledge completion; the artifact is a wake, never write proof."""
    import hunter_readiness_handoff as handoff

    def refuse(message: str) -> LifecycleRefused:
        return LifecycleRefused("INVALID_SCOPE", message)

    source = event.get("workflow_run")
    repository = event.get("repository")
    if not isinstance(source, Mapping) or not isinstance(repository, Mapping):
        raise refuse("native source identity absent")
    owner = repository.get("owner")
    if (
        repository.get("id") != configuration.repository_id
        or repository.get("full_name") != configuration.repository
        or repository.get("default_branch") != "main"
        or not isinstance(owner, Mapping)
        or owner.get("login") != configuration.owner_login
        or type(owner.get("id")) is not int
    ):
        raise refuse("native source repository/owner differs")
    rid = source.get("id")
    if type(rid) is not int or rid <= 0 or source.get("run_attempt") != 1:
        raise refuse("native source must be attempt one")
    root = f"/repos/{configuration.repository}/actions"
    run = control.definitive(github.get(f"{root}/runs/{rid}/attempts/1"))
    if not isinstance(run, Mapping):
        raise refuse("native run unavailable")
    for key in (
        "id",
        "workflow_id",
        "path",
        "name",
        "event",
        "head_sha",
        "head_branch",
        "run_attempt",
        "status",
        "conclusion",
    ):
        if run.get(key) != source.get(key):
            raise refuse("native completion does not match authenticated run")
    if (
        run.get("status") != "completed"
        or run.get("conclusion") != "success"
        or not isinstance(run.get("head_sha"), str)
        or re.fullmatch(r"[0-9a-f]{40}", run["head_sha"]) is None
        or (run.get("repository") or {}).get("id") != configuration.repository_id
        or (run.get("head_repository") or {}).get("id") != configuration.repository_id
    ):
        raise refuse("native source run is not successful and same-repository")
    canonical_source = purpose == "reader" and run.get("path") == ".github/workflows/hunter-canonicalization-auto.yml"
    trusted_source = purpose == "reader" and run.get("path") == ".github/workflows/hunter-trusted-preflight-upgrade.yml"
    if purpose == "resolve":
        expected = (
            375744405,
            control.KNOWLEDGE_WORKFLOW,
            "Hunter / Issue Agent Knowledge",
            {"workflow_run"},
            "knowledge-ingest",
        )
        if run.get("head_branch") != "main":
            raise refuse("Knowledge source is not trusted main")
    elif trusted_source:
        expected = (
            344557204,
            ".github/workflows/hunter-trusted-preflight-upgrade.yml",
            "Hunter / Trusted Preflight Upgrade",
            {"pull_request_target"},
            "Publish Exact-Head Trusted Upgrade Proof",
        )
    elif canonical_source:
        expected = (
            368226325,
            ".github/workflows/hunter-canonicalization-auto.yml",
            "Hunter Automatic Canonicalization",
            {"pull_request", "workflow_dispatch"},
            "canonicalize",
        )
    elif purpose == "reader":
        expected = (
            365236560,
            ".github/workflows/hunter-knowledge-learning.yml",
            "Hunter Knowledge Learning",
            {"pull_request_review_comment"},
            "learn",
        )
    else:
        raise refuse("unknown native learning purpose")
    wid, wpath, wname, events, job_name = expected
    if (run.get("workflow_id"), run.get("path"), run.get("name")) != (wid, wpath, wname) or run.get(
        "event"
    ) not in events:
        raise refuse("native source workflow or event not admitted")
    if (not canonical_source and not trusted_source and purpose == "reader") or (
        canonical_source and run.get("event") == "workflow_dispatch"
    ):
        actor = run.get("actor")
        if (
            not isinstance(actor, Mapping)
            or actor.get("id") != owner["id"]
            or actor.get("login") != configuration.owner_login
        ):
            raise refuse("owner native review/dispatch identity unavailable")
    jobs = control.definitive(github.get(f"{root}/runs/{rid}/attempts/1/jobs?per_page=100"))
    items = jobs.get("jobs") if isinstance(jobs, Mapping) else None
    if (
        not isinstance(items, list)
        or jobs.get("total_count") != len(items)
        or not all(isinstance(j, Mapping) for j in items)
    ):
        raise refuse("native source job inventory incomplete")
    matches = [j for j in items if j.get("name") == job_name]
    if len(matches) != 1 or any(
        matches[0].get(k) != v
        for k, v in {"run_id": rid, "run_attempt": 1, "status": "completed", "conclusion": "success"}.items()
    ):
        raise refuse("native source job not uniquely successful")
    if trusted_source:
        # The authenticated successful proof run is only an identity wake.
        # No candidate artifact is consumed by the signed Knowledge writer.
        def association(run_value: Mapping[str, Any]) -> tuple[int, str, str]:
            prs = run_value.get("pull_requests")
            if not isinstance(prs, list) or len(prs) != 1 or not isinstance(prs[0], Mapping):
                raise refuse("Trusted completion lacks one exact PR association")
            pr = prs[0]
            h, b = pr.get("head"), pr.get("base")
            if (
                type(pr.get("number")) is not int
                or pr["number"] <= 0
                or not isinstance(h, Mapping)
                or h.get("sha") != run["head_sha"]
                or not isinstance(b, Mapping)
                or b.get("ref") != "main"
                or not isinstance(b.get("sha"), str)
                or re.fullmatch(r"[0-9a-f]{40}", b["sha"]) is None
                or (h.get("repo") or {}).get("id") != configuration.repository_id
                or (b.get("repo") or {}).get("id") != configuration.repository_id
            ):
                raise refuse("Trusted completion association is foreign or malformed")
            return pr["number"], h["sha"], b["sha"]

        number, head, base = association(run)
        if association(source) != (number, head, base):
            raise refuse("Trusted completion association differs from authenticated run")
        pull = _native_pr(github, configuration, number, head, base, closed=False)
        return NativeLearningTarget(
            number,
            head,
            base,
            False,
            rid,
            str(pull["head"].get("ref") or ""),
            pull=pull,
            owner_id=owner["id"],
            live_only=True,
        )
    artifacts = control.definitive(github.get(f"{root}/runs/{rid}/artifacts"))
    listed = artifacts.get("artifacts") if isinstance(artifacts, Mapping) else None
    if (
        not isinstance(listed, list)
        or artifacts.get("total_count") != len(listed)
        or not all(isinstance(a, Mapping) for a in listed)
    ):
        raise refuse("native artifact inventory incomplete")
    if canonical_source:
        candidates = [
            a for a in listed if re.fullmatch(r"hunter-finding-lifecycle-[1-9][0-9]*-[0-9a-f]{40}", str(a.get("name")))
        ]
    else:
        name = handoff.handoff_artifact_name(rid, 1) if purpose == "resolve" else "hunter-learning"
        candidates = [a for a in listed if a.get("name") == name]
    if len(candidates) != 1:
        raise refuse("native source has no unique artifact")
    meta = candidates[0]
    aid = meta.get("id")
    arun = meta.get("workflow_run")
    if type(aid) is int and aid > 0 and not isinstance(arun, Mapping):
        detail = control.definitive(github.get(f"{root}/artifacts/{aid}"))
        if not isinstance(detail, Mapping) or any(
            key in meta and meta[key] != detail.get(key) for key in ("id", "name", "digest", "size_in_bytes", "expired")
        ):
            raise refuse("native artifact listing and exact metadata disagree")
        meta = detail
        arun = meta.get("workflow_run")
    if (
        type(aid) is not int
        or aid <= 0
        or meta.get("expired") is not False
        or not isinstance(arun, Mapping)
        or arun.get("id") != rid
        or arun.get("repository_id") != configuration.repository_id
        or arun.get("head_repository_id") != configuration.repository_id
        or arun.get("head_sha") != run["head_sha"]
        or type(meta.get("size_in_bytes")) is not int
        or not 0 < meta["size_in_bytes"] <= control.MAX_ARTIFACT_BYTES
    ):
        raise refuse("native artifact source or size invalid")
    if archive_reader is None:
        reader = getattr(github, "download_archive", None)
        if not callable(reader):
            raise refuse("existing bounded authenticated archive client unavailable")
        archive = control.definitive(reader(aid))
        if not isinstance(archive, bytes):
            raise refuse("native artifact unavailable before verified intake")
    else:
        try:
            archive = archive_reader(aid)
        except handoff.CanonicalizationCandidatePrError as error:
            raise refuse("native artifact unavailable before verified intake") from error
    if not isinstance(archive, bytes):
        raise refuse("native artifact is not bytes")
    if len(archive) != meta["size_in_bytes"] or meta.get("digest") != "sha256:" + hashlib.sha256(archive).hexdigest():
        raise refuse("native artifact byte digest mismatch")
    observations: tuple[dict[str, Any], ...] = ()
    eligible = True
    if canonical_source:
        try:
            with zipfile.ZipFile(io.BytesIO(archive)) as bundle:
                if sum(member.file_size for member in bundle.infolist()) > control.MAX_ARTIFACT_BYTES:
                    raise refuse("canonical Reader expanded artifact exceeds existing transport budget")
            manifest, values, _ = handoff._verify_handoff(aid, dict(meta), archive, dict(run))
        except (handoff.CanonicalizationCandidatePrError, OSError, zipfile.BadZipFile) as error:
            raise refuse("canonical Reader handoff invalid") from error
        plan = manifest["plan"]
        if plan["state"] == "DEFERRED":
            raise refuse("canonical Reader did not observe a merged target")
        number, head, base = plan["source_pr"], plan["head"], plan["base"]
        observations = tuple(values)
    else:
        try:
            with zipfile.ZipFile(io.BytesIO(archive)) as bundle:
                members = bundle.infolist()
                names = [m.filename for m in members]
                allowed = (
                    {"readiness-handoff.json"}
                    if purpose == "resolve"
                    else {
                        "learning-source.json",
                        "learning-observations.json",
                        "hunter-learning-ledger.json",
                        "hunter-defect-registry-candidate.json",
                        "hunter-canonicalization-dry-run.log",
                    }
                )
                required = (
                    {"readiness-handoff.json"}
                    if purpose == "resolve"
                    else {
                        "learning-source.json",
                        "learning-observations.json",
                        "hunter-learning-ledger.json",
                    }
                )
                if (
                    len(names) != len(set(names))
                    or not required <= set(names) <= allowed
                    or sum(m.file_size for m in members) > control.MAX_ARTIFACT_BYTES
                ):
                    raise refuse("native artifact layout invalid")
                doc = handoff._object(
                    bundle.read("readiness-handoff.json" if purpose == "resolve" else "learning-source.json")
                )
                if purpose == "resolve":
                    selected = handoff.select_handoff_pull_requests(
                        event, artifacts, archive, repository=configuration.repository, event_name="workflow_run"
                    )
                    target = doc.get("target")
                    if (
                        not isinstance(target, Mapping)
                        or set(target) != {"pr", "head", "base"}
                        or doc.get("schema") != handoff.HANDOFF_SCHEMA
                        or doc.get("repository") != configuration.repository
                        or doc.get("workflow") != wname
                        or doc.get("run_id") != rid
                        or doc.get("run_attempt") != 1
                        or doc.get("head_sha") != run["head_sha"]
                        or arun.get("head_branch") != "main"
                    ):
                        raise refuse("Knowledge handoff lacks exact singular target")
                    if doc.get("pr_numbers") == [] and selected == ():
                        eligible = False  # authenticated pending, not absence/fabrication
                    elif selected != (target.get("pr"),):
                        raise refuse("Knowledge handoff target does not match signed-lane identity")
                    number, head, base = target["pr"], target["head"], target["base"]
                else:
                    raw = bundle.read("learning-observations.json")
                    if (
                        set(doc)
                        != {"schema", "repository", "pr", "head", "base", "run_id", "attempt", "observations_sha256"}
                        or doc["schema"] != "hunter-learning-source-v1"
                        or doc["repository"] != configuration.repository
                        or doc["run_id"] != rid
                        or doc["attempt"] != 1
                        or doc["observations_sha256"] != hashlib.sha256(raw).hexdigest()
                    ):
                        raise refuse("Reader source manifest invalid")
                    number, head, base = doc["pr"], doc["head"], doc["base"]
                    observations = tuple(handoff._observations(raw))
        except (
            OSError,
            ValueError,
            RuntimeError,
            zipfile.BadZipFile,
            handoff.CanonicalizationCandidatePrError,
        ) as error:
            raise refuse("native learning artifact could not be decoded") from error
    if (
        type(number) is not int
        or number <= 0
        or not all(isinstance(x, str) and re.fullmatch(r"[0-9a-f]{40}", x) for x in (head, base))
    ):
        raise refuse("native target identities invalid")
    if purpose == "reader" and run.get("event") != "workflow_dispatch":
        prs = run.get("pull_requests")
        if not isinstance(prs, list) or len(prs) != 1 or not isinstance(prs[0], Mapping):
            raise refuse("native Reader has no singular authenticated PR association")
        associated = prs[0]
        if (
            associated.get("number") != number
            or (associated.get("head") or {}).get("sha") != head
            or (associated.get("base") or {}).get("sha") != base
            or run["head_sha"] != head
        ):
            raise refuse("native Reader association differs from artifact")
    if any(
        item.get("source_pr") != number
        or item.get("reviewed_head_sha") != head
        or item.get("reviewed_base_sha") != base
        for item in observations
    ):
        raise refuse("Reader observation belongs to another PR or revision")
    current = _native_pr(github, configuration, number, head, base, closed=canonical_source)
    return NativeLearningTarget(
        number,
        head,
        base,
        canonical_source,
        rid,
        str(current["head"].get("ref") or ""),
        observations,
        current,
        owner["id"],
        eligible,
    )


def cmd_knowledge_ingest(configuration: control.Configuration, arguments: argparse.Namespace) -> int:
    """ADR 0039 L1/L3.1: ingest authenticated inline findings independently of reviewer authority."""

    import hunter_collect_learning_observations as collector
    import hunter_collect_sonar_observations as sonar_collector

    writer = _writer("knowledge-ingest", "knowledge-ingest", control.KNOWLEDGE_WORKFLOW)
    github = _github(configuration)
    token = _secret("GITHUB_TOKEN")
    control.require_anchor(github, configuration, knowledge.KNOWLEDGE_LEDGER_REF)
    replay_pr737 = arguments.replay_pr737
    expected_head = arguments.expected_head
    expected_base = getattr(arguments, "expected_base", None)
    if expected_base is not None and (
        replay_pr737
        or arguments.pr != 863
        or expected_head is None
        or re.fullmatch(r"[0-9a-f]{40}", expected_base) is None
        or getattr(arguments, "native_event", False)
        or getattr(arguments, "refresh_stale", False)
    ):
        raise LifecycleRefused("INVALID_SCOPE", "exact receipt Bootstrap requires PR #863, HEAD and Base")
    native = None
    refresh = getattr(arguments, "refresh_stale", False)
    refresh_owner_id = None
    candidates: dict[int, tuple[str, str]] = {}
    if refresh:
        if (
            os.environ.get("GITHUB_ACTIONS") != "true"
            or os.environ.get("GITHUB_EVENT_NAME") != "schedule"
            or replay_pr737
            or arguments.pr
            or expected_head
            or getattr(arguments, "native_event", False)
        ):
            raise LifecycleRefused("INVALID_SCOPE", "stale recovery requires the trusted schedule")
        repo = control.definitive(github.get(f"/repos/{configuration.repository}"))
        owner = repo.get("owner") if isinstance(repo, Mapping) else None
        if (
            not isinstance(repo, Mapping)
            or repo.get("id") != configuration.repository_id
            or repo.get("full_name") != configuration.repository
            or repo.get("default_branch") != "main"
            or not isinstance(owner, Mapping)
            or owner.get("login") != configuration.owner_login
            or type(owner.get("id")) is not int
        ):
            raise LifecycleRefused("INVALID_SCOPE", "recovery repository/owner identity unavailable")
        refresh_owner_id = owner["id"]
    if getattr(arguments, "native_event", False):
        if replay_pr737 or arguments.pr or expected_head:
            raise LifecycleRefused("INVALID_SCOPE", "native target cannot be supplied by caller")
        native = native_learning_target(configuration, github, _native_event(), purpose="reader")
        expected_head = native.head
    if (
        native is None
        and expected_head is not None
        and (
            replay_pr737
            or not arguments.pr
            or len(expected_head) != 40
            or any(c not in "0123456789abcdef" for c in expected_head)
        )
    ):
        raise LifecycleRefused("INVALID_SCOPE", "event ingestion requires a PR and exact head")
    if native is not None:
        numbers = [native.pr]
    elif replay_pr737:
        numbers = [737]
    elif arguments.pr:
        numbers = [arguments.pr]
    else:
        listing = control.definitive(github.get(f"/repos/{configuration.repository}/pulls?state=open&per_page=100"))
        if not isinstance(listing, list):
            raise control.FactsUnavailable("open pull requests are not observable")
        if refresh:
            if len(listing) >= 100:
                raise control.FactsUnavailable("stale recovery open PR inventory exceeds bounded page")
            # Only exact same-repository main candidates whose receipt is
            # missing/stale need the expensive signed ledger and finding read.
            seen = set()
            for pr in listing:
                if not isinstance(pr, Mapping):
                    raise control.FactsUnavailable("malformed open PR inventory")
                h, b = pr.get("head"), pr.get("base")
                if not isinstance(h, Mapping) or not isinstance(b, Mapping):
                    raise control.FactsUnavailable("malformed open PR refs")
                if b.get("ref") != "main" or (h.get("repo") or {}).get("id") != configuration.repository_id:
                    continue
                number, head, base = pr.get("number"), h.get("sha"), b.get("sha")
                if (
                    type(number) is not int
                    or number <= 0
                    or number in seen
                    or not isinstance(head, str)
                    or re.fullmatch(r"[0-9a-f]{40}", head) is None
                    or not isinstance(base, str)
                    or re.fullmatch(r"[0-9a-f]{40}", base) is None
                    or (b.get("repo") or {}).get("id") != configuration.repository_id
                ):
                    raise control.FactsUnavailable("invalid or duplicate recovery PR identity")
                seen.add(number)
                checks = _knowledge_receipt_checks(collector, configuration.repository, token, head, number)
                if _knowledge_receipt_refresh_required(checks, number, head):
                    candidates[number] = (head, base)
            numbers = sorted(candidates)
            if not numbers:
                print("No missing or stale exact Knowledge Receipts")
                return 0
        else:
            numbers = sorted(int(pr["number"]) for pr in listing)
    trusted = collector._trusted_reviewer_logins()
    applicability = _registry_applicability(Path(arguments.checkout))
    provenance = control.run_provenance(github, configuration)
    store = _store(configuration, authenticated=True)
    affected: list[int] = []

    def verify_exact_target(pull: Mapping[str, Any], number: int) -> None:
        if expected_base is None:
            return
        h, b = pull.get("head"), pull.get("base")
        hr = h.get("repo") if isinstance(h, Mapping) else None
        br = b.get("repo") if isinstance(b, Mapping) else None
        if (
            pull.get("number") != number
            or pull.get("state") != "open"
            or not isinstance(h, Mapping)
            or h.get("sha") != expected_head
            or not isinstance(b, Mapping)
            or b.get("ref") != "main"
            or b.get("sha") != expected_base
            or not isinstance(hr, Mapping)
            or hr.get("id") != configuration.repository_id
            or hr.get("full_name") != configuration.repository
            or not isinstance(br, Mapping)
            or br.get("id") != configuration.repository_id
            or br.get("full_name") != configuration.repository
        ):
            raise LifecycleRefused("INVALID_SCOPE", "exact open same-repository PR HEAD/Base changed or is unavailable")

    def reobserve_exact_target(number: int) -> None:
        if expected_base is not None:
            live = control.definitive(github.get(f"/repos/{configuration.repository}/pulls/{number}"))
            if not isinstance(live, Mapping):
                raise LifecycleRefused("INVALID_SCOPE", "exact PR unavailable")
            verify_exact_target(live, number)

    for number in numbers:
        pull = (
            native.pull
            if native is not None
            else control.definitive(github.get(f"/repos/{configuration.repository}/pulls/{number}"))
        )
        if not isinstance(pull, Mapping):
            raise control.FactsUnavailable("pull request metadata is not observable")
        verify_exact_target(pull, number)
        if native is None and expected_head is not None:
            base_info = pull.get("base")
            head_info = pull.get("head")
            repo_info = base_info.get("repo") if isinstance(base_info, Mapping) else None
            if (
                pull.get("number") != number
                or pull.get("state") != "open"
                or not isinstance(head_info, Mapping)
                or head_info.get("sha") != expected_head
                or not isinstance(base_info, Mapping)
                or base_info.get("ref") != "main"
                or not isinstance(repo_info, Mapping)
                or repo_info.get("full_name") != configuration.repository
            ):
                continue  # the bounded scheduled path may observe a newer valid head
        if (
            native is None
            and pull.get("state") != "open"
            and not ((arguments.pr or replay_pr737) and pull.get("merged_at"))
        ):
            continue
        head, base = str(pull["head"]["sha"]), str(pull["base"]["sha"])
        if refresh:
            if candidates[number] != (head, base):
                continue  # a changed exact identity belongs to the next authenticated wake
            _native_pr(github, configuration, number, head, base, closed=False)
        # ADR 0039 L11 hardening (Copilot F1/F3, PR #737; Issue #586): fetched once, up front, so
        # the verdict published below can bind to the exact review-thread snapshot it was derived
        # from, not merely to the moment it was computed. Previously only fetched conditionally
        # (inside collect(), when a disposition reply existed in this pass's comment page); now
        # unconditional, because a legacy/no-obligation PR needs this snapshot too, to detect the
        # thread that *first* resolves into a new obligation after this status is published.
        thread_state = collector._review_threads(configuration.repository, token, number)
        registry = Path(arguments.checkout) / "docs" / "DEFECT_REGISTRY.json"
        if native is not None or refresh:
            from hunter.evidence_intelligence.knowledge_extraction_authority import KnowledgeExtractionAuthority

            scoped_families = KnowledgeExtractionAuthority(registry).scoped_families()
            observations = collector.collect(
                configuration.repository,
                token,
                number,
                head,
                base,
                thread_state=thread_state,
                preserve_owner_adjudication=True,
                scoped_families=scoped_families,
                expected_owner_id=native.owner_id if native is not None else refresh_owner_id,
            )

            # A source artifact is an observation/wake, not authority to sign.
            # Scoped raw proofs must independently agree with current GitHub
            # bytes; a deleted/edited reply is never supplied by the artifact.
            def scoped_sources(items: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
                found: dict[str, Any] = {}
                for item in items:
                    if "owner_adjudication" in item:
                        key = str(item.get("event_id"))
                        if key in found:
                            raise LifecycleRefused("INVALID_SCOPE", "duplicate scoped observation")
                        found[key] = item["owner_adjudication"]
                return found

            if (
                native is not None
                and not native.live_only
                and scoped_sources(observations) != scoped_sources(native.observations)
            ):
                raise LifecycleRefused("MISSING_EVIDENCE", "Reader/current scoped observations differ; retain pending")
            # Preserve optional Sonar learning only when it was actually
            # observed in the read-only source; rederive from its trusted API.
            if refresh or (
                native is not None
                and not native.closed
                and (
                    native.live_only
                    or any(
                        o.get("source") == "sonar" or str(o.get("event_id", "")).startswith("sonar-issue-")
                        for o in native.observations
                    )
                )
            ):
                observations.extend(sonar_collector.collect("fafa33_Project-Hunter", number, head, base))
            _native_pr(github, configuration, number, head, base, closed=native.closed if native is not None else False)
        else:
            observations = collector.collect(
                configuration.repository, token, number, head, base, thread_state=thread_state
            )
        if replay_pr737:
            observations = _pr737_replay_scope(configuration, pull, observations)
            conclusion, run_id = control._preflight(github, configuration, PR737_REPLAY_HEAD)
            if conclusion != "success" or run_id != 43276347921:
                raise LifecycleRefused("MISSING_EVIDENCE", "PR #737 exact-head hosted preflight is not verified")
            print(f"PR #737 bounded replay: hosted preflight {run_id}; no signed finding proof inferred")
        elif native is None and not refresh:
            observations.extend(sonar_collector.collect("fafa33_Project-Hunter", number, head, base))
        try:
            _, view = knowledge.read(store, trust=configuration.trust, provenance=provenance)
            writes, refusals = _plan_knowledge_ingestion(
                configuration=configuration,
                view=view,
                observations=observations,
                trusted=trusted,
                applicability=applicability,
                head=head,
                number=number,
                policy_registry=registry,
                scoped_registry=registry if native is not None or refresh else None,
            )
            reobserve_exact_target(number)
            _, view, written = knowledge.append(
                store,
                writes,
                trust=configuration.trust,
                provenance=provenance,
                signing_key=_ed25519(STATE_SIGNING_KEY_ENV),
                recorded_by=writer.recorded_by(),
                recorded_at=_timestamp(),
                **(
                    {
                        "v2_registry": registry,
                        "repository": configuration.repository,
                        "owner_login": configuration.owner_login,
                    }
                    if native is not None or refresh
                    else {}
                ),
            )
        except state.LedgerConflictError:
            raise control.FactsUnavailable("the knowledge ledger moved; the next run re-ingests") from None
        except state.LedgerCorruptError as error:
            raise control.Frozen("STATE_CORRUPT", str(error)) from None
        reobserve_exact_target(number)
        print(f"PR #{number} at {head[:12]}: {written} knowledge record(s), {len(refusals)} refused observation(s)")
        for refusal in refusals:
            print(f"  refused {refusal}")
        if native is not None:
            # Re-observe the target after signed append. Closed canonical
            # learning is never a live merge/Resolve wake.
            _native_pr(github, configuration, number, head, base, closed=native.closed)
            if native.closed:
                _output(canonicalization_wake="true")
                continue
            eligible = False
            for observation in observations:
                try:
                    finding = knowledge.finding_from_observation(
                        observation, repository_id=configuration.repository_id, trusted_reviewers=trusted
                    )
                except knowledge.FindingRefused:
                    continue
                identity = finding["finding_id"]
                if knowledge.verified_manual_adoption_at_head(
                    view, identity, exact_head=head, owner_adjudication=observation.get("owner_adjudication")
                ) is not None or knowledge.verified_receipt_at_head(view, identity, exact_head=head):
                    eligible = True
                    break
            if eligible:
                affected.append(number)
            _output(native_target=json.dumps({"pr": number, "head": head, "base": base}, separators=(",", ":")))
            # This identity-only wake depends on signed evidence, not the
            # transport status (which can fail independently). Preserve the
            # existing advisory transport for an open native target too.
        if refresh:
            _native_pr(github, configuration, number, head, base, closed=False)
        # The commit status is only a transport of the verdict just derived from the signed ledger
        # append above; it is never an independent proof authority. Best-effort: a transient
        # publish failure must never abort ingestion for the remaining PRs in this pass, since the
        # signed ledger write it reports on has already durably succeeded.
        verdict_state, verdict_detail = knowledge.receipt_verdict(
            view,
            observations,
            repository_id=configuration.repository_id,
            trusted_reviewers=trusted,
            exact_head=head,
            pull_request_number=number,
        )
        obligation_fingerprint = knowledge.review_thread_fingerprint(thread_state)
        try:
            published = _publish_knowledge_receipt_check(
                collector,
                configuration.repository,
                token,
                head,
                number,
                verdict_state,
                verdict_detail,
                obligation_fingerprint=obligation_fingerprint,
                require_verified_transport=expected_base is not None,
            )
        except Exception as exc:
            if expected_base is not None:
                raise LifecycleRefused("MISSING_EVIDENCE", "exact receipt check transport was not verified") from exc
            print(f"PR #{number}: Knowledge Receipt status publish failed (non-fatal): {type(exc).__name__}: {exc}")
        else:
            # Only an open PR awaits a readiness verdict. Bounded historical
            # replay/backfill may ingest a merged PR, but its identity must never
            # wake merge readiness for a head that can no longer merge.
            if native is None and published and pull.get("state") == "open":
                affected.append(number)
        if expected_base is not None and verdict_state != "success":
            raise LifecycleRefused("MISSING_EVIDENCE", "exact receipt verdict did not succeed")
    # Issue #794 / DFF-063: a default-branch producer completion has no
    # ``pull_requests`` association, so merge readiness cannot discover these
    # identities from the event. Publish only the PRs whose Knowledge Receipt
    # was just transported; the workflow turns this into the authenticated,
    # digest-bound ``hunter-readiness-handoff`` artifact. A failed transport
    # changes no readiness input and stays on the bounded scheduled recovery.
    _output(affected_pr_numbers="\n".join(str(number) for number in sorted(affected)))
    return 0


#: ADR 0039 L11 (Issue #527): a commit-status transport of the canonical receipt verdict already
#: derived from the signed knowledge ledger. Never an independent proof authority. PR-scoped
#: (Copilot F4, PR #737): a bare SHA-scoped context has no PR dimension, so two open PRs sharing one
#: head could otherwise read or overwrite each other's verdict; must match
#: hunter_merge_readiness_v2.KNOWLEDGE_RECEIPT_CONTEXT_PREFIX exactly.
KNOWLEDGE_RECEIPT_CONTEXT_PREFIX: Final = "Hunter Knowledge Receipt / PR #"
KNOWLEDGE_RECEIPT_MAX_CHECK_PAGES: Final = 30


def _publish_knowledge_receipt_status(
    collector: Any,
    repository: str,
    token: str,
    head_sha: str,
    pr_number: int,
    state_value: str,
    description: str,
    *,
    obligation_fingerprint: str | None = None,
) -> None:
    """Bounded-idempotent transport: unchanged verdicts refresh before consumer expiry.

    Published under ``GITHUB_TOKEN`` by the trusted ``hunter-issue-agent-knowledge.yml`` job, so
    GitHub itself records the creator as ``github-actions[bot]`` -- the identity
    ``hunter_merge_readiness_v2.KNOWLEDGE_RECEIPT_TRUSTED_CREATOR`` requires (Copilot F5, PR #737).

    *obligation_fingerprint*, when supplied, is appended as a ``[rt:<digest>]`` suffix (ADR 0039
    L11 hardening, Copilot F1/F3, PR #737; Issue #586): the live review-thread resolution snapshot
    this verdict was derived from, so a consumer that independently re-reads that same live fact
    can detect the verdict now predates a thread resolving into a new obligation -- without
    becoming a second obligation authority itself. A status carrying no fingerprint (every status
    published before this hardening) is unaffected; the consumer falls back to the unchanged
    age-bounded verdict for those. Embedding it here, rather than relying on the verdict text
    alone, also means any change to the live thread landscape is no longer idempotent-skipped,
    so the status (and its ``created_at``) refreshes whenever the snapshot moves, not only when
    the human-readable verdict changes.
    """

    context = f"{KNOWLEDGE_RECEIPT_CONTEXT_PREFIX}{pr_number}"
    combined = collector.governance.request_json(repository, token, "GET", f"commits/{head_sha}/status")
    if not isinstance(combined, dict) or not isinstance(combined.get("statuses"), list):
        raise ValueError("malformed combined commit status response")
    suffix = f" [rt:{obligation_fingerprint}]" if obligation_fingerprint else ""
    description = description[: 140 - len(suffix)] + suffix
    previous = next(
        (entry for entry in combined["statuses"] if isinstance(entry, dict) and entry.get("context") == context),
        None,
    )
    if previous is not None and previous.get("state") == state_value and previous.get("description") == description:
        # An unchanged verdict is not permanently fresh. Re-attest from the signed ledger
        # at a bounded interval shorter than the consumer's 45-minute fail-closed TTL.
        # Missing timestamps retain legacy idempotence; GitHub always supplies created_at.
        created_at = previous.get("created_at")
        if not isinstance(created_at, str):
            return
        try:
            published_at = datetime.fromisoformat(created_at.replace("Z", "+00:00"))
            age_seconds = (datetime.now(UTC) - published_at.astimezone(UTC)).total_seconds()
        except (ValueError, OverflowError):
            age_seconds = 30 * 60
        if 0 <= age_seconds < 30 * 60:
            return
    collector.governance.request_json(
        repository,
        token,
        "POST",
        f"statuses/{head_sha}",
        {"state": state_value, "context": context, "description": description},
    )


def _knowledge_receipt_checks(
    collector: Any, repository: str, token: str, head_sha: str, pr_number: int
) -> list[dict[str, Any]]:
    context = f"{KNOWLEDGE_RECEIPT_CONTEXT_PREFIX}{pr_number}"
    external_id = f"knowledge-receipt:v1:{pr_number}:{head_sha}"
    matches: list[dict[str, Any]] = []
    for page in range(1, KNOWLEDGE_RECEIPT_MAX_CHECK_PAGES + 1):
        payload = collector.governance.request_json(
            repository, token, "GET", f"commits/{head_sha}/check-runs?per_page=100&page={page}&filter=all"
        )
        if not isinstance(payload, dict) or not isinstance(payload.get("check_runs"), list):
            raise ValueError("malformed Knowledge Receipt check run response")
        batch = payload["check_runs"]
        if len(batch) > 100 or any(not isinstance(run, dict) for run in batch):
            raise ValueError("malformed Knowledge Receipt check run entry")
        matches.extend(
            run
            for run in batch
            if run.get("name") == context
            and run.get("external_id") == external_id
            and (run.get("app") or {}).get("slug") == "github-actions"
        )
        if len(matches) > 1:
            raise ValueError("ambiguous canonical Knowledge Receipt check run")
        if len(batch) < 100:
            break
    else:
        raise ValueError("Knowledge Receipt check inventory exceeds the bounded scan")
    return matches


def _knowledge_receipt_refresh_required(checks: list[dict[str, Any]], pr_number: int, head_sha: str) -> bool:
    matches = [
        check
        for check in checks
        if check.get("name") == f"{KNOWLEDGE_RECEIPT_CONTEXT_PREFIX}{pr_number}"
        and check.get("external_id") == f"knowledge-receipt:v1:{pr_number}:{head_sha}"
        and check.get("head_sha") == head_sha
        and (check.get("app") or {}).get("slug") == "github-actions"
    ]
    if len(matches) != 1:
        return True
    check = matches[0]
    try:
        completed = datetime.fromisoformat(str(check.get("completed_at") or "").replace("Z", "+00:00"))
        age = (datetime.now(UTC) - completed).total_seconds() if completed.tzinfo else -1
    except (ValueError, OverflowError):
        return True
    return not (
        check.get("status") == "completed" and (check.get("output") or {}).get("summary") and 0 <= age < 30 * 60
    )


def _publish_knowledge_receipt_check(
    collector: Any,
    repository: str,
    token: str,
    head_sha: str,
    pr_number: int,
    state_value: str,
    description: str,
    *,
    obligation_fingerprint: str | None = None,
    require_verified_transport: bool = False,
) -> bool:
    """Bounded-idempotent transport: unchanged verdicts refresh before consumer expiry.

    Published under ``GITHUB_TOKEN`` by the trusted ``hunter-issue-agent-knowledge.yml`` job, so
    GitHub itself records the creator as ``github-actions[bot]`` -- the identity
    ``hunter_merge_readiness_v2.KNOWLEDGE_RECEIPT_TRUSTED_CREATOR`` requires (Copilot F5, PR #737).

    *obligation_fingerprint*, when supplied, is appended as a ``[rt:<digest>]`` suffix (ADR 0039
    L11 hardening, Copilot F1/F3, PR #737; Issue #586): the live review-thread resolution snapshot
    this verdict was derived from, so a consumer that independently re-reads that same live fact
    can detect the verdict now predates a thread resolving into a new obligation -- without
    becoming a second obligation authority itself. A status carrying no fingerprint (every status
    published before this hardening) is unaffected; the consumer falls back to the unchanged
    age-bounded verdict for those. Embedding it here, rather than relying on the verdict text
    alone, also means any change to the live thread landscape is no longer idempotent-skipped,
    so the status (and its ``created_at``) refreshes whenever the snapshot moves, not only when
    the human-readable verdict changes.
    """

    # GitHub commit statuses are append-only and limited to 1000 per head/context.
    # A single PR/head-scoped Check Run is updated in place, never appended on polling.
    context = f"{KNOWLEDGE_RECEIPT_CONTEXT_PREFIX}{pr_number}"
    external_id = f"knowledge-receipt:v1:{pr_number}:{head_sha}"
    suffix = f" [rt:{obligation_fingerprint}]" if obligation_fingerprint else ""
    description = description[: 140 - len(suffix)] + suffix
    matches = _knowledge_receipt_checks(collector, repository, token, head_sha, pr_number)
    conclusion = {"success": "success", "failure": "failure", "error": "failure"}.get(state_value, "neutral")
    body = {
        "name": context,
        "head_sha": head_sha,
        "external_id": external_id,
        "status": "completed",
        "conclusion": conclusion,
        "completed_at": datetime.now(UTC).isoformat(),
        "output": {"title": f"Knowledge Receipt / PR #{pr_number}", "summary": description},
    }
    if matches:
        previous = matches[0]
        output = previous.get("output")
        if (
            previous.get("head_sha") == head_sha
            and previous.get("status") == "completed"
            and previous.get("conclusion") == "failure"
            and isinstance(output, dict)
            and str(output.get("summary") or "").startswith(knowledge.SONAR_MATERIAL_BLOCK_PREFIX)
        ):
            # A legacy count-only failure has no signed identity set to match.
            # Neither a different failure nor a new finding can replace it safely.
            if require_verified_transport:
                raise LifecycleRefused("MISSING_EVIDENCE", "canonical Knowledge Receipt retains a material failure")
            return False
        try:
            completed = datetime.fromisoformat(str(previous.get("completed_at") or "").replace("Z", "+00:00"))
            age = (datetime.now(UTC) - completed).total_seconds() if completed.tzinfo else -1
        except (ValueError, OverflowError):
            age = -1
        # The existing status writer refreshes after 30m; the consumer expires at 45m.
        # Only the same exact observation can suppress a write or downstream wake.
        if (
            previous.get("head_sha") == head_sha
            and previous.get("status") == "completed"
            and previous.get("conclusion") == conclusion
            and isinstance(output, dict)
            and output.get("summary") == description
            and 0 <= age < 30 * 60
        ):
            return False
        result = collector.governance.request_json(repository, token, "PATCH", f"check-runs/{previous['id']}", body)
    else:
        result = collector.governance.request_json(repository, token, "POST", "check-runs", body)

    if require_verified_transport:
        # The exact one-shot lane cannot rely on a later scheduled retry. The
        # authenticated GitHub response must identify the same completed check.
        if (
            not isinstance(result, dict)
            or not isinstance(result.get("id"), int)
            or result["id"] <= 0
            or (matches and result["id"] != matches[0].get("id"))
            or any(result.get(key) != body[key] for key in ("name", "head_sha", "external_id", "status", "conclusion"))
            or (result.get("app") or {}).get("slug") != "github-actions"
            or (result.get("output") or {}).get("summary") != description
            or not result.get("completed_at")
        ):
            raise LifecycleRefused("MISSING_EVIDENCE", "exact receipt check write response was not verified")
    return True


#: ADR 0039 L2 (owner decision D3, Issue #705, 2026-11-09/11): the one owner-approved positive-outcome
#: backfill. This is a narrow, one-shot binding to an already-completed lifecycle, never a general mechanism.
VERIFIED_E2E_OUTCOME_ISSUE: Final = 577
VERIFIED_E2E_OUTCOME_PR: Final = 703
VERIFIED_E2E_OUTCOME_ADMISSION_RUN_ID: Final = 42526727825
VERIFIED_E2E_OUTCOME_ADMISSION_WORKFLOW: Final = "Hunter Candidate Admission"


def _verified_e2e_outcome_evidence(
    *,
    issue: int,
    pull_request: int,
    pull: Mapping[str, Any],
    authorization: state.AuthorizationView,
    admission_run: Mapping[str, Any],
) -> dict[str, Any]:
    """ADR 0039 L2: bind a positive outcome only to independently observed facts.

    Every field is read back from the live GitHub pull request, the signed Issue ledger's own
    ``COMPLETED`` authorization, and a live hosted admission run -- never fabricated and never
    supplied by a caller. The eligible issue/PR pair is the owner-approved #577/#703 outcome alone;
    this is a one-shot backfill, not a general ingestion path.
    """

    if issue != VERIFIED_E2E_OUTCOME_ISSUE or pull_request != VERIFIED_E2E_OUTCOME_PR:
        raise LifecycleRefused("INVALID_SCOPE", "only the owner-approved #577/#703 outcome is eligible")
    if authorization.state != state.COMPLETED:
        raise LifecycleRefused("COVERAGE_GAP", "the signed Issue ledger does not show a completed authorization")
    completed = authorization.evidence.get(state.COMPLETED)
    validated = authorization.evidence.get(state.VALIDATED)
    if completed is None or validated is None:
        raise LifecycleRefused("COVERAGE_GAP", "the signed Issue ledger is missing a required transition")
    if completed.get("pull_request_number") != pull_request or completed.get("preflight_conclusion") != "success":
        raise LifecycleRefused("COVERAGE_GAP", "the signed completion does not bind the expected PR and success")
    validated_record = next((r for r in authorization.records if r.get("state") == state.VALIDATED), None)
    completed_record = next((r for r in authorization.records if r.get("state") == state.COMPLETED), None)
    if validated_record is None or completed_record is None:
        raise LifecycleRefused("COVERAGE_GAP", "the signed VALIDATED/COMPLETED transitions are absent")
    validated_by, completed_by = validated_record["recorded_by"], completed_record["recorded_by"]
    if pull.get("number") != pull_request or not pull.get("merged_at"):
        raise control.FactsUnavailable("the pull request is not authentically merged")
    head_sha, base_sha = str(pull["head"]["sha"]), str(pull["base"]["sha"])
    merge_commit_sha = str(pull.get("merge_commit_sha") or "")
    if not merge_commit_sha:
        raise control.FactsUnavailable("the merge commit identity is not observable")
    if head_sha != str(completed["pull_request_head_sha"]):
        raise LifecycleRefused(
            "STALE_HISTORICAL_SOURCE", "the live pull request head does not match the signed completion"
        )
    if base_sha != str(validated_by["head_sha"]) or base_sha != str(completed_by["head_sha"]):
        raise LifecycleRefused(
            "STALE_HISTORICAL_SOURCE", "the live pull request base does not match the signed run checkout"
        )
    if int(validated["validator_run_id"]) != int(validated_by["run_id"]):
        raise LifecycleRefused("COVERAGE_GAP", "the signed validator run identity is internally inconsistent")
    if (
        admission_run.get("id") != VERIFIED_E2E_OUTCOME_ADMISSION_RUN_ID
        or admission_run.get("name") != VERIFIED_E2E_OUTCOME_ADMISSION_WORKFLOW
        or admission_run.get("conclusion") != "success"
    ):
        raise LifecycleRefused("HISTORICAL_PROOF_GAP", "the trusted admission run cannot be authenticated")
    return {
        "issue_number": issue,
        "pull_request_number": pull_request,
        "head_sha": head_sha,
        "base_sha": base_sha,
        "merge_commit_sha": merge_commit_sha,
        "lifecycle_run_id": int(validated["validator_run_id"]),
        "lifecycle_run_attempt": int(validated_by["run_attempt"]),
        "authoritative_job": str(validated_by["job"]),
        "proof_digest": str(validated["result_sha256"]),
        "conclusion": "success",
        "admission_run_id": int(admission_run["id"]),
        "source": "github-authenticated-canonical-proof",
    }


def cmd_verified_e2e_outcome(configuration: control.Configuration, arguments: argparse.Namespace) -> int:
    """ADR 0039 L2 (owner decision D3, Issue #705): publish the one owner-approved positive E2E record.

    Reuses the existing ``knowledge-ingest`` writer role and signed CAS. Nothing here is a parallel
    ledger, writer or proof authority: it is one more insert-only kind on the existing anchored chain.
    """

    writer = _writer("knowledge-ingest", "knowledge-ingest", control.KNOWLEDGE_WORKFLOW)
    github = _github(configuration)
    control.require_anchor(github, configuration, knowledge.KNOWLEDGE_LEDGER_REF)
    control.require_anchor(github, configuration, state.ledger_ref(arguments.issue))
    provenance = control.run_provenance(github, configuration)
    issue_store = _store(configuration, authenticated=False)
    _, ledger_view = control.load_ledger(issue_store, configuration, provenance, arguments.issue)
    completed = [
        view
        for view in ledger_view.authorizations.values()
        if view.state == state.COMPLETED
        and view.evidence.get(state.COMPLETED, {}).get("pull_request_number") == arguments.pr
    ]
    if len(completed) != 1:
        raise LifecycleRefused("COVERAGE_GAP", "exactly one completed authorization must bind that PR")
    pull = control.definitive(github.get(f"/repos/{configuration.repository}/pulls/{arguments.pr}"))
    if not isinstance(pull, Mapping):
        raise control.FactsUnavailable("pull request metadata is not observable")
    admission_run = control.definitive(
        github.get(f"/repos/{configuration.repository}/actions/runs/{VERIFIED_E2E_OUTCOME_ADMISSION_RUN_ID}")
    )
    if not isinstance(admission_run, Mapping):
        raise control.FactsUnavailable("the admission run is not observable")
    evidence = _verified_e2e_outcome_evidence(
        issue=arguments.issue,
        pull_request=arguments.pr,
        pull=pull,
        authorization=completed[0],
        admission_run=admission_run,
    )
    store = _store(configuration, authenticated=True)
    try:
        _, _, written = knowledge.append(
            store,
            [knowledge.Write("verified_e2e_outcome", evidence)],
            trust=configuration.trust,
            provenance=provenance,
            signing_key=_ed25519(STATE_SIGNING_KEY_ENV),
            recorded_by=writer.recorded_by(),
            recorded_at=_timestamp(),
        )
    except state.LedgerConflictError:
        raise control.FactsUnavailable("the knowledge ledger moved; the next run re-ingests") from None
    except state.LedgerCorruptError as error:
        raise control.Frozen("STATE_CORRUPT", str(error)) from None
    print(
        json.dumps({"issue": arguments.issue, "pull_request": arguments.pr, "records_written": written}, sort_keys=True)
    )
    return 0


def cmd_historical_coverage(configuration: control.Configuration, arguments: argparse.Namespace) -> int:
    """Read live GitHub review threads and the anchored signed ledger; never synthesize proof."""

    import hunter_collect_learning_observations as collector

    from hunter.automation.historical_finding_coverage import coverage

    github = _github(configuration)
    control.require_anchor(github, configuration, knowledge.KNOWLEDGE_LEDGER_REF)
    view = _knowledge_view(configuration, github)
    numbers = sorted(set(arguments.pr))
    if not numbers or len(numbers) > 20 or any(number <= 0 for number in numbers):
        raise LifecycleRefused("INVALID_SCOPE", "historical coverage requires 1..20 positive PR numbers")
    threads: dict[tuple[int, int], dict[str, Any]] = {}
    for number in numbers:
        pull = control.definitive(github.get(f"/repos/{configuration.repository}/pulls/{number}"))
        if not isinstance(pull, Mapping) or pull.get("number") != number:
            raise control.FactsUnavailable(f"PR #{number} metadata unavailable")
        observed = collector._review_threads(configuration.repository, _secret("GITHUB_TOKEN"), number)
        for comment_id, resolved in observed.items():
            threads[(number, comment_id)] = {
                "pull_request_number": number,
                "comment_id": comment_id,
                "resolved": resolved,
            }
    report = coverage(view, pull_requests=numbers, github_threads=threads)
    report["source"] = "live-github-review-threads-and-anchored-signed-knowledge"
    print(json.dumps(report, sort_keys=True, indent=2))
    return 0


def _historical_ingestion_writes(
    *,
    view: knowledge.KnowledgeView,
    observations: Sequence[Mapping[str, Any]],
    original_comments: Sequence[Mapping[str, Any]],
    repository_id: int,
    number: int,
    expected_findings: Mapping[int, Mapping[str, Any]],
) -> list[knowledge.Write]:
    """Bind missing signed knowledge identities to authenticated original GitHub review SHAs."""
    comments = {item.get("id"): item for item in original_comments if isinstance(item, Mapping)}
    if len(comments) != len(original_comments) or set(comments) != set(expected_findings):
        raise LifecycleRefused("COVERAGE_GAP", "historical REST comment inventory differs from approved set")
    observed = {item.get("event_id"): item for item in observations}
    writes: list[knowledge.Write] = []
    for comment_id, mapping in sorted(expected_findings.items()):
        source = comments[comment_id]
        original = source.get("original_commit_id")
        if original != mapping["reviewed_head"] or not isinstance(source.get("path"), str):
            raise LifecycleRefused("STALE_HISTORICAL_SOURCE", "original review SHA or path cannot be authenticated")
        observation = observed.get(f"review-comment-{comment_id}")
        if observation is None or observation.get("source_pr") != number or observation.get("path") != source["path"]:
            raise LifecycleRefused("COVERAGE_GAP", "authenticated historical observation is missing")
        authenticated = dict(observation)
        authenticated["reviewed_head_sha"] = original
        authenticated["source_event_head_sha"] = source.get("commit_id")
        try:
            evidence = knowledge.finding_from_observation(
                authenticated, repository_id=repository_id, trusted_reviewers=frozenset()
            )
        except knowledge.FindingRefused as error:
            raise LifecycleRefused("COVERAGE_GAP", f"historical finding refused: {error}") from None
        identity = knowledge.finding_id(repository_id, number, comment_id)
        if evidence["finding_id"] != identity:
            raise LifecycleRefused("COVERAGE_GAP", "historical finding identity differs from signed ledger key")
        existing = view.findings.get(identity)
        if existing is None:
            writes.append(knowledge.Write("finding_ingested", evidence))
        elif (
            existing.ingested["provenance"]["pull_request_number"] != number
            or existing.ingested["provenance"]["comment_id"] != comment_id
            or existing.ingested["provenance"]["path"] != source["path"]
        ):
            raise LifecycleRefused("COVERAGE_GAP", "existing signed finding provenance conflicts with GitHub")
    return writes


def _validate_historical_write_batch(
    writes: Sequence[knowledge.Write], expected_findings: Mapping[int, Mapping[str, Any]]
) -> None:
    """Account for both new ingestions and all historical assessments before CAS."""
    # Missing signed identities add finding_ingested records before assessments.
    # Validate each record class independently; the total is not the assessment count.
    assessments = [write for write in writes if write.kind == "historical_evidence_assessed"]
    ingestions = [write for write in writes if write.kind == "finding_ingested"]
    if (
        len(assessments) != len(expected_findings)
        or len(ingestions) > len(expected_findings)
        or len(assessments) + len(ingestions) != len(writes)
        or {item.evidence["comment_id"] for item in assessments} != set(expected_findings)
        or len({item.evidence["finding_id"] for item in ingestions}) != len(ingestions)
        or not {item.evidence["finding_id"] for item in ingestions}.issubset(
            {item.evidence["finding_id"] for item in assessments}
        )
    ):
        raise LifecycleRefused("COVERAGE_GAP", "historical evidence count or identity is incomplete")


def _historical_evidence_inventory() -> dict[int, dict[str, Any]]:
    """Load the reviewed retrospective data, never from the caller's checkout."""
    path = Path(__file__).resolve().parents[1] / "docs" / "evidence" / "historical-findings-579-581-582.json"
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise LifecycleRefused("MISSING_EVIDENCE", "canonical historical finding inventory is absent") from exc
    # The trusted Writer pins the same exact finite mapping as the former inline
    # contract. A candidate-provided or altered inventory cannot confer authority.
    if hashlib.sha256(raw).hexdigest() != "7b09e3d809b8bae6ca1af0c81cd66583cfc1f0f763b6c9dd64cebc68ad9d63b1":
        raise LifecycleRefused("STALE_HISTORICAL_SOURCE", "historical inventory digest differs from approved evidence")
    inventory = json.loads(raw)
    return {
        int(pr): {
            **record,
            "findings": {
                int(comment): {**finding, "paths": tuple(finding["paths"]), "tests": tuple(finding["tests"])}
                for comment, finding in record["findings"].items()
            },
        }
        for pr, record in inventory.items()
    }


def cmd_historical_assess(configuration: control.Configuration, arguments: argparse.Namespace) -> int:
    """Write only retrospectively authenticated evidence; never mint exact-head finding proof."""

    import hunter_collect_learning_observations as collector

    from hunter.automation.historical_finding_coverage import coverage

    number = arguments.pr
    if number not in {579, 581, 582}:
        raise LifecycleRefused("INVALID_SCOPE", "only the approved historical PR inventory is eligible")
    writer = _writer("knowledge-ingest", "knowledge-ingest", control.KNOWLEDGE_WORKFLOW)
    github = _github(configuration)
    control.require_anchor(github, configuration, knowledge.KNOWLEDGE_LEDGER_REF)
    view = _knowledge_view(configuration, github)
    pull = control.definitive(github.get(f"/repos/{configuration.repository}/pulls/{number}"))
    if not isinstance(pull, Mapping) or pull.get("number") != number or not pull.get("merged_at"):
        raise control.FactsUnavailable("historical PR is not authentically merged")
    evidence_path = Path(arguments.checkout) / "docs" / "evidence" / "historical-findings-579-581-582.md"
    if not evidence_path.is_file():
        raise LifecycleRefused("MISSING_EVIDENCE", "canonical historical finding inventory is absent")
    # Source commit/test inventory is a finite, reviewed contract. No caller-supplied
    # commit, digest, disposition or tests can cross this privileged writer boundary.
    expected = _historical_evidence_inventory()[number]
    threads = collector._review_threads(configuration.repository, _secret("GITHUB_TOKEN"), number)
    if set(threads) != set(expected["findings"]):
        raise LifecycleRefused("COVERAGE_GAP", "historical review-thread inventory differs from the approved set")
    finalized = str(pull["head"]["sha"])
    merged = str(pull["merge_commit_sha"])
    expected_final, expected_merge = expected["final_head"], expected["merge_commit"]
    if finalized != expected_final or merged != expected_merge:
        raise LifecycleRefused("STALE_HISTORICAL_SOURCE", "historical head or merge identity changed")
    runs = control.definitive(
        github.get(f"/repos/{configuration.repository}/commits/{finalized}/check-runs?per_page=100")
    )
    if not isinstance(runs, Mapping) or not isinstance(runs.get("check_runs"), list):
        raise control.FactsUnavailable("historical hosted check runs unavailable")
    checks = [
        item
        for item in runs["check_runs"]
        if isinstance(item, Mapping)
        and item.get("name") == "Hunter Pre-PR Preflight"
        and item.get("conclusion") == "success"
        and item.get("head_sha") == finalized
        and isinstance(item.get("id"), int)
    ]
    if not checks:
        raise LifecycleRefused("HISTORICAL_PROOF_GAP", "successful exact-head preflight metadata is absent")
    if len(checks) != 1 or checks[0]["id"] != expected["preflight_job_id"]:
        raise LifecycleRefused(
            "HISTORICAL_PROOF_GAP", "historical preflight job identity does not match approved evidence"
        )
    run_id = checks[0]["id"]
    # Authenticate the original review SHA from GitHub, not the final PR HEAD.
    # Existing signed identities remain immutable; only missing ones are ingested.
    rest_comments = control.definitive(
        github.get(f"/repos/{configuration.repository}/pulls/{number}/comments?per_page=100")
    )
    if not isinstance(rest_comments, list) or any(not isinstance(item, Mapping) for item in rest_comments):
        raise control.FactsUnavailable("historical REST review comments are unavailable")
    observations = collector.collect(
        configuration.repository, _secret("GITHUB_TOKEN"), number, finalized, str(pull["base"]["sha"])
    )
    writes = _historical_ingestion_writes(
        view=view,
        observations=observations,
        original_comments=rest_comments,
        repository_id=configuration.repository_id,
        number=number,
        expected_findings=expected["findings"],
    )
    for comment_id, mapping in sorted(expected["findings"].items()):
        identity = knowledge.finding_id(configuration.repository_id, number, comment_id)
        if not threads[comment_id]:
            raise LifecycleRefused("HISTORICAL_THREAD_OPEN", "historical review thread was not resolved")
        commit = control.definitive(github.get(f"/repos/{configuration.repository}/commits/{mapping['commit']}"))
        if not isinstance(commit, Mapping) or commit.get("sha") != mapping["commit"]:
            raise control.FactsUnavailable("historical remediation commit cannot be authenticated")
        files = commit.get("files")
        if not isinstance(files, list) or not any(
            isinstance(file, Mapping) and file.get("filename") in mapping["paths"] for file in files
        ):
            raise LifecycleRefused("HISTORICAL_DIFF_GAP", "historical commit does not touch the approved fix path")
        # The original reviewed SHA is GitHub-authenticated above. Legacy signed
        # ingestions may have captured the then-current PR HEAD instead; bind
        # both without rewriting either immutable historical identity.
        signed_finding = view.findings.get(identity)
        signed_head = (
            signed_finding.ingested["provenance"]["reviewed_head_sha"]
            if signed_finding is not None
            else mapping["reviewed_head"]
        )
        writes.append(
            knowledge.Write(
                "historical_evidence_assessed",
                {
                    "finding_id": identity,
                    "pull_request_number": number,
                    "comment_id": comment_id,
                    "reviewed_head_sha": mapping["reviewed_head"],
                    **({"ingested_head_sha": signed_head} if signed_head != mapping["reviewed_head"] else {}),
                    "remediation_commit_sha": mapping["commit"],
                    "final_head_sha": finalized,
                    "merge_commit_sha": merged,
                    "hosted_preflight_run_id": run_id,
                    "regression_tests": list(mapping["tests"]),
                    "disposition": mapping["disposition"],
                    "source": "github-authenticated-historical-review",
                },
            )
        )
    _validate_historical_write_batch(writes, expected["findings"])
    # The single existing CAS, K_STATE signature and trusted-run provenance remain authoritative.
    _, resulting, written = knowledge.append(
        _store(configuration, authenticated=True),
        writes,
        trust=configuration.trust,
        provenance=control.run_provenance(github, configuration),
        signing_key=_ed25519(STATE_SIGNING_KEY_ENV),
        recorded_by=writer.recorded_by(),
        recorded_at=_timestamp(),
    )
    report = coverage(
        resulting,
        pull_requests=[number],
        github_threads={
            (number, key): {"pull_request_number": number, "comment_id": key, "resolved": resolved}
            for key, resolved in threads.items()
        },
    )
    print(
        json.dumps(
            {
                "records_written": written,
                "historical_assessed": report["historical_assessed"],
                "signed_proven": report["signed_proven"],
                "proof_gap": report["proof_gap"],
            },
            sort_keys=True,
        )
    )
    return 0


def cmd_knowledge_context_check(configuration: control.Configuration, arguments: argparse.Namespace) -> int:
    """Exercise the real Issue-agent engineering context compiler with signed live knowledge."""

    from hunter.evidence_intelligence.engineering_context_authority import (
        ENGINEERING_IMPLEMENT_TASK_KEY,
        EngineeringContextAuthority,
    )
    from hunter.task_scope import TaskScopeContract

    path = arguments.path
    if not path or path.startswith("/") or ".." in Path(path).parts or "\\" in path:
        raise LifecycleRefused("INVALID_SCOPE", "unsafe engineering context path")
    scope = TaskScopeContract(
        task_id="historical-knowledge-consumption-check",
        branch_pattern="issue-586-*",
        base_ref="main",
        base_sha=arguments.base_sha,
        allowed_paths=(path,),
        prohibited_paths=(),
    )
    scope_refusal = scope.incompleteness()
    if scope_refusal:
        raise LifecycleRefused("INVALID_SCOPE", scope_refusal)
    github = _github(configuration)
    control.require_anchor(github, configuration, knowledge.KNOWLEDGE_LEDGER_REF)
    context = EngineeringContextAuthority(
        registry_path=Path(arguments.checkout) / "docs" / "DEFECT_REGISTRY.json",
        knowledge_overlay=_knowledge_overlay(configuration, github),
    ).compile(ENGINEERING_IMPLEMENT_TASK_KEY, scope=scope)
    matches = [item["id"] for item in context["applicable_defect_families"] if str(item["id"]).startswith("KF-")]
    if not matches:
        raise LifecycleRefused("PREVENTION_NOT_MATERIALIZED", "no signed finding reached engineering context")
    print(
        json.dumps(
            {
                "schema_version": "hunter-knowledge-context-check-v1",
                "source": "anchored-signed-knowledge-to-issue-agent-engineering-context",
                "scope_path": path,
                "selected_prevention_rules_sha256": context["selected_prevention_rules_sha256"],
                "finding_prevention_ids": matches,
            },
            sort_keys=True,
        )
    )
    return 0


def _notify_recovery_budget_exhausted(
    github: control.GitHubRest, configuration: control.Configuration, view: state.LedgerView, issue: int
) -> None:
    """Notify the owner once for a terminal, ledger-proven recovery budget exhaustion.

    The reconciler is serialized. On ambiguous reads/writes it fails closed and the next
    reconciliation re-reads the existing comment before attempting a write. No log text,
    model output, or secrets enter the comment.
    """

    if not view.claimed:
        return
    parent = view.authorizations[view.claimed[-1]]
    failure = parent.evidence.get(state.FAILED)
    source = state.validator_failure_source(parent)
    interrupted = (
        state.recovery_unstarted_on_ledger(parent)
        and parent.evidence[state.AUTHORIZED].get("preflight_recovery") is not None
    )
    if (
        source is None
        and not interrupted
        and (
            parent.state != state.FAILED
            or not isinstance(failure, Mapping)
            or failure.get("code") != state.PREFLIGHT_RECOVERY_TRIGGER
            or failure.get("failed_from_state") != state.PUBLISHED
        )
    ):
        return
    branch = str(parent.binding("execution_branch"))
    # The caller decided exhaustion with the run-level execution proof (Issue #716); this is only a lower bound
    # that keeps a notice from ever being posted for a lineage that has not spent its execution budget.
    if len(state.preflight_recoveries(view, branch)) < state.MAX_PREFLIGHT_RECOVERY_ATTEMPTS:
        return
    if source is not None:
        head = str(parent.binding("base_sha"))
    else:
        head = str(
            parent.evidence[state.AUTHORIZED]["preflight_recovery"]["bound_head_sha"]
            if interrupted
            else (parent.evidence.get(state.PUBLISHED) or {}).get("head_sha") or ""
        )
    marker = f"<!-- hunter-preflight-recovery-exhausted:{parent.authorization_id} -->"
    base = f"/repos/{configuration.repository}/issues/{issue}/comments"
    # Complete bounded pagination; an incomplete history is not permission to post.
    for page in range(1, 101):
        comments = control.definitive(github.get(f"{base}?per_page=100&page={page}"))
        if not isinstance(comments, list):
            raise control.FactsUnavailable("Issue comment history is not observable")
        if any(
            isinstance(item, Mapping)
            and isinstance(item.get("user"), Mapping)
            and item["user"].get("login") == "github-actions[bot]"
            and marker in str(item.get("body", ""))
            for item in comments
        ):
            return
        if len(comments) < 100:
            break
    else:
        raise control.FactsUnavailable("Issue comment history exceeds notification inspection bound")
    body = (
        f"{marker}\n"
        "Hunter autonomous Pre-PR recovery is BLOCKED: the approved repair budget "
        f"({state.MAX_PREFLIGHT_RECOVERY_ATTEMPTS} executed attempts, "
        f"{state.MAX_UNSTARTED_PREFLIGHT_RECOVERIES} proven-unstarted authorizations) is exhausted.\n\n"
        f"Issue: #{issue}\nBranch: `{branch}`\nExact failed HEAD: `{head}`\n"
        f"Last failed authorization: `{parent.authorization_id}`\n"
        "Owner action: inspect the signed Issue lifecycle and authoritative Preflight evidence; "
        "approve a new bounded remediation scope only after root-cause review. "
        "No further automatic recovery or PR creation is authorized by this notice."
    )
    posted = control.definitive(github.reply(base, {"body": body}))
    if not isinstance(posted, Mapping) or not isinstance(posted.get("id"), int):
        raise control.FactsUnavailable("Issue notification publication was not confirmed")


def _recover_failed_preflight(
    configuration: control.Configuration,
    github: control.GitHubRest,
    ledger_view: state.LedgerView,
    issue: int,
    signing_key: Ed25519PrivateKey,
) -> bool:
    """ADR 0039 L9: mint and dispatch one bounded recovery of a verified failed exact-head Pre-PR Preflight.

    The decision is durable without a second store: the authorization identity is a pure function of the live
    Issue and the verified failure, ``authorize`` claims it by CAS on the Issue ledger, and once claimed the
    ledger itself (an active authorization, then the recovery's own terminal record) makes every later pass a
    no-op. A lost dispatch is simply re-detected; a duplicate dispatch loses the claim. Nothing here reads Issue
    text for scope or routing, and a non-recoverable failure stays terminal and is only reported.
    """

    found: Any = control.eligible_validator_recovery(github, configuration, ledger_view, issue)
    if found is None:
        found = control.eligible_timeout_recovery(github, configuration, ledger_view, issue)
    if found is None:
        found = control.eligible_preflight_recovery(github, configuration, ledger_view, issue, job_log=github.job_log)
    if found is None:
        print(f"issue {issue}: no eligible remediation")
        return False
    if isinstance(found, control.PreflightFailureClass):
        if found.reason == "RECOVERY_BUDGET_EXHAUSTED":
            _notify_recovery_budget_exhausted(github, configuration, ledger_view, issue)
        print(f"issue {issue}: failed candidate stays terminal (BLOCKED): {found.kind}: {found.reason}")
        return False
    live = control.definitive(github.get(f"/repos/{configuration.repository}/issues/{issue}"))
    if not isinstance(live, Mapping):
        raise control.FactsUnavailable("the governing Issue is not observable")
    parent = ledger_view.authorizations[found.parent_authorization_id]
    try:
        builder = (
            remediation.validator_recovery_group
            if isinstance(found, control.ValidatorRecoveryCandidate)
            else (
                remediation.timeout_recovery_group
                if isinstance(found, control.TimeoutRecoveryCandidate)
                else remediation.preflight_recovery_group
            )
        )
        group = builder(found, issue_number=issue)
        authorization = remediation.remediation_authorization(
            live, repository=configuration.repository, owner_login=configuration.owner_login, remediation=group
        )
        scope = remediation.remediation_scope(authorization, parent.evidence[state.AUTHORIZED]["task_scope"])
        document = remediation.sign_remediation(authorization, scope, signing_key=signing_key).to_json()
    except remediation.RemediationRefused as refusal:
        print(f"issue {issue}: refused {refusal}")
        return False
    if not github.dispatch(
        Path(control.LIFECYCLE_WORKFLOW).name,
        {control.REMEDIATION_DISPATCH_INPUT: base64.b64encode(document.encode()).decode("ascii")},
    ):
        raise control.FactsUnavailable("the preflight recovery dispatch was not accepted")
    if isinstance(found, control.ValidatorRecoveryCandidate):
        print(
            f"issue {issue}: dispatched validator Ruff recovery {authorization.authorization_id} attempt "
            f"{found.attempt} on {found.branch} at base {found.bound_base_sha[:12]} for validator run "
            f"{found.failure['validator_run_id']} ({len(found.failure['diagnostics'])} finding(s))"
        )
        return True
    if isinstance(found, control.TimeoutRecoveryCandidate):
        print(
            f"issue {issue}: dispatched executor timeout recovery {authorization.authorization_id} attempt "
            f"{found.attempt} on {found.branch} at base {found.bound_base_sha[:12]} for signed failed run "
            f"{found.failed_run_id}"
        )
        return True
    print(
        f"issue {issue}: dispatched preflight recovery {authorization.authorization_id} attempt {found.attempt} "
        f"on {found.branch} at {found.bound_head_sha[:12]} for run {found.run_id} job {found.job_id} "
        f"({len(found.failed_tests)} failed test(s))"
    )
    return True


def cmd_remediate(configuration: control.Configuration, arguments: argparse.Namespace) -> int:
    """ADR 0039 L4 (RD-4/RD-5): detect an eligible lifecycle PR and dispatch one bounded remediation.

    At most one authorization is minted per Issue per pass, and it is minted from the *same* claims every time,
    so a duplicate pass, a lost dispatch or a crash recomputes the identical identity and loses the claim in
    ``authorize`` instead of starting a second lifecycle. Nothing here reads Issue text for scope or routing:
    the findings come from the verified anchored knowledge ledger and the head from a GitHub observation.
    """

    import hunter_collect_learning_observations as collector

    writer = _writer("reconcile", "remediate", control.RECONCILE_WORKFLOW)
    github = _github(configuration)
    control.require_anchor(github, configuration, knowledge.KNOWLEDGE_LEDGER_REF)
    provenance = control.run_provenance(github, configuration)
    signing_key = _ed25519(AUTHORIZATION_SIGNING_KEY_ENV)
    store = _store(configuration, authenticated=True)
    dispatched = 0
    for issue in ([arguments.issue] if arguments.issue else _active_issues(configuration)):
        try:
            _, ledger_view = control.load_ledger(store, configuration, provenance, issue)
            candidate = control.eligible_remediation(
                github,
                configuration,
                ledger_view,
                _knowledge_view(configuration, github),
                issue,
                trusted_reviewers=collector._trusted_reviewer_logins(),
            )
            if candidate is None:
                if _recover_failed_preflight(configuration, github, ledger_view, issue, signing_key):
                    dispatched += 1
                continue
            live = control.definitive(github.get(f"/repos/{configuration.repository}/issues/{issue}"))
            if not isinstance(live, Mapping):
                raise control.FactsUnavailable("the governing Issue is not observable")
            parent = ledger_view.authorizations[candidate.parent_authorization_id]
            group = remediation.remediation_group(
                parent_authorization_id=candidate.parent_authorization_id,
                issue_number=issue,
                pull_request_number=candidate.pull_request_number,
                bound_head_sha=candidate.bound_head_sha,
                attempt=min(candidate.attempts),
                findings=candidate.findings,
            )
            try:
                authorization = remediation.remediation_authorization(
                    live, repository=configuration.repository, owner_login=configuration.owner_login, remediation=group
                )
                scope = remediation.remediation_scope(authorization, parent.evidence[state.AUTHORIZED]["task_scope"])
                document = remediation.sign_remediation(authorization, scope, signing_key=signing_key).to_json()
            except remediation.RemediationRefused as refusal:
                print(f"issue {issue}: refused {refusal}")
                continue
            # The request record is written before the dispatch, so a lost dispatch is a read-back, not a
            # second mint; the insert-only key makes a duplicate delivery a no-op.
            _, _, written = knowledge.append(
                store,
                remediation.remediation_writes(candidate, authorization_id=authorization.authorization_id),
                trust=configuration.trust,
                provenance=provenance,
                signing_key=_ed25519(STATE_SIGNING_KEY_ENV),
                recorded_by=writer.recorded_by(),
                recorded_at=_timestamp(),
            )
            if not control.dispatch_remediation(github, candidate, document.encode()):
                raise control.FactsUnavailable("the remediation dispatch was not accepted")
            dispatched += 1
            print(
                f"issue {issue}: dispatched {authorization.authorization_id} for PR "
                f"#{candidate.pull_request_number} at {candidate.bound_head_sha[:12]} "
                f"({len(candidate.findings)} finding(s), {written} knowledge record(s))"
            )
        except state.LedgerConflictError:
            print(f"issue {issue}: no-op (a ledger moved; the next pass re-decides)")
        except control.FactsUnavailable as error:
            print(f"issue {issue}: no-op ({error})")
    return 0 if dispatched or arguments.issue else EXIT_NOOP


def _publish_resolution_evidence(configuration: control.Configuration, numbers: set[int]) -> None:
    """Write the resolver's authenticated artifact evidence, never a workflow command.

    The trusted reconcile workflow reads this archive back through the Actions
    API after the resolver run completes. GitHub's jobs API does not expose step
    outputs, so this is the only supported cross-workflow evidence channel.
    """

    path = os.environ.get("HUNTER_RESOLUTION_EVIDENCE_PATH")
    if not path:
        return
    run_id, attempt, head_sha = _run_context()
    document = {
        "schema": "hunter-resolution-reconcile-evidence-v1",
        "repository": configuration.repository,
        "workflow": "Hunter / Issue Agent Reconcile",
        "run_id": run_id,
        "run_attempt": attempt,
        "head_sha": head_sha,
        "pr_numbers": sorted(numbers),
    }
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(document, sort_keys=True), encoding="utf-8")


def cmd_resolve(configuration: control.Configuration, arguments: argparse.Namespace) -> int:
    """ADR 0039 L7 (RD-6): answer and resolve one exact review thread, only at an exactly proven head.

    The owner label, the anchored proof, the successful exact-head hosted Pre-PR Preflight and a re-review at
    that head are all required before anything is written. The only writes are one reply on the finding's own
    thread, one ``resolveReviewThread`` on that thread, and the insert-only knowledge records -- never an edit,
    a dismissal, an approval or a merge, and never a second pull request call.
    """

    # ADR 0039 L7: the trusted reconcile workflow's real resolver job is `resolve-finding`. A ledger
    # record naming any other job can never be produced by a trusted run and is refused by provenance.
    writer = _writer("reconcile", "resolve-finding", control.RECONCILE_WORKFLOW)
    github = _github(configuration)
    control.require_anchor(github, configuration, knowledge.KNOWLEDGE_LEDGER_REF)
    provenance = control.run_provenance(github, configuration)
    store = _store(configuration, authenticated=True)
    native = None
    if getattr(arguments, "native_event", False):
        if arguments.issue:
            raise LifecycleRefused("INVALID_SCOPE", "native Resolve target cannot be supplied by caller")
        native = native_learning_target(configuration, github, _native_event(), purpose="resolve")
        if not native.eligible:
            print("native Knowledge target pending; no eligible signed Resolve evidence")
            _publish_resolution_evidence(configuration, set())
            return EXIT_NOOP
    known = _knowledge_view(configuration, github)
    finding_ids = sorted(
        identity for identity, item in known.findings.items() if native is None or item.pull_request_number == native.pr
    )
    resolved = 0
    resolved_proofs: list[control.ResolutionProof] = []
    reconciled_pr_numbers: set[int] = set()
    governed_handled: set[str] = set()
    governed_blocked: set[str] = set()

    def apply_proof(issue: int | None, finding_id: str, proof: control.ResolutionProof, manual: bool) -> None:
        nonlocal resolved
        if native is not None:
            if proof.pull_request_number != native.pr or proof.remediated_head_sha != native.head:
                return
            _native_pr(github, configuration, native.pr, native.head, native.base, closed=False)
        written = 0
        if not manual:
            # Governed Issue Agent remediation: persist the signed exact-head finding_proven
            # record and receipt BEFORE replying/resolving the GitHub thread. Never synthesize
            # an owner disposition for this path.
            _head, after = knowledge.read(store, trust=configuration.trust, provenance=provenance)
            written = knowledge.append(
                store,
                remediation.proven_writes(
                    after,
                    finding_id,
                    authorization_id=proof.authorization_id,
                    remediated_head_sha=proof.remediated_head_sha,
                    receipt_sha256=proof.receipt_sha256,
                    preflight_run_id=proof.preflight_run_id,
                ),
                trust=configuration.trust,
                provenance=provenance,
                signing_key=_ed25519(STATE_SIGNING_KEY_ENV),
                recorded_by=writer.recorded_by(),
                recorded_at=_timestamp(),
            )[2]
            _head, receipt_view = knowledge.read(store, trust=configuration.trust, provenance=provenance)
            receipt_writes = knowledge.proven_receipt_writes(
                receipt_view, finding_id, exact_head=proof.remediated_head_sha
            )
            if receipt_view.findings[finding_id].receipt is None and not receipt_writes:
                print(f"issue {issue}: {finding_id[:12]} receipt proof not eligible; thread remains open")
                return
            if receipt_writes:
                knowledge.append(
                    store,
                    receipt_writes,
                    trust=configuration.trust,
                    provenance=provenance,
                    signing_key=_ed25519(STATE_SIGNING_KEY_ENV),
                    recorded_by=writer.recorded_by(),
                    recorded_at=_timestamp(),
                )
            # Verify the signed append is readable and bound to the same exact-head proof
            # BEFORE any GitHub reply or thread mutation.
            _head, verified_view = knowledge.read(store, trust=configuration.trust, provenance=provenance)
            if not knowledge.verified_receipt_at_head(verified_view, finding_id, exact_head=proof.remediated_head_sha):
                print(f"issue {issue}: {finding_id[:12]} receipt not verified; thread remains open")
                return
        if manual:
            # ADR 0039 L7: provenance can become unavailable while the ledger is re-read.
            # Re-verify the signed adoption digest BEFORE the single GitHub mutation so an
            # indefinite observation can never authorize a reply or resolve a thread.
            _head, adoption_view = knowledge.read(store, trust=configuration.trust, provenance=provenance)
            digest = knowledge.verified_manual_adoption_at_head(
                adoption_view,
                finding_id,
                exact_head=proof.remediated_head_sha,
                owner_adjudication=proof.owner_adjudication,
            )
            if digest is None or digest != proof.adoption_receipt_sha256:
                print(f"issue {issue}: {finding_id[:12]} adoption proof not verified; thread remains open")
                return
        comment_id = control.resolve_thread(
            github,
            configuration,
            proof,
            remediation.evidence_reply(
                finding_id,
                remediated_head_sha=proof.remediated_head_sha,
                family=proof.family_id or "a new family candidate",
                tests=proof.regression_tests,
            ),
        )
        if comment_id is None:
            print(
                f"issue {issue}: {finding_id[:12]} "
                f"({'proven' if not manual else 'adopted'} ({written} record(s)); the thread is not resolved)"
            )
            return
        if native is not None:
            _native_pr(github, configuration, native.pr, native.head, native.base, closed=False)
        _head, after = knowledge.read(store, trust=configuration.trust, provenance=provenance)
        if manual:
            if finding_id in after.findings and after.findings[finding_id].resolved is not None:
                resolved += 1
                resolved_proofs.append(proof)
                print(f"issue {issue}: already resolved {finding_id[:12]} at {proof.remediated_head_sha[:12]}")
                return
            resolution = remediation.resolution_writes(
                after,
                finding_id,
                remediated_head_sha=proof.remediated_head_sha,
                reply_comment_id=comment_id,
                adoption_receipt_sha256=proof.adoption_receipt_sha256,
                owner_adjudication=proof.owner_adjudication,
            )
            if not resolution:
                print(f"issue {issue}: {finding_id[:12]} adoption receipt not verified; thread remains open")
                return
            knowledge.append(
                store,
                resolution,
                trust=configuration.trust,
                provenance=provenance,
                signing_key=_ed25519(STATE_SIGNING_KEY_ENV),
                recorded_by=writer.recorded_by(),
                recorded_at=_timestamp(),
            )
        else:
            knowledge.append(
                store,
                remediation.resolution_writes(
                    after,
                    finding_id,
                    remediated_head_sha=proof.remediated_head_sha,
                    reply_comment_id=comment_id,
                ),
                trust=configuration.trust,
                provenance=provenance,
                signing_key=_ed25519(STATE_SIGNING_KEY_ENV),
                recorded_by=writer.recorded_by(),
                recorded_at=_timestamp(),
            )
        # ADR 0039 L7: only a newly durable resolution is eligible to wake
        # trusted reconciliation. The idempotent already-resolved branch
        # above deliberately does not publish a PR identity.
        reconciled_pr_numbers.add(proof.pull_request_number)
        resolved += 1
        resolved_proofs.append(proof)
        print(f"issue {issue}: resolved {finding_id[:12]} at {proof.remediated_head_sha[:12]}")

    # Governed remediation remains bound to a verified Issue ledger. Any ledger
    # problem is a no-op for that Issue only and cannot stop the separate manual pass.
    if native is not None:
        branch = re.fullmatch(r"issue-([1-9][0-9]*)-[0-9a-f]{16}", native.branch)
        issues = [int(branch.group(1))] if branch else []
        # A known governed finding may not fall through to manual adoption
        # merely because its relevant Issue ledger cannot be identified.
        governed_blocked.update(
            identity
            for identity in finding_ids
            if branch is not None
            or known.findings[identity].proven is not None
            or known.findings[identity].remediations
            or known.findings[identity].classifications.get("proven") is not None
        )
    else:
        issues = [arguments.issue] if arguments.issue else _active_issues(configuration)
    for issue in issues:
        try:
            _head, state_view = control.load_ledger(store, configuration, provenance, issue)
        except control.FactsUnavailable as error:
            if native is not None:
                governed_blocked.update(finding_ids)
            print(f"issue {issue}: no-op ({error})")
            continue
        except (control.Frozen, state.LedgerConflictError) as error:
            if native is not None:
                governed_blocked.update(finding_ids)
            print(f"issue {issue}: no-op ({error})")
            continue
        for finding_id in finding_ids:
            try:
                proof = control.exact_head_proof(github, configuration, known, state_view, finding_id)
            except control.FactsUnavailable as error:
                governed_blocked.add(finding_id)
                print(f"issue {issue}: no-op ({error})")
                continue
            except state.LedgerConflictError:
                governed_blocked.add(finding_id)
                print(f"issue {issue}: no-op (the knowledge ledger moved; the next pass re-decides)")
                continue
            if proof is not None:
                governed_handled.add(finding_id)
                # A concurrent knowledge writer is local to this finding. Defer
                # only this proof; the next trusted pass re-decides it from a
                # freshly verified ledger and exact-head proof.
                try:
                    apply_proof(issue, finding_id, proof, manual=False)
                except state.LedgerConflictError:
                    governed_blocked.add(finding_id)
                    print(
                        f"issue {issue}: no-op ({finding_id[:12]} ledger moved during proof; the next pass re-decides)"
                    )
                    continue
                except control.FactsUnavailable as error:
                    governed_blocked.add(finding_id)
                    print(
                        f"issue {issue}: no-op ({finding_id[:12]} proof unavailable during application "
                        f"({error}); the next pass re-decides)"
                    )
                    continue

    # A manually created PR has no Issue ledger, authorization or PUBLISHED
    # record. Evaluate its signed Knowledge Receipt and owner disposition once
    # over the knowledge findings, independently of every Issue ledger above.
    for finding_id in finding_ids:
        if finding_id in governed_handled or finding_id in governed_blocked:
            continue
        try:
            proof = control.manual_adoption_proof(github, configuration, known, finding_id)
        except control.FactsUnavailable as error:
            print(f"manual {finding_id[:12]}: no-op ({error})")
            continue
        except state.LedgerConflictError:
            print(f"manual {finding_id[:12]}: no-op (the knowledge ledger moved; the next pass re-decides)")
            continue
        if proof is not None:
            try:
                apply_proof(None, finding_id, proof, manual=True)
            except state.LedgerConflictError:
                print(f"manual {finding_id[:12]}: no-op (the knowledge ledger moved; the next pass re-decides)")
                continue
            except control.FactsUnavailable as error:
                print(
                    f"manual {finding_id[:12]}: no-op (proof unavailable during application ({error}); "
                    "the next pass re-decides)"
                )
                continue

    # Even an empty result is published: the trusted reconciler must be able to
    # distinguish "no durable resolution" from a missing or unreadable artifact.
    _publish_resolution_evidence(configuration, reconciled_pr_numbers)
    if reconciled_pr_numbers:
        # ADR 0039 L7: this resolver still holds no `actions: write` and makes no
        # privileged call. It only publishes the affected PR identities in an
        # authenticated artifact after the signed knowledge append and verified
        # thread resolution. The trusted completion event is the wake-up; the
        # 5-minute sweep remains bounded recovery.
        numbers = "\n".join(str(number) for number in sorted(reconciled_pr_numbers))
        _output(resolved_pr_numbers=numbers)
        print(
            f"issue-agent resolver published identities for PR #{numbers.replace(chr(10), ', ')}; "
            "explicit bounded recovery remains available"
        )
    elif resolved:
        print("all resolved findings were already durable; explicit bounded recovery remains available")
    return 0 if resolved or arguments.issue else EXIT_NOOP


def cmd_resume_bind(configuration: control.Configuration, arguments: argparse.Namespace) -> int:
    control_sha = control.bind_resume(
        github=_github(configuration),
        configuration=configuration,
        store=_store(configuration, authenticated=True),
        signing_key=_ed25519(STATE_SIGNING_KEY_ENV),
        writer=_writer("bind", "resume-bind"),
        issue=arguments.issue,
        authorization_id=arguments.authorization_id,
        stage=arguments.stage,
        nonce=arguments.nonce,
        clock=_now,
    )
    _output(control_sha=control_sha)
    return 0


# --- authorize (T1) ---------------------------------------------------------------------------------------

#: ADR 0041 F8: the Issue event listing is read to its end within this bound, or arming is indefinite.
ISSUE_EVENT_PAGES: Final = 10


def _export_public_trust(configuration: control.Configuration) -> None:
    """Point the existing env-configured constructors at the pinned public trust material only."""

    environment = {
        "HUNTER_ISSUE_AGENT_REPOSITORY": configuration.repository,
        "HUNTER_ISSUE_AGENT_OWNER_LOGIN": configuration.owner_login,
        "HUNTER_ISSUE_AGENT_AUTHORIZATION_VERIFYING_KEY": configuration.authorization_verifying_key,
        "HUNTER_PROMPT_AUTOMATION_VERIFYING_KEY": configuration.prompt_verifying_key,
        "HUNTER_SOURCE_HANDLING_VERIFICATION_KEY": configuration.source_handling.verification_key,
        "HUNTER_SOURCE_HANDLING_VERIFICATION_KEY_SHA256": configuration.source_handling.verification_key_sha256,
        "HUNTER_SOURCE_HANDLING_GENESIS_RULE_SHA256": configuration.source_handling.genesis_rule_sha256,
    }
    os.environ.update(environment)


def _authorize_dependencies(
    configuration: control.Configuration, github: control.GitHubRest, *, repository_checkout: Path | None = None
) -> Any:
    import hunter_issue_agent_provisioner as provisioner

    from hunter.automation.issue_agent_execution import IssueAgentAuthorizationVerifier
    from hunter.evidence_intelligence import source_handling_provenance
    from hunter.evidence_intelligence.smart_prompt_routing import PromptAutomationVerifier
    from hunter.evidence_intelligence.source_handling_persistence import (
        SourceHandlingOperatorRoot,
    )

    def provision(signed: Any, database: Path) -> object:
        os.environ[source_handling_provenance.EVIDENCE_DATABASE_ENV] = str(database)
        source_handling_provenance._production_view = None  # bind the resolver to this job's materialized store
        return provisioner.provision_issue_authority(provisioner.ProvisionerConfiguration.from_environment(), signed)

    def open_pull_request(issue: int) -> bool:
        listing = control.definitive(github.get(f"/repos/{configuration.repository}/pulls?state=open&per_page=100"))
        if not isinstance(listing, list):
            raise control.FactsUnavailable("pull request listing missing")
        return any(str((pr.get("head") or {}).get("ref", "")).startswith(f"issue-{issue}-") for pr in listing)

    def active_lifecycles() -> int:
        workflow = Path(control.LIFECYCLE_WORKFLOW).name
        listing = control.definitive(
            github.get(f"/repos/{configuration.repository}/actions/workflows/{workflow}/runs?status=in_progress")
        )
        if not isinstance(listing, Mapping):
            raise control.FactsUnavailable("run listing missing")
        return max(int(listing.get("total_count", 0)) - 1, 0)  # this run is one of them

    def issue_label_events(issue: int) -> list[Mapping[str, Any]]:
        """ADR 0041 F8: every event of the Issue, read to its end; an incomplete listing is indefinite."""
        events: list[Mapping[str, Any]] = []
        for page in range(1, ISSUE_EVENT_PAGES + 1):
            listing = control.definitive(
                github.get(f"/repos/{configuration.repository}/issues/{issue}/events?per_page=100&page={page}")
            )
            if not isinstance(listing, list):
                raise control.FactsUnavailable("issue event listing missing")
            events.extend(item for item in listing if isinstance(item, Mapping))
            if len(listing) < 100:
                return events
        raise control.FactsUnavailable("issue event listing exceeds its bound")

    def execution_contract_comment(comment_id: int) -> Mapping[str, Any]:
        """Read only the exact authorized comment with the existing authenticated role client.

        The signed Issue reference and the canonical resolver own the source,
        owner, Issue and body-digest checks. No discovery, alternate source or
        fallback is permitted here; absent/indefinite/unshaped reads refuse.
        """
        if type(comment_id) is not int or comment_id <= 0 or github.repository != configuration.repository:
            raise control.FactsUnavailable("related execution contract comment identity is invalid")
        value = control.definitive(github.get(f"/repos/{configuration.repository}/issues/comments/{comment_id}"))
        if not isinstance(value, Mapping) or type(value.get("id")) is not int or value["id"] != comment_id:
            raise control.FactsUnavailable("related execution contract comment unavailable or identity differs")
        return value

    run_id, _, control_sha = _run_context()
    capacity = _runtime_capacity_evidence(configuration)
    operator = configuration.source_handling
    return authorize.AuthorizeDependencies(
        repository=configuration.repository,
        repository_id=configuration.repository_id,
        owner_login=configuration.owner_login,
        issuer_verifier=IssueAgentAuthorizationVerifier.from_environment(),
        prompt_verifier=PromptAutomationVerifier.from_environment(),
        source_handling_verification_key=bytes.fromhex(operator.verification_key),
        source_handling_operator_root=SourceHandlingOperatorRoot(
            genesis_rule_sha256=operator.genesis_rule_sha256,
            verification_key_sha256=operator.verification_key_sha256,
        ),
        provenance_resolver=source_handling_provenance.production_provenance_resolver,
        provision=provision,
        trust=configuration.trust,
        ledger_provenance=control.run_provenance(github, configuration),
        state_signing_key=_ed25519(STATE_SIGNING_KEY_ENV),
        handoff_recipient=configuration.handoff_recipient,
        fallback_handoff_recipient=getattr(configuration, "fallback_handoff_recipient", None),
        issue_label_events=issue_label_events,
        open_issue_agent_pull_request=open_pull_request,
        active_lifecycles=active_lifecycles,
        compiler_identity_sha256=authorize.compiler_identity(
            control_sha=control_sha, checkout=repository_checkout or Path.cwd()
        ),
        repository_checkout=repository_checkout or Path.cwd(),
        knowledge_overlay=_knowledge_overlay(configuration, github),
        execution_contract_comment=execution_contract_comment,
        runtime_capacity=capacity,
    )


def _knowledge_overlay(configuration: control.Configuration, github: control.GitHubRest) -> list[dict[str, Any]]:
    return knowledge.overlay_families(_knowledge_view(configuration, github))


def _authorize_context() -> Any:
    run_id, attempt, control_sha = _run_context()
    return authorize.RunContext(
        workflow_path=control.LIFECYCLE_WORKFLOW,
        run_id=run_id,
        run_attempt=attempt,
        control_sha=control_sha,
        recorded_at=os.environ.get("HUNTER_ISSUE_AGENT_RECORDED_AT") or _timestamp(),
    )


def _require_anchors(configuration: control.Configuration, github: control.GitHubRest, issue: int) -> None:
    from hunter.automation.issue_agent_source_handling_store import SOURCE_HANDLING_LEDGER_REF

    control.require_anchor(github, configuration, state.ledger_ref(issue))
    control.require_anchor(github, configuration, SOURCE_HANDLING_LEDGER_REF)


def cmd_source_handling_bootstrap(configuration: control.Configuration, _arguments: argparse.Namespace) -> int:
    """One-shot S6 bootstrap of ADR 0038, recovering any valid interrupted prefix.

    Everything this job can observe outside the closed refusal vocabulary is translated here, so the
    owner-dispatched run always ends in a bounded code and never in a traceback.
    """
    from hunter.evidence_intelligence.source_handling_persistence import SourceHandlingBlockedError

    try:
        return _source_handling_bootstrap(configuration)
    except (control.ControlRefused, LifecycleRefused):
        raise
    except (state.LedgerCorruptError, state.LedgerSchemaError) as error:
        raise control.Frozen("STATE_CORRUPT", str(error)) from None
    except state.LedgerError:
        raise control.FactsUnavailable(
            "the Source Handling ledger could not be read or advanced; re-dispatch the bootstrap"
        ) from None
    except OSError:
        # A local workspace creation/storage failure (for example a full or
        # unavailable temporary filesystem) is operational, never a trust
        # decision, so it becomes the same bounded re-dispatch refusal. The
        # OS error payload is deliberately not carried.
        raise control.FactsUnavailable(
            "the Source Handling workspace could not be prepared; re-dispatch the bootstrap"
        ) from None
    except sqlite3.OperationalError:
        # SQLite open/setup/replay storage failures are operational too and
        # must not surface a raw traceback; the error payload is not carried.
        raise control.FactsUnavailable(
            "the Source Handling store could not be read or advanced; re-dispatch the bootstrap"
        ) from None
    except SourceHandlingBlockedError as error:
        raise LifecycleRefused("SOURCE_HANDLING_BLOCKED", str(error)) from None


def _source_handling_bootstrap(configuration: control.Configuration) -> int:
    import tempfile

    import bootstrap_source_handling_authority as bootstrap

    from hunter.automation import issue_agent_source_handling_store as sh
    from hunter.evidence_intelligence.source_handling_persistence import (
        SourceHandlingOperatorRoot,
        SqliteSourceHandlingAuthorityReadView,
    )
    from hunter.evidence_intelligence.source_handling_provenance import production_provenance_resolver

    _export_public_trust(configuration)
    github = _github(configuration)

    def canonical_bootstrap(target: Path) -> tuple[Any, list[Any]]:
        try:
            return sh.capture(target, lambda: bootstrap.bootstrap_authority(str(target)))
        except ValueError as error:
            raise LifecycleRefused("MISSING_CONFIGURATION", str(error)) from None

    store = _store(configuration, authenticated=True)
    # Creation-aware S6 bootstrap: GitHub cannot return branch-applied rules for a ref that does not
    # exist.  Existing refs always take the strict path.  A first creation may proceed only after the
    # pinned namespace ruleset is verified and absence is observed through the authenticated store; the
    # newly-created ref is then required to pass the normal strict branch-applied verification below.
    bootstrap_head = store.ref_head(sh.SOURCE_HANDLING_LEDGER_REF)
    try:
        if bootstrap_head is None:
            control.require_anchor_ruleset(github, configuration, sh.SOURCE_HANDLING_LEDGER_REF)
        else:
            control.require_anchor(github, configuration, sh.SOURCE_HANDLING_LEDGER_REF)
    except ValueError:
        raise control.Frozen(
            "ANCHOR_INTEGRITY_FAILED", "the bootstrap target ref is outside the anchored state namespace"
        ) from None
    provenance = control.run_provenance(github, configuration)
    operator_root = SourceHandlingOperatorRoot(
        genesis_rule_sha256=configuration.source_handling.genesis_rule_sha256,
        verification_key_sha256=configuration.source_handling.verification_key_sha256,
    )
    with tempfile.TemporaryDirectory(prefix="hunter-sh-bootstrap-") as root:
        root = Path(root)
        database = root / "evidence.sqlite"
        head, entries = store.read_files(sh.SOURCE_HANDLING_LEDGER_REF, frozenset({"record.json", "delta.json"}))
        if entries:
            position = sh.materialize(
                store,
                database,
                trust=configuration.trust,
                provenance=provenance,
                verification_public_key=bytes.fromhex(configuration.source_handling.verification_key),
                operator_root=operator_root,
            )
        else:
            position = sh.LedgerPosition()

        # Run the canonical bootstrap against the verified prefix. If a previous run stopped after one
        # transaction, capture emits only the missing canonical transactions; a complete ledger emits none.
        outcome, transactions = canonical_bootstrap(database)
        if outcome.get("status") not in {"bootstrapped", "already-provisioned"}:
            raise LifecycleRefused("SOURCE_HANDLING_BLOCKED", "canonical bootstrap did not reach a complete state")
        if (
            outcome.get(bootstrap.VERIFICATION_KEY_ENV) != configuration.source_handling.verification_key
            or outcome.get(bootstrap.VERIFICATION_KEY_SHA256_ENV)
            != configuration.source_handling.verification_key_sha256
            or outcome.get(bootstrap.GENESIS_RULE_SHA256_ENV) != configuration.source_handling.genesis_rule_sha256
        ):
            raise LifecycleRefused(
                "SOURCE_HANDLING_BLOCKED", "bootstrap signing key or genesis does not match pinned trust roots"
            )
        writer = _writer(
            "source-handling-bootstrap", "source-handling-bootstrap", control.SOURCE_HANDLING_BOOTSTRAP_WORKFLOW
        )
        if transactions:
            signing_key = _ed25519(STATE_SIGNING_KEY_ENV)
            if state.public_key_id(signing_key.public_key()) not in configuration.trust.state_keys:
                # A syntactically valid key that the trust roots do not pin would sign and durably append an
                # unrecoverable first record, and the later replay verification could only report STATE_CORRUPT
                # after the write. Refuse before any durable write so the ref never appears.
                raise LifecycleRefused(
                    "MISSING_CONFIGURATION",
                    f"{STATE_SIGNING_KEY_ENV} is not pinned by the trust roots; refusing to write an unusable "
                    "ledger record",
                )
            first, *remaining = transactions
            position = sh.publish(
                store,
                position,
                [first],
                signing_key=signing_key,
                recorded_by=writer.recorded_by(),
                recorded_at=_timestamp(),
                repository_id=configuration.repository_id,
            )
            # The creation exception is exactly one CAS.  The ref now exists, so branch-applied protection
            # must be proven before any later bootstrap transaction can become durable.
            control.require_anchor(github, configuration, sh.SOURCE_HANDLING_LEDGER_REF)
            if remaining:
                position = sh.publish(
                    store,
                    position,
                    remaining,
                    signing_key=signing_key,
                    recorded_by=writer.recorded_by(),
                    recorded_at=_timestamp(),
                    repository_id=configuration.repository_id,
                )

        replay = root / "replay.sqlite"
        verified = sh.materialize(
            store,
            replay,
            trust=configuration.trust,
            provenance=provenance,
            verification_public_key=bytes.fromhex(configuration.source_handling.verification_key),
            operator_root=operator_root,
        )
        # Completeness is semantic, not merely "non-empty": the canonical bootstrap must now be idempotent.
        check, remaining = canonical_bootstrap(replay)
        if check.get("status") != "already-provisioned" or remaining:
            raise LifecycleRefused("SOURCE_HANDLING_BLOCKED", "anchored bootstrap is valid but incomplete")
        # Force the canonical ADR 0036 read path to authenticate root/history signatures before success.
        SqliteSourceHandlingAuthorityReadView(
            replay,
            verification_public_key=bytes.fromhex(configuration.source_handling.verification_key),
            operator_root=operator_root,
            provenance_resolver=production_provenance_resolver,
        )
        if verified.head != position.head or verified.snapshot_sha256 != position.snapshot_sha256:
            raise LifecycleRefused("SOURCE_HANDLING_BLOCKED", "bootstrap replay does not match the published ledger")
    print(f"source-handling bootstrap: complete and verified at {position.head}")
    return 0


def cmd_authorize_prepare(configuration: control.Configuration, arguments: argparse.Namespace) -> int:
    import hunter_issue_agent_trigger as trigger

    _run_context()
    document: bytes | None = None
    if (arguments.event is None) == (arguments.document is None):
        raise LifecycleRefused("MISSING_CONFIGURATION", "authorize-prepare takes exactly one authorization source")
    if arguments.document is not None:
        # ADR 0039 L4: the remediation document was already minted and signed by the reconcile job with K_AUTH.
        # This job re-verifies that signature and never re-mints, so a dispatch can never be a second issuer.
        from hunter.automation.issue_agent_execution import SignedIssueAgentAuthorization

        document = Path(arguments.document).read_bytes()
        try:
            authorization = SignedIssueAgentAuthorization.from_json(document).authorization
        except Exception:
            raise LifecycleRefused("TRANSPORT_INTEGRITY_FAILED", "the remediation document does not parse") from None
    else:
        event = json.loads(Path(arguments.event).read_bytes())
        authorization = trigger.authorize_event(
            event, expected_repository=configuration.repository, owner_login=configuration.owner_login
        )
    # The existing Authorizer signs an authenticated owner scope decision
    # without creating a dispatch, ledger execution, model run or Writer.
    # An exact old-branch scope cannot be used as a new execution target.
    from hunter.automation.workspace_provisioning import (
        _SCOPE_TRANSITION_PREFIX,
        verify_scope_transition_authorization,
    )

    scope_transition = _SCOPE_TRANSITION_PREFIX in authorization.issue_body
    if not scope_transition and not fallback_policy.hosted_issue_primary_is_permitted():
        raise LifecycleRefused("EXECUTOR_RETIRED", "the configured executor was retired by the owner")
    if document is None:
        document = (
            trigger.sign_authorization(
                authorization, signing_key=trigger.load_signing_key(_secret(trigger.SIGNING_KEY_ENV))
            )
            .to_json()
            .encode("utf-8")
        )
    if scope_transition:
        if (
            arguments.event is None
            or os.environ.get("GITHUB_REF") != "refs/heads/main"
            or os.environ.get("GITHUB_EVENT_NAME") != "issues"
            or os.environ.get("GITHUB_ACTOR") != configuration.owner_login
        ):
            raise LifecycleRefused("NOT_ELIGIBLE", "scope transition needs the owner's protected label event")
        approval, _ = verify_scope_transition_authorization(
            document,
            repository=configuration.repository,
            owner_login=configuration.owner_login,
            verifying_key=configuration.authorization_verifying_key,
        )
        if approval["control_sha"] != os.environ.get("GITHUB_SHA"):
            raise LifecycleRefused("NOT_ELIGIBLE", "scope transition control SHA differs")
        out = Path(arguments.out_dir)
        out.mkdir(parents=True, exist_ok=True)
        (out / "scope-authorization.json").write_bytes(document)
        _output(scope_transition="true")
        print("Owner scope transition authenticated; no execution or grant issued")
        return 0
    _export_public_trust(configuration)
    github = _github(configuration)
    _require_anchors(configuration, github, authorization.issue_number)
    out = Path(arguments.out_dir)
    out.mkdir(parents=True, exist_ok=True)
    context = _authorize_context()
    fallback_path = out / "fallback.sealed"
    fallback_path.unlink(missing_ok=True)
    prepared, sealed = authorize.prepare(
        document,
        dependencies=_authorize_dependencies(
            configuration,
            github,
            repository_checkout=Path(getattr(arguments, "checkout", None) or Path.cwd()).resolve(),
        ),
        context=context,
        state_store=_store(configuration, authenticated=True),
        source_handling_store=_store(configuration, authenticated=True),
        workdir=out / "work",
        fallback_sink=(
            None if getattr(configuration, "fallback_handoff_recipient", None) is None else fallback_path.write_bytes
        ),
    )
    (out / "handoff.sealed").write_bytes(sealed)
    (out / "prepared.json").write_text(prepared.to_json(), encoding="utf-8")
    (out / "recorded_at").write_text(context.recorded_at, encoding="utf-8")
    # Smallest secure bridge: publish a K_AUTH-signed dispatch request as a
    # GitHub message-carrier. Mac worker verifies K_AUTH signature with repo-
    # pinned authorization key; Mac grant signing key stays on Mac only.
    dispatch_path = out / "dispatch.comment"
    dispatch_path.unlink(missing_ok=True)
    checkpoint = os.environ.get("HUNTER_WORKSPACE_CHECKPOINT", "")
    auth_key_hex = os.environ.get(trigger.SIGNING_KEY_ENV, "")
    if not checkpoint:
        raise LifecycleRefused(
            "MISSING_CONFIGURATION",
            "HUNTER_WORKSPACE_CHECKPOINT is required for workspace grant dispatch; "
            "configure the canonical trusted checkpoint in the authorize environment",
        )
    if not auth_key_hex:
        raise LifecycleRefused(
            "MISSING_CONFIGURATION",
            f"{trigger.SIGNING_KEY_ENV} is required to sign the workspace grant dispatch",
        )

    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    from hunter.automation.issue_agent_execution import SignedIssueAgentAuthorization, derive_execution_target
    from hunter.automation.workspace_grant_dispatch import WorkspaceGrantDispatchRequest, sign_dispatch_request
    from hunter.automation.workspace_grant_dispatch import comment_body as dispatch_body

    signed_auth = SignedIssueAgentAuthorization.from_json(document)
    target = derive_execution_target(signed_auth)
    req = WorkspaceGrantDispatchRequest(
        repository=configuration.repository,
        issue=target.issue_number,
        authorization_id=target.authorization_id,
        ledger_identity=state.ledger_ref(target.issue_number),
        run_id=context.run_id,
        run_attempt=context.run_attempt,
        workflow_path=context.workflow_path,
        control_sha=context.control_sha,
        base_sha=target.base_sha,
        authorized_branch=target.branch,
        checkpoint=checkpoint,
    )
    dispatch_doc = sign_dispatch_request(
        req, signing_key=Ed25519PrivateKey.from_private_bytes(bytes.fromhex(auth_key_hex))
    )
    dispatch_path.write_text(dispatch_body(dispatch_doc), encoding="utf-8")
    _output(
        authorization_id=prepared.authorization_id,
        issue=prepared.issue_number,
        handoff_artifact=state.handoff_artifact_name(prepared.authorization_id),
        fallback_handoff_artifact=(
            state.fallback_handoff_artifact_name(prepared.authorization_id) if fallback_path.exists() else ""
        ),
        dispatch_comment=str(dispatch_path) if dispatch_path.exists() else "",
    )
    return 0


def _uploaded(configuration: control.Configuration, github: Any, artifact_id: int) -> authorize.UploadedArtifact:
    # GitHub may briefly return 404 for a just-finalized Actions artifact.
    # Retry only a definitive absence, never an indefinite API read or a malformed response.
    path = f"/repos/{configuration.repository}/actions/artifacts/{artifact_id}"
    for attempt in range(3):
        item = control.definitive(github.get(path))
        if item is not None:
            break
        if attempt < 2:
            time.sleep(1 + attempt)
    if not isinstance(item, Mapping):
        raise LifecycleRefused("TRANSPORT_INTEGRITY_FAILED", "the uploaded handoff artifact is not readable back")
    return authorize.UploadedArtifact(
        run_id=int((item.get("workflow_run") or {}).get("id", 0)),
        artifact_id=int(item["id"]),
        name=str(item.get("name")),
        artifact_digest=str(item.get("digest") or ""),
        expired=bool(item.get("expired")),
    )


def cmd_authorize_commit(configuration: control.Configuration, arguments: argparse.Namespace) -> int:
    run_id, _, _ = _run_context()
    _export_public_trust(configuration)
    out = Path(arguments.out_dir)
    os.environ["HUNTER_ISSUE_AGENT_RECORDED_AT"] = (out / "recorded_at").read_text(encoding="utf-8")
    prepared = authorize.Prepared.from_json((out / "prepared.json").read_bytes())
    github = _github(configuration)
    _require_anchors(configuration, github, prepared.issue_number)
    uploaded = _uploaded(configuration, github, arguments.artifact_id)
    fallback_id = getattr(arguments, "fallback_artifact_id", None)
    head = authorize.commit(
        prepared,
        uploaded=uploaded,
        fallback_uploaded=None if fallback_id is None else _uploaded(configuration, github, fallback_id),
        dependencies=_authorize_dependencies(configuration, github),
        context=_authorize_context(),
        state_store=_store(configuration, authenticated=True),
        source_handling_store=_store(configuration, authenticated=True),
    )
    dispatch_comment = out / "dispatch.comment"
    if not dispatch_comment.exists():
        raise LifecycleRefused(
            "MISSING_CONFIGURATION",
            "workspace grant dispatch comment missing; authorize-prepare must produce it before commit",
        )
    from hunter.automation.workspace_grant_dispatch import _PREFIX
    from hunter.automation.workspace_grant_transport import publish_signed_dispatch_comment

    body = dispatch_comment.read_text(encoding="utf-8")
    if not body.startswith(_PREFIX):
        raise LifecycleRefused("TRANSPORT_INTEGRITY_FAILED", "dispatch comment malformed")
    # Rewrap as raw document for publisher helper by decoding the comment body.
    import base64

    document = base64.b64decode(body[len(_PREFIX) :], validate=True)
    publish_signed_dispatch_comment(
        repository=configuration.repository,
        issue=prepared.issue_number,
        token=os.environ.get("GITHUB_TOKEN", ""),
        document=document,
    )
    print(f"AUTHORIZED {prepared.authorization_id} at {head}")
    return 0


# --- role jobs -----------------------------------------------------------------------------------------------


def _view(
    configuration: control.Configuration,
    issue: int,
    authorization_id: str,
    access: roles.LedgerAccess | None = None,
) -> state.AuthorizationView:
    access = access or _ledger_access(configuration)
    _, entries = access.store.read(issue)
    view = state.verify_chain(
        [entry.record for entry in entries],
        repository_id=configuration.repository_id,
        issue_number=issue,
        trust=configuration.trust,
        provenance=access.provenance,
        indexes=[entry.index for entry in entries],
    )
    if view.active != authorization_id:
        raise LifecycleRefused("STATE_CORRUPT", "the authorization is not the Issue's active authorization")
    return view.authorizations[authorization_id]


def cmd_bound(configuration: control.Configuration, arguments: argparse.Namespace) -> int:
    """Artifact ids and outcome names derived only from the ledger (consumers download by bound id)."""

    view = _view(configuration, arguments.issue, arguments.authorization_id)
    values: dict[str, object] = {
        "handoff_artifact_id": view.binding("handoff_artifact")["artifact_id"],
        "handoff_run_id": view.binding("handoff_artifact")["run_id"],
        "control_sha": view.binding("control_sha"),
    }
    fallback = view.evidence[state.AUTHORIZED].get("fallback")
    if fallback is not None:
        values["fallback_handoff_artifact_id"] = fallback["handoff_artifact"]["artifact_id"]
        values["fallback_handoff_run_id"] = fallback["handoff_artifact"]["run_id"]
    checkpoint = view.latest_stage_checkpoint
    if checkpoint is not None:
        artifact = checkpoint["checkpoint_artifact"]
        values.update(checkpoint_artifact_id=artifact["artifact_id"], checkpoint_run_id=artifact["run_id"])
    if state.RESULT_BOUND in view.evidence:
        artifact = view.evidence[state.RESULT_BOUND]["result_artifact"]
        values.update(result_artifact_id=artifact["artifact_id"], result_run_id=artifact["run_id"])
    for stage in state.RESUME_STAGES:
        attempt = (view.resume_attempts or {}).get(stage, 0) + 1
        values[f"{stage}_outcome"] = control.outcome_artifact_name(view.authorization_id, stage, attempt)
    _output(**values)
    return 0


MODEL_TAIL_OPTION = "--model-argv"


def _model_command(tail: Sequence[str]) -> tuple[str, ...]:
    """The model command exactly as given after ``--model-argv``.

    One leading ``--`` is the conventional end-of-options separator and is not part of the command; every other word,
    including later ``--`` and options such as ``--model``, is forwarded unchanged.
    """

    command = tuple(tail[1:] if tail[:1] == ["--"] else tail)
    if not command or not command[0].strip():
        raise LifecycleRefused("MISSING_CONFIGURATION", "execute requires a model command after --model-argv")
    return command


def parse_arguments(argv: Sequence[str] | None = None) -> argparse.Namespace:
    """Parse the lifecycle command line; the model command after ``--model-argv`` never reaches argparse.

    The first ``--model-argv`` word splits the line: the head is parsed as lifecycle options, the tail is the downstream
    model command, forwarded verbatim. Argparse therefore cannot reinterpret or abbreviate the tail's own options, and
    ``--model-argv`` is accepted for ``execute`` only. A missing or empty tail is refused.
    """

    words = list(sys.argv[1:] if argv is None else argv)
    tail: list[str] | None = None
    if MODEL_TAIL_OPTION in words:
        boundary = words.index(MODEL_TAIL_OPTION)
        words, tail = words[:boundary], words[boundary + 1 :]
    parser = _parser()
    arguments = parser.parse_args(words)
    if arguments.command == "execute":
        if tail is None:
            parser.error(f"execute requires {MODEL_TAIL_OPTION} COMMAND [ARGS...]")
        try:
            arguments.model_argv = _model_command(tail)
        except LifecycleRefused as refusal:
            parser.error(str(refusal))
    elif tail is not None:
        parser.error(f"{MODEL_TAIL_OPTION} is valid only for execute")
    return arguments


def _executor_model_secrets(model_argv: Sequence[str], model_key_name: str) -> dict[str, str]:
    """ChatGPT Codex carries no API key; explicitly free Kilo models are keyless too.

    Codex is admitted only through the attested Mac port, whose launcher enforces ChatGPT login. Other paid,
    unknown and legacy providers retain their credential requirement.
    """
    if len(model_argv) == 4 and roles._is_codex_exec(model_argv) and model_argv[2] == "--model":
        if model_key_name:
            raise LifecycleRefused("MISSING_CONFIGURATION", "ChatGPT Codex must not carry a provider API key")
        return {}
    if (
        len(model_argv) == 4
        and Path(model_argv[0]).name == "kilo"
        and model_argv[1:3] == ("run", "--model")
        and model_argv[3].startswith("kilo/")
        and (model_argv[3].endswith(":free") or model_argv[3] == "kilo/kilo-auto/free")
    ):
        return {}
    if not model_key_name:
        raise LifecycleRefused("MISSING_CONFIGURATION", "a valid model key name is required")
    return {model_key_name: _secret(MODEL_KEY_ENV)}


@contextmanager
def _primary_executor_isolation(
    model_argv: Sequence[str], workroot: Path, checkout: Path
) -> Iterator[tuple[roles.Isolation, Path]]:
    """Reuse the existing Mac launcher for a direct primary; never the host sudo adapter for Codex."""
    if roles._is_codex_exec(model_argv):
        from hunter.automation.issue_agent_mac_fallback import WORK_ROOT, MacCodexIsolation

        if workroot.resolve() != WORK_ROOT:
            raise roles.RoleRefused("EXECUTION_NOT_STARTED", "Codex requires the pinned Mac workroot")
        isolation = MacCodexIsolation(checkout)
        private = WORK_ROOT / secrets.token_hex(16)
        private.mkdir(mode=0o700)
        try:
            isolation.attest(private)  # pinned bytes and live denials before X_EXEC is read
            yield isolation, private
        finally:
            isolation.stop()  # includes refusal before run_executor's own stop boundary
    else:
        from hunter.automation.issue_agent_kilo_container import KiloContainerIsolation

        port: roles.Isolation = (
            KiloContainerIsolation(Path(__file__).resolve().parent / "issue_agent")
            if roles._is_kilo_run(model_argv)
            else roles.SudoIsolation(ISOLATION_USER)
        )
        yield port, workroot


def cmd_execute(configuration: control.Configuration, arguments: argparse.Namespace) -> int:
    from hunter.evidence_intelligence.smart_prompt_routing import PromptAutomationVerifier

    run_id, attempt, control_sha = _run_context()
    runtime_capacity = _runtime_capacity_evidence(configuration, argv=tuple(arguments.model_argv))
    # Issue #772: consume the job-scoped read credential inside this trusted process,
    # before constructing or launching any untrusted model/container process.
    grant_transport_token = os.environ.get(PROVENANCE_TOKEN_ENV, "").strip()
    access = _ledger_access(configuration)
    os.environ["HUNTER_PROMPT_AUTOMATION_VERIFYING_KEY"] = configuration.prompt_verifying_key
    model_secrets = _executor_model_secrets(tuple(arguments.model_argv), arguments.model_key_name)
    probe = None
    if getattr(configuration, "fallback_handoff_recipient", None) is not None and model_secrets:
        from hunter.automation.issue_agent_provider_probe import KILO_PROBE_URL, probe_provider

        key = next(iter(model_secrets.values()))
        probe = lambda: probe_provider(KILO_PROBE_URL, api_key=key)  # noqa: E731 - trusted step, no model input
    # Issue #575: optional hosted receipt admission is fail-closed and
    # ledger-bound; this does not replace the canonical authorization ledger.
    grant_file = os.environ.get("HUNTER_WORKSPACE_GRANT_FILE", "")
    grant_checkpoint = os.environ.get("HUNTER_WORKSPACE_CHECKPOINT", "")
    if any((grant_file, grant_checkpoint, configuration.workspace_grant_verifying_key)):
        if configuration.workspace_grant_verifying_key is None:
            raise LifecycleRefused("WORKSPACE_AUTHORITY_MISMATCH", "incomplete hosted grant admission")

        from hunter.automation.workspace_grant_handoff import verify_grant_handoff
        from hunter.automation.workspace_grant_transport import await_verified_grant, fetch_issue_grant_comments

        try:
            bound = roles._authorization(access, arguments.issue, arguments.authorization_id)
            authorized = bound.evidence[state.AUTHORIZED]
            if not grant_checkpoint:
                from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

                from hunter.automation.workspace_grant_dispatch import select_dispatch_checkpoint

                comments = fetch_issue_grant_comments(
                    repository=configuration.repository, issue=arguments.issue, token=grant_transport_token
                )
                grant_checkpoint = select_dispatch_checkpoint(
                    comments,
                    verification_key=Ed25519PublicKey.from_public_bytes(
                        bytes.fromhex(configuration.authorization_verifying_key)
                    ),
                    repository=configuration.repository,
                    issue=arguments.issue,
                    authorization_id=arguments.authorization_id,
                    run_id=run_id,
                    run_attempt=attempt,
                    control_sha=control_sha,
                    base_sha=authorized["base_sha"],
                    authorized_branch=authorized["execution_branch"],
                    ledger_identity=state.ledger_ref(arguments.issue),
                )
            binding = dict(
                verification_key=configuration.workspace_grant_verifying_key,
                authorization_id=arguments.authorization_id,
                run_id=run_id,
                run_attempt=attempt,
                repository=configuration.repository,
                issue=arguments.issue,
                branch=authorized["execution_branch"],
                base_sha=authorized["base_sha"],
                checkpoint=grant_checkpoint,
            )
            if grant_file:
                verify_grant_handoff(Path(grant_file).read_bytes(), **binding)
            else:
                await_verified_grant(token=grant_transport_token, **binding)
        except (OSError, ValueError, KeyError, TypeError):
            raise LifecycleRefused("WORKSPACE_AUTHORITY_MISMATCH", "hosted grant admission refused") from None
    with _primary_executor_isolation(
        tuple(arguments.model_argv), Path(arguments.workroot), Path(arguments.checkout)
    ) as (isolation, workroot):
        outcome = roles.run_executor(
            issue=arguments.issue,
            authorization_id=arguments.authorization_id,
            context=roles.RoleContext(run_id, attempt),
            ledger=access,
            handoff_envelope=Path(arguments.handoff).read_bytes(),
            config=roles.ExecutorConfig(
                remote=_remote(configuration),
                model_argv=tuple(arguments.model_argv),
                model_public_env=roles.MODEL_PUBLIC_ENVIRONMENT,
                model_secret_env=model_secrets,
                handoff_key=_x25519(HANDOFF_KEY_ENV),
                result_recipient=configuration.result_recipient,
                prompt_verifier=PromptAutomationVerifier.from_environment(),
                provider_probe=probe,
                runtime_capacity=runtime_capacity,
                repository=configuration.repository,
            ),
            isolation=isolation,
            workroot=workroot,
        )
    if outcome.sealed_result is not None:
        Path(arguments.out).write_bytes(outcome.sealed_result)
    elif outcome.advisory_code:
        # Emit only an allowlisted, non-secret diagnostic; never model stdout.
        print(f"executor advisory: {outcome.advisory_code}")
    _output(
        advisory_code=outcome.advisory_code or "",
        sealed="true" if outcome.sealed_result else "false",
        result_artifact=state.result_artifact_name(arguments.authorization_id),
        stderr_category=outcome.stderr_category or "",
        probe_category=outcome.probe_category or "",
        canary_primary_refusals=str((outcome.canary_refusal or {}).get("primary_refusals", "")),
        canary_refusal_digest=str((outcome.canary_refusal or {}).get("refusal_digest", "")),
    )
    return 0


FALLBACK_DECISION_LABELS: Final = {
    "hunter-codex-fallback-approve": "approve",
    "hunter-codex-fallback-reject": "reject",
}


def cmd_fallback_decision(configuration: control.Configuration, arguments: argparse.Namespace) -> int:
    """ADR 0041 F1: the owner's explicit approval or rejection of a pending fallback, from the label event itself."""

    event = json.loads(Path(arguments.event).read_bytes())
    issue = event.get("issue") or {}
    label = (event.get("label") or {}).get("name")
    sender = (event.get("sender") or {}).get("login")
    if (
        event.get("action") != "labeled"
        or label not in FALLBACK_DECISION_LABELS
        or sender != configuration.owner_login
        or issue.get("pull_request") is not None
        or issue.get("state") != "open"
        or type(issue.get("number")) is not int
    ):
        raise LifecycleRefused("NOT_ELIGIBLE", "only the owner's label on an open Issue decides a fallback")
    decision = control.owner_decision(
        github=_github(configuration),
        configuration=configuration,
        store=_store(configuration, authenticated=True),
        signing_key=_ed25519(STATE_SIGNING_KEY_ENV),
        writer=_writer("owner-decision", "fallback-decision"),
        issue=int(issue["number"]),
        decision=FALLBACK_DECISION_LABELS[str(label)],
        clock=_now,
    )
    print(f"issue {issue['number']}: fallback {decision.action} {decision.code or decision.reason}".rstrip())
    return 0


def cmd_execute_fallback(configuration: control.Configuration, arguments: argparse.Namespace) -> int:
    """ADR 0041: the single admitted Codex fallback, on the attested Mac, through the unchanged executor role."""

    import secrets as _secrets

    from hunter.automation.issue_agent_mac_fallback import WORK_ROOT, MacCodexIsolation
    from hunter.evidence_intelligence.smart_prompt_routing import PromptAutomationVerifier

    run_id, attempt, _ = _run_context()
    if getattr(configuration, "fallback_handoff_recipient", None) is None:
        raise LifecycleRefused("MISSING_CONFIGURATION", "no fallback recipient is provisioned")
    access = _ledger_access(configuration)
    view = _view(configuration, arguments.issue, arguments.authorization_id, access)
    if view.state != state.FALLBACK_AUTHORIZED:
        raise roles.RoleRefused("EXECUTION_NOT_STARTED", "no signed FALLBACK_AUTHORIZED record on the ledger")
    os.environ["HUNTER_PROMPT_AUTOMATION_VERIFYING_KEY"] = configuration.prompt_verifying_key
    # ADR 0041 F1: anything refused before Codex is launched (no attestation, no owner sign-in, an expired device
    # code) ran no model. It is reported as such, so the request returns to pending for the owner's next approval.
    try:
        model_argv = ("codex", "exec", "--model", arguments.model)
        try:
            runtime_capacity = _runtime_capacity_evidence(configuration, argv=model_argv)
        except LifecycleRefused as refusal:
            raise roles.RoleRefused("EXECUTION_NOT_STARTED", "fallback runtime capacity evidence refused") from refusal
        isolation = MacCodexIsolation(Path(arguments.checkout))
        workroot = WORK_ROOT / _secrets.token_hex(16)
        workroot.mkdir(mode=0o700)
        _output(workroot_id=workroot.name)
        # Attest before the fallback key is even read: pinned bytes, principals, live denials.
        attestation = isolation.attest(workroot)
        outcome = roles.run_executor(
            issue=arguments.issue,
            authorization_id=arguments.authorization_id,
            context=roles.RoleContext(run_id, attempt),
            ledger=access,
            handoff_envelope=Path(arguments.handoff).read_bytes(),
            config=roles.ExecutorConfig(
                remote=_remote(configuration),
                model_argv=model_argv,
                model_public_env=roles.MODEL_PUBLIC_ENVIRONMENT,
                model_secret_env={},
                handoff_key=_x25519(FALLBACK_HANDOFF_KEY_ENV),
                result_recipient=configuration.result_recipient,
                prompt_verifier=PromptAutomationVerifier.from_environment(),
                runtime_capacity=runtime_capacity,
                repository=configuration.repository,
                stage_attestation_sha256=attestation,
            ),
            isolation=isolation,
            workroot=workroot,
            checkpoint_envelope=(
                Path(arguments.checkpoint).read_bytes()
                if getattr(arguments, "checkpoint", None) and Path(arguments.checkpoint).is_file()
                else None
            ),
        )
    except roles.RoleRefused as refusal:
        if refusal.code != "EXECUTION_NOT_STARTED":
            raise
        print("fallback executor advisory: FALLBACK_SESSION_NOT_STARTED", flush=True)
        _output(
            advisory_code="FALLBACK_SESSION_NOT_STARTED",
            sealed="false",
            result_artifact=state.fallback_result_artifact_name(arguments.authorization_id),
            attestation_sha256="",
        )
        return 0

    def persist(path: Path, data: bytes) -> None:
        with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as file:
            file.write(data)
            file.flush()
            os.fsync(file.fileno())

    if outcome.sealed_checkpoint is not None:
        # Keep the encrypted bytes outside the untrusted workspace and also
        # hand them to the existing artifact upload before workroot cleanup.
        checkpoint_out = getattr(arguments, "checkpoint_out", None)
        if not checkpoint_out:
            raise LifecycleRefused("MISSING_CONFIGURATION", "checkpoint output is required for staged delivery")
        _output(checkpoint_sealed="true")
        persist(workroot / "checkpoint.sealed", outcome.sealed_checkpoint)
        persist(Path(checkpoint_out), outcome.sealed_checkpoint)
    elif outcome.sealed_result is not None:
        if view.staged_execution:
            _output(sealed="true")
            persist(workroot / "result.sealed", outcome.sealed_result)
        Path(arguments.out).write_bytes(outcome.sealed_result)
    elif outcome.advisory_code:
        print(f"fallback executor advisory: {outcome.advisory_code}")
    _output(
        checkpoint_sealed="true" if outcome.sealed_checkpoint else "false",
        checkpoint_artifact=(
            state.stage_checkpoint_artifact_name(arguments.authorization_id, len(view.stage_checkpoints) + 1)
            if outcome.sealed_checkpoint
            else ""
        ),
        advisory_code=outcome.advisory_code or "",
        sealed="true" if outcome.sealed_result else "false",
        result_artifact=state.fallback_result_artifact_name(arguments.authorization_id),
        attestation_sha256=attestation,
        fallback_model=json.dumps(isolation.model, sort_keys=True, separators=(",", ":")) if isolation.model else "",
    )
    return 0


def _digest_files(paths: Sequence[str], *, extra: str = "") -> str:
    digest = hashlib.sha256()
    for name in paths:
        content = Path(name).read_bytes()
        digest.update(f"{name}\0{len(content)}\0".encode())
        digest.update(content)
    digest.update(extra.encode())
    return digest.hexdigest()


def _write_outcome(path: str, document: Mapping[str, Any]) -> None:
    Path(path).write_bytes(state.canonical_json(dict(document)))


def cmd_validate(configuration: control.Configuration, arguments: argparse.Namespace) -> int:
    github = _provenance_github(configuration)
    access = _ledger_access(configuration, github)
    view = _view(configuration, arguments.issue, arguments.authorization_id, access)
    try:
        receipt = roles.run_validator(
            issue=arguments.issue,
            authorization_id=arguments.authorization_id,
            repository=configuration.repository,
            ledger=access,
            result_envelope=Path(arguments.result).read_bytes(),
            result_key=_x25519(RESULT_KEY_ENV),
            trusted_repo=Path(arguments.trusted_repo),
            isolation_user=ISOLATION_USER,
            writer=configuration.writer,
            validation_definition=_digest_files(VALIDATION_DEFINITION_FILES),
            toolchain_sha256=_digest_files(TOOLCHAIN_FILES, extra=sys.version),
            remediation=_promotion_port(configuration, github),
        )
    except roles.RoleRefused as error:
        if error.code not in state.VALIDATION_REFUSAL_CODES:
            raise
        receipt = {
            "schema_version": roles.RECEIPT_SCHEMA_VERSION,
            "authorization_id": arguments.authorization_id,
            "execution_id": view.execution_id,
            "ciphertext_sha256": view.evidence[state.RESULT_BOUND]["result_artifact"]["ciphertext_sha256"],
            "verdict": "REFUSED",
            "code": error.code,
            **error.receipt_detail,
        }
    _write_outcome(arguments.out, receipt)
    print(f"validation {receipt['verdict']}")
    return 0


def _issue_gate(configuration: control.Configuration, github: control.GitHubRest, issue: int) -> Any:
    document = control.definitive(github.get(f"/repos/{configuration.repository}/issues/{issue}"))
    if not isinstance(document, Mapping):
        raise LifecycleRefused("PUBLICATION_UNAVAILABLE", "the Issue is not observable")
    labels = {str(label.get("name")) for label in document.get("labels") or [] if isinstance(label, Mapping)}
    return roles.IssueGate(
        open=document.get("state") == "open",
        is_pull_request="pull_request" in document,
        label_present="hunter-agent-execute" in labels,
        title_sha256=state.sha256_hex(str(document.get("title") or "").encode("utf-8")),
        body_sha256=state.sha256_hex(str(document.get("body") or "").encode("utf-8")),
    )


def _observe_hgcc_contract(repository: str) -> None:
    """HGCC-1 trusted publication boundary: the live ruleset contract must be completely observable, or refuse.

    ``bypass_actors`` is returned only to a credential with ruleset-level visibility, which ``GITHUB_TOKEN`` cannot
    hold. The dedicated read-only credential is read once, removed from this process's environment so no later
    subprocess (git push, PR calls) inherits it, and handed only to the observer subprocess, whose environment holds
    nothing else. There is no fallback to ``GITHUB_TOKEN`` or the publisher push token. Nothing the observer prints is
    forwarded: a refusal carries only a reason from a closed vocabulary.
    """

    from hunter_github_contract import DEFINITIVE_REASONS, REFUSAL_REASONS

    def refuse(reason: str) -> LifecycleRefused:
        message = f"HGCC-1 GitHub contract unavailable: {reason}"
        # Only a verdict on data actually received is definitive; an outage, a missing credential or an unclassified
        # failure stays transient and is bounded by the publication resume budget.
        if reason in DEFINITIVE_REASONS or reason == "OBSERVATION_INCOMPLETE":
            return PublicationContractRefused(message)
        return LifecycleRefused("PUBLICATION_UNAVAILABLE", message)

    token = os.environ.pop(HGCC_TOKEN_ENV, "").strip()
    if not token:
        raise refuse("READ_CREDENTIAL_MISSING")
    script = Path(__file__).resolve().with_name("hunter_github_contract.py")
    with tempfile.TemporaryDirectory(prefix="hunter-hgcc-") as home:
        environment = {
            "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
            "HOME": home,
            "GH_CONFIG_DIR": home,
            "GH_TOKEN": token,
            "GH_PROMPT_DISABLED": "1",
            "GH_NO_UPDATE_NOTIFIER": "1",
        }
        try:
            done = subprocess.run(  # noqa: S603 - fixed argv, minimal environment
                (sys.executable, str(script), repository),
                env=environment,
                capture_output=True,
                text=True,
                timeout=120,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            raise refuse("OBSERVATION_FAILED") from None
    if done.returncode != 0:
        prefix = "[HGCC-1] INDETERMINATE: "
        reasons = [line[len(prefix) :] for line in done.stderr.splitlines() if line.startswith(prefix)]
        raise refuse(reasons[-1] if reasons and reasons[-1] in REFUSAL_REASONS else "UNCLASSIFIED")
    try:
        contract = json.loads(done.stdout)
        rulesets = contract["rulesets"]
        complete = (
            contract["schema"] == "hgcc-1/v1"
            and contract["repository"] == repository
            and isinstance(rulesets, list)
            and bool(rulesets)
            and all(isinstance(item, dict) and isinstance(item.get("bypass_actors"), list) for item in rulesets)
        )
    except (ValueError, KeyError, TypeError):
        complete = False
    if not complete:
        raise refuse("OBSERVATION_INCOMPLETE")


def _refused_outcome(arguments: argparse.Namespace, code: str) -> int:
    _write_outcome(
        arguments.out,
        {
            "schema_version": control.OUTCOME_SCHEMA_VERSION,
            "authorization_id": arguments.authorization_id,
            "verdict": "REFUSED",
            "code": code,
        },
    )
    _output(refused="true")
    print(f"publication refused: {code}")
    return 0


def cmd_publish(configuration: control.Configuration, arguments: argparse.Namespace) -> int:
    try:
        _observe_hgcc_contract(configuration.repository)
    except PublicationContractRefused as error:
        return _refused_outcome(arguments, error.code)
    github = _github(configuration)
    open_pr = control.definitive(github.get(f"/repos/{configuration.repository}/pulls?state=open&per_page=100"))
    if not isinstance(open_pr, list):
        raise LifecycleRefused("PUBLICATION_UNAVAILABLE", "pull requests are not observable")
    token = _secret(PUSH_TOKEN_ENV)
    header = "AUTHORIZATION: basic " + base64.b64encode(f"x-access-token:{token}".encode()).decode()
    signing_key = Path(arguments.workroot) / "publisher-signing-key"
    signing_key.parent.mkdir(parents=True, exist_ok=True)
    signing_key.touch(mode=0o600)
    signing_key.write_text(_secret(PUBLISHER_SIGNING_KEY_ENV) + "\n", encoding="utf-8")
    try:
        publication = roles.run_publisher(
            issue=arguments.issue,
            authorization_id=arguments.authorization_id,
            repository=configuration.repository,
            ledger=_ledger_access(configuration, github),
            result_envelope=Path(arguments.result).read_bytes(),
            result_key=_x25519(RESULT_KEY_ENV),
            trusted_repo=Path(arguments.trusted_repo),
            writer=configuration.writer,
            issue_gate=_issue_gate(configuration, github, arguments.issue),
            open_issue_agent_pull_request=any(
                str((pr.get("head") or {}).get("ref", "")).startswith(f"issue-{arguments.issue}-") for pr in open_pr
            ),
            signing_key=str(signing_key),
            push_url=_remote(configuration),
            push_config=(("http.extraheader", header),),
            derive_promotion=_promotion_port(configuration, github).promote,
        )
    except roles.RoleRefused as error:
        if error.code not in state.PUBLICATION_REFUSAL_CODES:
            raise
        return _refused_outcome(arguments, error.code)
    finally:
        signing_key.unlink(missing_ok=True)
    print(f"published {publication.branch} at {publication.head_sha}")
    return 0


def cmd_candidate_gate(configuration: control.Configuration, arguments: argparse.Namespace) -> int:
    """The candidate-PR workflow may open a Draft PR only for a head the ledger recorded as PUBLISHED."""

    prefix, _, rest = arguments.branch.partition("-")
    issue_text, _, _ = rest.partition("-")
    if prefix != "issue" or not issue_text.isdigit():
        raise LifecycleRefused("NOT_ELIGIBLE", "not an Issue-agent branch")
    access = _ledger_access(configuration)
    issue = int(issue_text)
    _, entries = access.store.read(issue)
    view = state.verify_chain(
        [entry.record for entry in entries],
        repository_id=configuration.repository_id,
        issue_number=issue,
        trust=configuration.trust,
        provenance=access.provenance,
        indexes=[entry.index for entry in entries],
    )
    active = view.authorizations.get(view.active or "")
    if (
        active is None
        or active.state != state.PUBLISHED
        or active.binding("execution_branch") != arguments.branch
        or active.evidence[state.PUBLISHED]["head_sha"] != arguments.head_sha
    ):
        raise LifecycleRefused("NOT_ELIGIBLE", "the head is not the ledger's PUBLISHED head for this branch")
    _output(issue=issue, authorization_id=active.authorization_id)
    return 0


# --- CLI ------------------------------------------------------------------------------------------------------


Command = Callable[[control.Configuration, argparse.Namespace], int]


def _check_executor_retirement(arguments: argparse.Namespace) -> int:
    allowed = (
        fallback_policy.hosted_issue_primary_is_permitted()
        if arguments.hosted_primary
        else fallback_policy.hosted_issue_fallback_is_permitted()
    )
    if not allowed:
        print("EXECUTOR_RETIRED: the configured executor was retired by the owner", file=sys.stderr)
        return 1
    return 0


def _parser() -> argparse.ArgumentParser:
    # No option abbreviation anywhere: a lifecycle option is only ever its full name, so a token meant for the model
    # command can never be mistaken for (or silently resolved to) one of ours.
    parser = argparse.ArgumentParser(prog="hunter_issue_agent_lifecycle", allow_abbrev=False)
    parser.add_argument("--checkout", type=Path, default=Path(__file__).resolve().parents[1])
    sub = parser.add_subparsers(dest="command", required=True)

    def add(name: str, command: Command) -> argparse.ArgumentParser:
        child = sub.add_parser(name, allow_abbrev=False)
        child.set_defaults(handler=command)
        return child

    retirement = sub.add_parser("check-executor-retirement", allow_abbrev=False)
    route = retirement.add_mutually_exclusive_group(required=True)
    route.add_argument("--hosted-primary", action="store_true")
    route.add_argument("--codex-fallback", action="store_true")
    add("source-handling-bootstrap", cmd_source_handling_bootstrap)
    prepare = add("authorize-prepare", cmd_authorize_prepare)
    prepare.add_argument("--event")
    prepare.add_argument("--document")
    prepare.add_argument("--out-dir", required=True)
    commit = add("authorize-commit", cmd_authorize_commit)
    commit.add_argument("--out-dir", required=True)
    commit.add_argument("--artifact-id", type=int, required=True)
    commit.add_argument("--fallback-artifact-id", type=int)
    step = add("step", cmd_step)
    step.add_argument(
        "--role", choices=["bind", "record-validation", "finalize", "reconcile", "candidate-pr-record"], required=True
    )
    step.add_argument("--issue", type=int)
    step.add_argument("--advisory", default="")
    # ADR 0041 F2: the primary executor job's closed fallback signals, and the fallback job's attestation digest.
    step.add_argument("--stderr-category", default="")
    step.add_argument("--probe-category", default="")
    # ADR 0041 F8: the armed canary's gateway refusal outputs from the primary executor job.
    step.add_argument("--canary-primary-refusals", default="")
    step.add_argument("--canary-refusal-digest", default="")
    # ADR 0041 F5a: the fallback job's requested/observed model report.
    step.add_argument("--fallback-model", default="")
    step.add_argument("--attestation-sha256", default="")
    step.add_argument("--job", choices=["bind-fallback"])
    resume = add("resume-bind", cmd_resume_bind)
    for child in (resume,):
        child.add_argument("--issue", type=int, required=True)
        child.add_argument("--authorization-id", required=True)
    resume.add_argument("--stage", choices=sorted(state.RESUME_STAGES), required=True)
    resume.add_argument("--nonce", required=True)
    bound = add("bound", cmd_bound)
    execute = add("execute", cmd_execute)
    execute_fallback = add("execute-fallback", cmd_execute_fallback)
    fallback_decision = add("fallback-decision", cmd_fallback_decision)
    fallback_decision.add_argument("--event", required=True)
    validate = add("validate", cmd_validate)
    publish = add("publish", cmd_publish)
    for child in (bound, execute, execute_fallback, validate, publish):
        child.add_argument("--issue", type=int, required=True)
        child.add_argument("--authorization-id", required=True)
    execute.add_argument("--handoff", required=True)
    execute.add_argument("--out", required=True)
    execute.add_argument("--workroot", required=True)
    execute.add_argument("--model-key-name", required=True)
    execute_fallback.add_argument("--handoff", required=True)
    execute_fallback.add_argument("--out", required=True)
    execute_fallback.add_argument("--checkpoint")
    execute_fallback.add_argument("--checkpoint-out")
    execute_fallback.add_argument("--model", required=True)
    # `--model-argv <command> [args...]` is not an argparse option: it is the tail boundary handled by
    # `parse_arguments`, so the model command's own options never reach the lifecycle parser.
    execute.epilog = "The model command follows --model-argv and must be the last words: --model-argv COMMAND [ARGS...]"
    for child in (validate, publish):
        child.add_argument("--result", required=True)
        child.add_argument("--trusted-repo", required=True)
        child.add_argument("--out", required=True)
    publish.add_argument("--workroot", required=True)
    ingest = add("knowledge-ingest", cmd_knowledge_ingest)
    ingest.add_argument("--expected-head", help="Exact PR HEAD of the trusted workflow completion")
    ingest.add_argument("--native-event", action="store_true", help="Use the authenticated existing Reader completion")
    ingest.add_argument("--expected-base", help="Exact approved Base for the single-PR protected Bootstrap")
    ingest_scope = ingest.add_mutually_exclusive_group()
    ingest_scope.add_argument("--pr", type=int)
    ingest_scope.add_argument("--replay-pr737", action="store_true")
    ingest_scope.add_argument(
        "--refresh-stale", action="store_true", help="Trusted schedule: only missing/stale exact receipts"
    )
    verified_outcome = add("verified-e2e-outcome", cmd_verified_e2e_outcome)
    verified_outcome.add_argument("--issue", type=int, required=True)
    verified_outcome.add_argument("--pr", type=int, required=True)
    assess = add("historical-assess", cmd_historical_assess)
    assess.add_argument("--pr", type=int, required=True)
    historical = add("historical-coverage", cmd_historical_coverage)
    historical.add_argument("--pr", type=int, action="append", required=True)
    context_check = add("knowledge-context-check", cmd_knowledge_context_check)
    context_check.add_argument("--path", required=True)
    context_check.add_argument("--base-sha", required=True)
    remediate = add("remediate", cmd_remediate)
    remediate.add_argument("--issue", type=int)
    resolve = add("resolve-finding", cmd_resolve)
    resolve.add_argument("--issue", type=int)
    resolve.add_argument("--native-event", action="store_true", help="Use the authenticated Knowledge completion")
    gate = add("candidate-gate", cmd_candidate_gate)
    gate.add_argument("--branch", required=True)
    gate.add_argument("--head-sha", required=True)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    arguments = parse_arguments(argv)
    try:
        # First, before any secret, ledger or network access: an unprovisioned repository refuses here.
        root = control.trusted_execution_checkout(Path(__file__).resolve().parents[1], arguments.checkout)
        arguments.checkout = root
        configuration = control.load_configuration(root)
        if arguments.command == "check-executor-retirement":
            return _check_executor_retirement(arguments)
        return int(arguments.handler(configuration, arguments))
    except (control.ControlRefused, LifecycleRefused, authorize.AuthorizeRefused, roles.RoleRefused) as error:
        print(f"issue-agent lifecycle refused: {error}", file=sys.stderr)
        return EXIT_REFUSED
    except control.FactsUnavailable as error:
        if arguments.command == "knowledge-ingest" and arguments.expected_base is not None:
            print(f"issue-agent exact receipt Bootstrap refused: {error}", file=sys.stderr)
            return EXIT_REFUSED
        if getattr(arguments, "native_event", False):
            print(f"native learning evidence pending: {error}", file=sys.stderr)
            return EXIT_REFUSED
        print(f"issue-agent lifecycle no-op: {error}", file=sys.stderr)
        return (
            EXIT_NOOP
            if arguments.command in ("step", "knowledge-ingest", "remediate", "resolve-finding")
            else EXIT_REFUSED
        )


if __name__ == "__main__":
    raise SystemExit(main())
