"""Production composition root for the governed GitHub Issue execution path.

Issue #390. PR #391 delivered the authorization edge only: it proves *who*
requested execution and emits a deterministic
``hunter-issue-agent-authorization-v1`` document. Nothing in the repository
consumed that document, so an authorized Issue could not reach the existing
Smart Prompt Machine -> signed handoff -> fallback runtime without someone
building a parallel path around the authorities that already own each decision.

This module is that missing consumer and nothing else. It owns no routing, no
prompt profile, no signing key, no transport, no provider order and no merge
authority; every one of those stays with the component that already holds it:

``hunter-issue-agent-signed-authorization-v2``
    the only executable input. It carries the canonical
    ``hunter-issue-agent-authorization-v1`` payload named by accepted ADR 0036
    s7 verbatim -- this contribution wraps that document, it never redefines it
    -- plus the Ed25519 issuer proof. The signature is verified first, against a
    public key captured at trusted bootstrap, because the ``authorization_id``
    digest covers only public Issue fields and so proves consistency rather than
    provenance. A bare unsigned payload is refused on the outer schema and has
    no execution path. The digest is then recomputed from the exact claims,
    binding replay identity to content rather than to a value the caller chose.
``IssueAgentExecutionLedger``
    durable execution ownership, claimed *before* any execution begins and
    advanced across the dispatch boundary, so a crash or retry cannot execute
    the same authorization twice.
``IssueSourceTransientIntakeBoundary`` (ADR 0036 s7)
    the only path by which Issue-sourced content becomes a durable
    ``EvidenceDocument``. Missing or non-permissive Source Handling authority
    fails closed here, before a build exists.
``GovernedEngineeringTaskIngress`` (Issue #436)
    the one canonical engineering-task entry point. Every authorized Issue is
    bound to a ``PromptTaskRequest`` and compiles only through this ingress,
    which resolves the exact governed route and enforces the route's hard input
    budget: normal implementation authorizations route to the governed
    ``engineering.implement`` route with a machine-readable fail-closed
    ``PromptTaskOversizeError`` before any dispatch, while the bounded
    ``engineering.review-fix`` reducer remains a governed route through the same
    ingress for review-fix work. There is deliberately no second entry into the
    machine here.
``SmartPromptMachine`` (ADR 0031/0032 route + profile registries)
    the only issuer of a build and of the signed ``PromptAutomationEnvelope``.
``serialize_prompt_automation_handoff``
    the exact non-content wire bytes, recorded durably and then passed to the
    fallback runtime **unchanged**; the runtime re-verifies the signature and
    keeps its own fixed provider order and remote-HEAD success contract.

Issue text is caller data at every step. It selects no route, no provider, no
destination, no branch and no merge behaviour: the task key, the prompt profile
and the route registry are repository-owned constants. The execution branch and
base are a pure function of the signed authorization (``derive_execution_target``,
``docs/ISSUE_AGENT_EXECUTION_CONTRACT.md``), never of Issue text or deployment
configuration, and every execution runs in its own isolated workspace.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import sqlite3
from collections.abc import Mapping
from contextlib import closing
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Any, Final, Protocol

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from hunter.automation.agent_fallback import AgentEnvironmentUnsuitableError, AgentFallbackExhaustedError
from hunter.automation.agent_fallback_runtime import (
    AgentFallbackRuntimeError,
    AgentFallbackRuntimeReceipt,
)
from hunter.automation.issue_agent_state import ruff_diagnostics_conform, ruff_diagnostics_digest
from hunter.automation.n8n_handoff import PromptAutomationHandoffError, serialize_prompt_automation_handoff
from hunter.evidence_intelligence.engineering_context_authority import EngineeringContextAuthority
from hunter.evidence_intelligence.engineering_task_ingress import GovernedEngineeringTaskIngress
from hunter.evidence_intelligence.intake import (
    EvidenceIntakeReference,
    EvidenceIntelligenceIntakeService,
    evidence_document_id,
)
from hunter.evidence_intelligence.pre_model import PreModelInvariantError
from hunter.evidence_intelligence.repository import EvidenceIntelligenceRepository
from hunter.evidence_intelligence.smart_prompt_machine import SmartPromptMachineError
from hunter.evidence_intelligence.smart_prompt_routing import (
    ENGINEERING_IMPLEMENT_PROFILE,
    ENGINEERING_IMPLEMENT_ROUTE,
    ENGINEERING_IMPLEMENT_TASK_KEY,
    ENGINEERING_REVIEW_FIX_PROFILE,
    ENGINEERING_REVIEW_FIX_ROUTE,
    PromptAutomationVerifier,
    PromptMachineProfileRegistry,
    PromptTaskRequest,
    PromptTaskRouteRegistry,
    SmartPromptMachine,
    VerifiedRuntimeCapacity,
    runtime_engineering_profile,
)
from hunter.evidence_intelligence.source_handling import SourceHandlingBlockedError
from hunter.evidence_intelligence.source_handling_persistence import (
    IssueSourceTransientIntakeBoundary,
    ProductionSourceHandlingAuthorityResolver,
    ProvenanceResolver,
    SourceHandlingOperatorRoot,
    SqliteSourceHandlingAuthorityReadView,
)
from hunter.execution import Clock, SystemClock
from hunter.task_scope import TaskScopeContract, strip_task_scope_block

#: The inner payload named by accepted ADR 0036 s7, carried verbatim and never
#: redefined here.
ISSUE_AGENT_AUTHORIZATION_SCHEMA_VERSION = "hunter-issue-agent-authorization-v1"

#: The issuer-authenticated transport that carries it. Only this is executable.
ISSUE_AGENT_SIGNED_AUTHORIZATION_SCHEMA_VERSION = "hunter-issue-agent-signed-authorization-v2"

ISSUE_AGENT_AUTHORIZATION_LABEL = "hunter-agent-execute"
ISSUE_AGENT_AUTHORIZATION_IDENTITY_PREFIX = "hunter-issue-agent-authorization"
#: ADR 0037 S6: a K_AUTH-signed authorization whose Issue title starts with this prefix is the bounded,
#: non-publishing rehearsal identity. It is valid only to the rehearsal validator and is refused by every
#: executable entry point (``verify_signed_authorization``), so it can never be replayed into a live lifecycle.
ISSUE_AGENT_REHEARSAL_TITLE_PREFIX = "hunter-s6-rehearsal: "
REHEARSAL_ISSUE_NUMBER = 560
REHEARSAL_RESULT_PATH = "docs/rehearsal/hunter-s6-rehearsal.md"
#: Fixed so the identity is a pure function of the exact ``main`` head it is bound to.
REHEARSAL_UPDATED_AT = "2026-10-07T00:00:00Z"
REHEARSAL_TITLE = ISSUE_AGENT_REHEARSAL_TITLE_PREFIX + "S6 non-publishing replacement rehearsal"
REHEARSAL_PROHIBITED_PATHS = (".github/", "scripts/", "src/", "config/", "docs/ADR/", "docs/DEFECT_REGISTRY.json")
#: ADR 0039 L4: a finding-driven remediation of a Hunter-agent PR, minted by the control job (K_AUTH).
ISSUE_AGENT_REMEDIATION_SCHEMA_VERSION = "hunter-issue-agent-remediation-authorization-v1"
MAX_REMEDIATION_FINDINGS = 16
_FINDING_ID_RE = re.compile(r"[0-9a-f]{64}")
_FINDING_PATH_RE = re.compile(r"[A-Za-z0-9._@+/-]{1,512}")
_FINDING_CLAIM_RE = re.compile(r"[\x20-\x7e]{1,280}")
#: ADR 0039 L9: a recovery from a verified deterministic Pre-PR Preflight test failure. The failing tests are
#: pytest node ids observed in the authoritative job and the reason is one bounded printable line; both are
#: public log facts, and both reach the model only inside the untrusted task text.
MAX_PREFLIGHT_RECOVERY_ATTEMPTS: Final = 2
#: Issue #716: recoveries proven never to have reached execution do not spend the execution budget but have their
#: own (3), so an attempt ordinal of one lineage is bounded by the sum. Equal to the ledger's bound by test.
MAX_PREFLIGHT_RECOVERY_AUTHORIZATIONS: Final = 5
MAX_PREFLIGHT_FAILED_TESTS: Final = 16
#: The ledger's own test-id vocabulary (``issue_agent_state._TEST_ID``); a test pins the two equal.
PREFLIGHT_TEST_ID_RE: Final = re.compile(r"tests/[A-Za-z0-9_./-]{1,200}\.py::[A-Za-z0-9_\[\]-]{1,200}")
PREFLIGHT_REASON_RE: Final = re.compile(r"[\x20-\x7e]{1,200}")
_ISSUE_BRANCH_RE = re.compile(r"issue-([1-9][0-9]{0,8})-([0-9a-f]{16})")

#: ADR 0039 L6 (RD-3): the canonical governed registry files that only trusted plumbing may change. A model
#: result that names either path in a remediation is refused before it reaches the safety boundary.
PROMOTION_PATHS: Final = ("docs/DEFECT_REGISTRY.json", "docs/REVIEWER_FINDING_DISPOSITIONS.json")

#: Domain separator the issuer mixes into the signed message. It must match
#: ``scripts/hunter_issue_agent_trigger.py`` exactly; the cross-binding test
#: pins the two together.
ISSUE_AGENT_AUTHORIZATION_SIGNATURE_DOMAIN = b"hunter-issue-agent-signed-authorization-v2:"
ISSUE_AGENT_VERIFYING_KEY_ENV = "HUNTER_ISSUE_AGENT_AUTHORIZATION_VERIFYING_KEY"
_ISSUE_AGENT_KEY_BYTES = 32
_ISSUE_AGENT_SIGNATURE_BYTES = 64
ISSUE_AGENT_EXECUTION_RECEIPT_SCHEMA_VERSION = "hunter-issue-agent-execution-receipt-v1"

#: The governed task key for normal implementation authorizations. Fixed by the
#: repository, never derived from Issue text, so an Issue cannot select its own
#: route. The bounded ``engineering.review-fix`` task stays a governed route
#: through the same ingress for review-fix work.
ISSUE_AGENT_TASK_KEY = ENGINEERING_IMPLEMENT_TASK_KEY

#: The exact registries this composition root routes through. Building them once
#: as module constants makes the route/profile pair a repository-owned fact
#: rather than something a caller assembles per execution.
ISSUE_AGENT_PROFILE_REGISTRY = PromptMachineProfileRegistry(
    (ENGINEERING_REVIEW_FIX_PROFILE, ENGINEERING_IMPLEMENT_PROFILE)
)
ISSUE_AGENT_ROUTE_REGISTRY = PromptTaskRouteRegistry(
    (ENGINEERING_REVIEW_FIX_ROUTE, ENGINEERING_IMPLEMENT_ROUTE),
    profiles=ISSUE_AGENT_PROFILE_REGISTRY,
)

REPOSITORY_ENV = "HUNTER_ISSUE_AGENT_REPOSITORY"
OWNER_LOGIN_ENV = "HUNTER_ISSUE_AGENT_OWNER_LOGIN"
EVIDENCE_DATABASE_ENV = "HUNTER_ISSUE_AGENT_EVIDENCE_DB"
#: Retired. The execution branch is derived from the signed authorization; a
#: value still present in a deployment is ignored (startup warns about it).
EXECUTION_BRANCH_ENV = "HUNTER_ISSUE_AGENT_EXECUTION_BRANCH"
#: The workspace root beneath which one isolated workspace per authorization is
#: materialized (``docs/ISSUE_AGENT_EXECUTION_CONTRACT.md`` I3).
REPOSITORY_CHECKOUT_ENV = "HUNTER_ISSUE_AGENT_REPO_DIR"

#: The only base branch the governance chain admits an Issue candidate against.
ISSUE_AGENT_BASE_REF = "main"
#: Hex characters of the authorization identity digest carried in the branch.
ISSUE_AGENT_BRANCH_DIGEST_LENGTH = 16
_AUTHORIZATION_DIGEST_RE = re.compile(r"[0-9a-f]{64}")
_COMMIT_SHA_RE = re.compile(r"[0-9a-f]{40}")
SOURCE_HANDLING_VERIFICATION_KEY_ENV = "HUNTER_SOURCE_HANDLING_VERIFICATION_KEY"
SOURCE_HANDLING_VERIFICATION_KEY_SHA256_ENV = "HUNTER_SOURCE_HANDLING_VERIFICATION_KEY_SHA256"
SOURCE_HANDLING_GENESIS_RULE_SHA256_ENV = "HUNTER_SOURCE_HANDLING_GENESIS_RULE_SHA256"

_MAX_AUTHORIZATION_BYTES = 256 * 1024
_LEDGER_TABLE = "issue_agent_execution_ledger"
_LEDGER_SCHEMA = f"""
CREATE TABLE IF NOT EXISTS {_LEDGER_TABLE} (
    authorization_id TEXT PRIMARY KEY,
    authorization_digest TEXT NOT NULL,
    state TEXT NOT NULL,
    document_id TEXT,
    build_record_id TEXT,
    envelope_id TEXT,
    handoff_document TEXT,
    claimed_at TEXT NOT NULL,
    dispatched_at TEXT,
    completed_at TEXT,
    failed_at TEXT,
    failure_type TEXT,
    failure_message TEXT,
    owner_instance_id TEXT,
    leased_at TEXT,
    lease_expires_at TEXT,
    execution_branch TEXT,
    base_sha TEXT,
    provider TEXT,
    head_after TEXT,
    failure_code TEXT,
    failure_attempts TEXT
)
"""
#: Columns added after the first ledger schema, migrated in place on open.
_LEDGER_MIGRATED_COLUMNS = (
    "failed_at",
    "failure_type",
    "failure_message",
    "owner_instance_id",
    "leased_at",
    "lease_expires_at",
    "execution_branch",
    "base_sha",
    "provider",
    "head_after",
    "failure_code",
    "failure_attempts",
)
_STATE_CLAIMED = "CLAIMED"
_STATE_DISPATCHED = "DISPATCHED"
_STATE_COMPLETED = "COMPLETED"
_STATE_FAILED = "FAILED"

#: How long an active execution lease remains valid without a renewal. Each
#: issuer instance extends the lease of every execution it is still running, so
#: the window only measures the gap between renewals; a lease that lapses is the
#: fail-closed signal that the owning instance is no longer running the
#: provider, and the row may then be recovered as failed by a later instance.
ISSUE_AGENT_LEDGER_LEASE_SECONDS = 6 * 60 * 60

_LEDGER_INSTANCE_PREFIX = "hunter-issue-agent-issuer-instance"


def _new_ledger_instance_id() -> str:
    """A fresh, stable-for-process lifetime issuer instance identity."""
    return f"{_LEDGER_INSTANCE_PREFIX}-{secrets.token_hex(6)}"


class IssueAgentExecutionError(RuntimeError):
    """Raised when the governed Issue execution path cannot proceed safely."""


class IssueAgentAuthorizationError(IssueAgentExecutionError):
    """Raised when an authorization document is malformed or not authorized here."""


class IssueAgentReplayError(IssueAgentExecutionError):
    """Raised when an authorization was already claimed by some earlier execution."""


class IssueAgentIssuerError(IssueAgentAuthorizationError):
    """Raised when a document cannot prove it came from the trusted issuer."""


class IssueAgentConfigurationError(IssueAgentExecutionError):
    """Raised when required operational configuration is absent or malformed."""


class IssueAgentRuntimeReceiptError(IssueAgentExecutionError):
    """The fallback runtime returned something other than its canonical receipt."""


class IssueAgentWorkspaceError(IssueAgentExecutionError):
    """An isolated execution workspace could not be materialized safely."""

    def __init__(self, reason_code: str, message: str) -> None:
        if reason_code not in _WORKSPACE_FAILURE_CODES:
            raise ValueError(f"unknown workspace failure code {reason_code!r}")
        self.reason_code = reason_code
        super().__init__(f"{reason_code}: {message}")


_WORKSPACE_FAILURE_CODES = frozenset({"BASE_NOT_ON_MAIN", "REMOTE_BRANCH_CONFLICT", "WORKSPACE_UNAVAILABLE"})

#: The fixed, non-secret vocabulary a terminal ledger failure is classified by.
ISSUE_AGENT_FAILURE_CODES = frozenset(
    {
        *_WORKSPACE_FAILURE_CODES,
        "ENVIRONMENT_UNSUITABLE",
        "PROVIDER_POOL_EXHAUSTED",
        "RUNTIME_FAILURE",
        "HANDOFF_INVALID",
        "NONCANONICAL_RUNTIME_RECEIPT",
        "PRE_MODEL_INVARIANT",
        "PROMPT_COMPILATION_REJECTED",
        "SOURCE_HANDLING_BLOCKED",
        "PROCESS_RESTART",
        "EXECUTION_ERROR",
    }
)


def issue_agent_failure_code(error: BaseException) -> str:
    """Classify one terminal execution failure into the fixed failure vocabulary."""
    if isinstance(error, IssueAgentWorkspaceError):
        return error.reason_code
    if isinstance(error, AgentEnvironmentUnsuitableError):
        return "ENVIRONMENT_UNSUITABLE"
    if isinstance(error, AgentFallbackExhaustedError):
        return "PROVIDER_POOL_EXHAUSTED"
    if isinstance(error, AgentFallbackRuntimeError):
        return "RUNTIME_FAILURE"
    if isinstance(error, PromptAutomationHandoffError):
        return "HANDOFF_INVALID"
    if isinstance(error, PreModelInvariantError):
        return "PRE_MODEL_INVARIANT"
    if isinstance(error, SmartPromptMachineError):
        return "PROMPT_COMPILATION_REJECTED"
    if isinstance(error, SourceHandlingBlockedError):
        return "SOURCE_HANDLING_BLOCKED"
    if isinstance(error, IssueAgentRuntimeReceiptError):
        return "NONCANONICAL_RUNTIME_RECEIPT"
    return "EXECUTION_ERROR"


def issue_agent_failure_attempts(error: BaseException) -> str | None:
    """The provider attempts behind an exhausted pool, as canonical JSON, if any.

    Attempt details are runtime-owned fixed strings (never provider output), so
    they are safe to persist and to report.
    """
    attempts = getattr(error, "attempts", None) if isinstance(error, AgentFallbackExhaustedError) else None
    if not attempts:
        return None
    return _canonical_json(
        [
            {
                "provider": attempt.provider,
                "state": attempt.state,
                "validation_passed": attempt.validation_passed,
                "detail": attempt.detail,
            }
            for attempt in attempts
        ]
    )


class _DuplicateJSONKeyError(ValueError):
    """Raised when an untrusted authorization object repeats a key."""


def _reject_duplicate_json_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    values: dict[str, Any] = {}
    for key, value in pairs:
        if key in values:
            raise _DuplicateJSONKeyError(key)
        values[key] = value
    return values


def _canonical_json(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _required_text(name: str, value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise IssueAgentConfigurationError(f"{name} must be configured as a non-empty string")
    return value.strip()


def _aware_utc(name: str, value: datetime) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise IssueAgentExecutionError(f"{name} must be a timezone-aware datetime")
    return value.astimezone(UTC)


def _decode_bounded_json_object(document: str | bytes) -> dict[str, Any]:
    """Decode one bounded UTF-8 JSON object, refusing ambiguous input."""
    if isinstance(document, bytes):
        if len(document) > _MAX_AUTHORIZATION_BYTES:
            raise IssueAgentAuthorizationError("authorization document is too large")
        try:
            text = document.decode("utf-8")
        except UnicodeDecodeError:
            raise IssueAgentAuthorizationError("authorization document must be UTF-8 JSON") from None
    elif isinstance(document, str):
        if len(document.encode("utf-8")) > _MAX_AUTHORIZATION_BYTES:
            raise IssueAgentAuthorizationError("authorization document is too large")
        text = document
    else:
        raise IssueAgentAuthorizationError("authorization document must be str or bytes")

    try:
        decoded = json.loads(text, object_pairs_hook=_reject_duplicate_json_keys)
    except _DuplicateJSONKeyError:
        raise IssueAgentAuthorizationError("authorization document contains duplicate JSON keys") from None
    except (RecursionError, ValueError):
        raise IssueAgentAuthorizationError("authorization document is malformed JSON") from None
    if not isinstance(decoded, dict):
        raise IssueAgentAuthorizationError("authorization document must be a JSON object")
    return decoded


def _canonical_issuer_signature(value: object) -> str:
    """Return one ASCII lowercase Ed25519 signature or fail closed."""
    if (
        not isinstance(value, str)
        or len(value) != _ISSUE_AGENT_SIGNATURE_BYTES * 2
        or any(character not in "0123456789abcdef" for character in value)
    ):
        raise IssueAgentIssuerError("issuer_signature must be a 128-character lowercase hexadecimal Ed25519 signature")
    return value


@dataclass(frozen=True, slots=True)
class IssueAgentAuthorizationVerifier:
    """Process-bound issuer verifier captured once from trusted bootstrap.

    This is the authority that answers the question the identity digest cannot:
    did the trusted workflow that observed the owner's `issues:labeled` event
    actually mint this document? The public key is captured at bootstrap, so a
    later environment mutation cannot move the trust root, and the execution
    side holds only the public half -- it can verify an owner authorization but
    can never mint one.
    """

    _public_key_bytes: bytes

    def __post_init__(self) -> None:
        if type(self._public_key_bytes) is not bytes or len(self._public_key_bytes) != _ISSUE_AGENT_KEY_BYTES:
            raise IssueAgentConfigurationError(f"issuer verifying key must be exactly {_ISSUE_AGENT_KEY_BYTES} bytes")

    @classmethod
    def from_environment(
        cls,
        *,
        environ: Mapping[str, str] | None = None,
    ) -> IssueAgentAuthorizationVerifier:
        """Capture the verifier key once; absent or malformed material fails closed."""
        source = os.environ if environ is None else environ
        value = source.get(ISSUE_AGENT_VERIFYING_KEY_ENV, "")
        if not isinstance(value, str) or not value.strip():
            raise IssueAgentConfigurationError(f"{ISSUE_AGENT_VERIFYING_KEY_ENV} must provide the issuer verifying key")
        try:
            key = bytes.fromhex(value.strip())
        except ValueError:
            raise IssueAgentConfigurationError(
                f"{ISSUE_AGENT_VERIFYING_KEY_ENV} must be a hex-encoded byte string"
            ) from None
        if len(key) != _ISSUE_AGENT_KEY_BYTES:
            raise IssueAgentConfigurationError(
                f"{ISSUE_AGENT_VERIFYING_KEY_ENV} must decode to exactly {_ISSUE_AGENT_KEY_BYTES} bytes"
            )
        return cls(_public_key_bytes=key)

    def verify(self, signed: SignedIssueAgentAuthorization) -> None:
        """Reject any envelope the trusted issuer did not mint."""
        if not isinstance(signed, SignedIssueAgentAuthorization):
            raise IssueAgentIssuerError("issuer verification requires a parsed signed authorization")
        signature = bytes.fromhex(_canonical_issuer_signature(signed.issuer_signature))
        try:
            Ed25519PublicKey.from_public_bytes(self._public_key_bytes).verify(
                signature,
                signed.signed_message,
            )
        except InvalidSignature:
            raise IssueAgentIssuerError(
                "authorization was not issued by the trusted Issue authorization issuer"
            ) from None


@dataclass(frozen=True, slots=True)
class IssueAgentAuthorization:
    """One parsed ``hunter-issue-agent-authorization-v1`` payload.

    Every field is untrusted caller data except the schema version and the label,
    both of which must equal the repository's governed constants. The document's
    ``authorization_id`` is not believed: it is recomputed from the exact claims
    and must match, which is what binds replay identity to content instead of to
    a value the caller could choose.
    """

    repository: str
    issue_number: int
    issue_url: str
    issue_title: str
    issue_body: str
    authorized_by: str
    authorization_label: str
    issue_updated_at: str
    authorization_id: str
    schema_version: str = ISSUE_AGENT_AUTHORIZATION_SCHEMA_VERSION

    @property
    def canonical_claims(self) -> dict[str, Any]:
        """The exact claim set the trigger hashes into ``authorization_id``."""
        return {
            "repository": self.repository,
            "issue_number": self.issue_number,
            "issue_url": self.issue_url,
            "issue_title": self.issue_title,
            "issue_body": self.issue_body,
            "authorized_by": self.authorized_by,
            "authorization_label": self.authorization_label,
            "issue_updated_at": self.issue_updated_at,
            "schema_version": self.schema_version,
        }

    @property
    def signed_message(self) -> bytes:
        """The exact bytes the issuer signature covers: this whole payload.

        Signing the complete payload rather than only its claims means the
        carried ``authorization_id`` and ``schema_version`` are covered too, so
        no field of the canonical v1 document can be altered in transit.
        """
        return ISSUE_AGENT_AUTHORIZATION_SIGNATURE_DOMAIN + _canonical_json(asdict(self)).encode("utf-8")

    @property
    def derived_authorization_id(self) -> str:
        """Recompute the trigger's deterministic identity over the exact claims.

        This proves internal consistency only. Anyone holding the public Issue
        fields can recompute this digest, so it is never evidence of who minted
        the document -- that is what the issuer signature is for.
        """
        digest = hashlib.sha256(_canonical_json(self.canonical_claims).encode("utf-8")).hexdigest()
        return f"{ISSUE_AGENT_AUTHORIZATION_IDENTITY_PREFIX}:{digest}"

    @property
    def content_digest(self) -> str:
        """Digest over *every* field, including the identity the document carries.

        ``authorization_id`` alone is not a sufficient replay key for a ledger
        row: it is derived from the claims, so binding the stored row to the full
        document as well means a row can never be matched by a document that is
        not byte-identical to the one that claimed it.
        """
        return hashlib.sha256(_canonical_json(asdict(self)).encode("utf-8")).hexdigest()

    def to_json(self) -> str:
        return _canonical_json(asdict(self))

    @classmethod
    def from_json(cls, document: str | bytes) -> IssueAgentAuthorization:
        """Parse one bare canonical v1 payload.

        This is the ADR-named document, and parsing it proves nothing about who
        minted it, so it is deliberately *not* an execution entry point. The
        composition root accepts only ``SignedIssueAgentAuthorization``.
        """
        return cls._from_mapping(_decode_bounded_json_object(document))

    @classmethod
    def _from_mapping(cls, decoded: dict[str, Any]) -> IssueAgentAuthorization:
        """Validate one exact-schema payload mapping or fail closed."""
        if cls is IssueAgentAuthorization and decoded.get("schema_version") == ISSUE_AGENT_REMEDIATION_SCHEMA_VERSION:
            return IssueAgentRemediationAuthorization._from_mapping(decoded)
        expected = {
            "repository",
            "issue_number",
            "issue_url",
            "issue_title",
            "issue_body",
            "authorized_by",
            "authorization_label",
            "issue_updated_at",
            "authorization_id",
            "schema_version",
        }
        remediation = cls is IssueAgentRemediationAuthorization
        if remediation:
            expected = expected | {"remediation"}
        if set(decoded) != expected:
            raise IssueAgentAuthorizationError("authorization document schema mismatch")
        version = ISSUE_AGENT_REMEDIATION_SCHEMA_VERSION if remediation else ISSUE_AGENT_AUTHORIZATION_SCHEMA_VERSION
        if decoded["schema_version"] != version:
            raise IssueAgentAuthorizationError("unknown authorization document schema version")

        number = decoded["issue_number"]
        if type(number) is not int or number <= 0:
            raise IssueAgentAuthorizationError("authorization issue_number must be a positive integer")
        for name in expected - {"issue_number", "remediation"}:
            if not isinstance(decoded[name], str):
                raise IssueAgentAuthorizationError(f"authorization {name} must be text")
        for name in ("repository", "issue_url", "issue_title", "authorized_by", "issue_updated_at", "authorization_id"):
            if not decoded[name].strip():
                raise IssueAgentAuthorizationError(f"authorization {name} must be non-empty")
        if decoded["authorization_label"] != ISSUE_AGENT_AUTHORIZATION_LABEL:
            raise IssueAgentAuthorizationError("authorization label is not the governed execution label")

        authorization = cls(**decoded)
        if authorization.authorization_id != authorization.derived_authorization_id:
            raise IssueAgentAuthorizationError("authorization identity does not bind the exact authorization claims")
        return authorization


VALIDATOR_RECOVERY_GROUP_FIELDS: Final = frozenset(
    {"parent_authorization_id", "branch", "bound_head_sha", "attempt", "validator_failure"}
)
_VALIDATOR_FAILURE_FIELDS: Final = frozenset(
    {
        "result_sha256",
        "validator_run_id",
        "validator_run_attempt",
        "validator_job_id",
        "diagnostics_sha256",
        "diagnostics",
    }
)
PREFLIGHT_RECOVERY_GROUP_FIELDS: Final = frozenset(
    {"parent_authorization_id", "branch", "bound_head_sha", "attempt", "preflight_failure"}
)
_PREFLIGHT_FAILURE_FIELDS: Final = frozenset({"run_id", "run_attempt", "job_id", "failed_tests"})
TIMEOUT_RECOVERY_GROUP_FIELDS: Final = frozenset(
    {"parent_authorization_id", "branch", "bound_head_sha", "attempt", "timeout_failure"}
)
_TIMEOUT_FAILURE_FIELDS: Final = frozenset({"failed_run_id"})


def is_preflight_recovery(remediation: object) -> bool:
    """Whether a remediation group is the ADR 0039 L9 preflight-recovery shape (else the L4 finding shape)."""

    return isinstance(remediation, Mapping) and "preflight_failure" in remediation


def is_validator_recovery(remediation: object) -> bool:
    """Whether a remediation group is the ADR 0039 L10 pre-publication Ruff repair shape."""

    return isinstance(remediation, Mapping) and "validator_failure" in remediation


def is_timeout_recovery(remediation: object) -> bool:
    """Whether a remediation group is the Issue #705 pre-publication executor-timeout recovery shape."""

    return isinstance(remediation, Mapping) and "timeout_failure" in remediation


def _validate_timeout_recovery_group(remediation: dict[str, Any], *, issue_number: int) -> dict[str, Any]:
    """Issue #705: the closed timeout-recovery group; ``bound_head_sha`` is the parent's exact, unchanged base."""

    if set(remediation) != TIMEOUT_RECOVERY_GROUP_FIELDS:
        raise IssueAgentAuthorizationError("timeout recovery group schema mismatch")
    parent = remediation["parent_authorization_id"]
    prefix, separator, digest = parent.partition(":") if isinstance(parent, str) else ("", "", "")
    if (
        prefix != ISSUE_AGENT_AUTHORIZATION_IDENTITY_PREFIX
        or not separator
        or not _AUTHORIZATION_DIGEST_RE.fullmatch(digest)
    ):
        raise IssueAgentAuthorizationError("timeout recovery parent is not a canonical authorization identity")
    branch = remediation["branch"]
    match = _ISSUE_BRANCH_RE.fullmatch(branch) if isinstance(branch, str) else None
    if match is None or int(match.group(1)) != issue_number:
        raise IssueAgentAuthorizationError("timeout recovery branch is not an Issue-agent branch of this Issue")
    attempt = remediation["attempt"]
    if type(attempt) is not int or not 1 <= attempt <= MAX_PREFLIGHT_RECOVERY_AUTHORIZATIONS:
        raise IssueAgentAuthorizationError("timeout recovery attempt is outside the approved budget")
    head = remediation["bound_head_sha"]
    if not isinstance(head, str) or not _COMMIT_SHA_RE.fullmatch(head):
        raise IssueAgentAuthorizationError("timeout recovery must bind the exact base")
    failure = remediation["timeout_failure"]
    if not isinstance(failure, dict) or set(failure) != _TIMEOUT_FAILURE_FIELDS:
        raise IssueAgentAuthorizationError("timeout failure evidence schema mismatch")
    if type(failure["failed_run_id"]) is not int or failure["failed_run_id"] < 1:
        raise IssueAgentAuthorizationError("timeout failure failed_run_id must be a positive integer")
    return remediation


def _validate_validator_recovery_group(remediation: dict[str, Any], *, issue_number: int) -> dict[str, Any]:
    """ADR 0039 L10: the closed repair group; ``bound_head_sha`` is the parent's exact, unchanged base."""

    if set(remediation) != VALIDATOR_RECOVERY_GROUP_FIELDS:
        raise IssueAgentAuthorizationError("validator recovery group schema mismatch")
    parent = remediation["parent_authorization_id"]
    prefix, separator, digest = parent.partition(":") if isinstance(parent, str) else ("", "", "")
    if (
        prefix != ISSUE_AGENT_AUTHORIZATION_IDENTITY_PREFIX
        or not separator
        or not _AUTHORIZATION_DIGEST_RE.fullmatch(digest)
    ):
        raise IssueAgentAuthorizationError("validator recovery parent is not a canonical authorization identity")
    branch = remediation["branch"]
    match = _ISSUE_BRANCH_RE.fullmatch(branch) if isinstance(branch, str) else None
    if match is None or int(match.group(1)) != issue_number:
        raise IssueAgentAuthorizationError("validator recovery branch is not an Issue-agent branch of this Issue")
    attempt = remediation["attempt"]
    if type(attempt) is not int or not 1 <= attempt <= MAX_PREFLIGHT_RECOVERY_AUTHORIZATIONS:
        raise IssueAgentAuthorizationError("validator recovery attempt is outside the approved budget")
    head = remediation["bound_head_sha"]
    if not isinstance(head, str) or not _COMMIT_SHA_RE.fullmatch(head):
        raise IssueAgentAuthorizationError("validator recovery must bind the exact base")
    failure = remediation["validator_failure"]
    if not isinstance(failure, dict) or set(failure) != _VALIDATOR_FAILURE_FIELDS:
        raise IssueAgentAuthorizationError("validator failure evidence schema mismatch")
    for name in ("validator_run_id", "validator_run_attempt", "validator_job_id"):
        if type(failure[name]) is not int or failure[name] < 1:
            raise IssueAgentAuthorizationError(f"validator failure {name} must be a positive integer")
    if not isinstance(failure["result_sha256"], str) or not re.fullmatch(r"[0-9a-f]{64}", failure["result_sha256"]):
        raise IssueAgentAuthorizationError("validator failure must bind the parent result digest")
    if not ruff_diagnostics_conform(failure["diagnostics"]) or failure["diagnostics_sha256"] != ruff_diagnostics_digest(
        failure["diagnostics"]
    ):
        raise IssueAgentAuthorizationError("validator failure diagnostics do not conform to their digest")
    return remediation


def _validate_preflight_recovery_group(remediation: dict[str, Any], *, issue_number: int) -> dict[str, Any]:
    """ADR 0039 L9: the closed preflight-recovery group.

    Its branch is the *lineage* branch, which the parent authorization (the failed root, or the failed previous
    recovery) already bound; ``authorize`` and the ledger check that equality, because a second attempt's parent
    is not the authorization whose digest names the branch.
    """

    if set(remediation) != PREFLIGHT_RECOVERY_GROUP_FIELDS:
        raise IssueAgentAuthorizationError("preflight recovery group schema mismatch")
    parent = remediation["parent_authorization_id"]
    prefix, separator, digest = parent.partition(":") if isinstance(parent, str) else ("", "", "")
    if (
        prefix != ISSUE_AGENT_AUTHORIZATION_IDENTITY_PREFIX
        or not separator
        or not _AUTHORIZATION_DIGEST_RE.fullmatch(digest)
    ):
        raise IssueAgentAuthorizationError("preflight recovery parent is not a canonical authorization identity")
    branch = remediation["branch"]
    match = _ISSUE_BRANCH_RE.fullmatch(branch) if isinstance(branch, str) else None
    if match is None or int(match.group(1)) != issue_number:
        raise IssueAgentAuthorizationError("preflight recovery branch is not an Issue-agent branch of this Issue")
    attempt = remediation["attempt"]
    if type(attempt) is not int or not 1 <= attempt <= MAX_PREFLIGHT_RECOVERY_AUTHORIZATIONS:
        raise IssueAgentAuthorizationError("preflight recovery attempt is outside the approved budget")
    if not isinstance(remediation["bound_head_sha"], str) or not _COMMIT_SHA_RE.fullmatch(
        remediation["bound_head_sha"]
    ):
        raise IssueAgentAuthorizationError("preflight recovery must bind the exact failed head")
    failure = remediation["preflight_failure"]
    if not isinstance(failure, dict) or set(failure) != _PREFLIGHT_FAILURE_FIELDS:
        raise IssueAgentAuthorizationError("preflight failure evidence schema mismatch")
    for name in ("run_id", "run_attempt", "job_id"):
        if type(failure[name]) is not int or failure[name] < 1:
            raise IssueAgentAuthorizationError(f"preflight failure {name} must be a positive integer")
    tests = failure["failed_tests"]
    if not isinstance(tests, list) or not 1 <= len(tests) <= MAX_PREFLIGHT_FAILED_TESTS:
        raise IssueAgentAuthorizationError("a preflight recovery names one to sixteen failed tests")
    for item in tests:
        if (
            not isinstance(item, dict)
            or set(item) != {"test_id", "reason"}
            or not isinstance(item["test_id"], str)
            or not PREFLIGHT_TEST_ID_RE.fullmatch(item["test_id"])
            or not isinstance(item["reason"], str)
            or not PREFLIGHT_REASON_RE.fullmatch(item["reason"])
        ):
            raise IssueAgentAuthorizationError("preflight failed test is malformed")
    identities = [item["test_id"] for item in tests]
    if identities != sorted(set(identities)):
        raise IssueAgentAuthorizationError("preflight failed tests must be unique and sorted by test id")
    return remediation


def validate_remediation_group(remediation: object, *, issue_number: int) -> dict[str, Any]:
    """The closed ADR 0039 L4 remediation group, bound to its Issue and its parent authorization's branch.

    ADR 0039 L9 admits exactly one other closed shape, the preflight-recovery group; the two never mix.
    """

    if isinstance(remediation, dict) and is_validator_recovery(remediation):
        return _validate_validator_recovery_group(remediation, issue_number=issue_number)
    if isinstance(remediation, dict) and is_timeout_recovery(remediation):
        return _validate_timeout_recovery_group(remediation, issue_number=issue_number)
    if isinstance(remediation, dict) and is_preflight_recovery(remediation):
        return _validate_preflight_recovery_group(remediation, issue_number=issue_number)
    expected = {"parent_authorization_id", "pull_request_number", "branch", "bound_head_sha", "attempt", "findings"}
    if not isinstance(remediation, dict) or set(remediation) != expected:
        raise IssueAgentAuthorizationError("remediation group schema mismatch")
    parent = remediation["parent_authorization_id"]
    prefix, separator, digest = parent.partition(":") if isinstance(parent, str) else ("", "", "")
    if (
        prefix != ISSUE_AGENT_AUTHORIZATION_IDENTITY_PREFIX
        or not separator
        or not _AUTHORIZATION_DIGEST_RE.fullmatch(digest)
    ):
        raise IssueAgentAuthorizationError("remediation parent is not a canonical authorization identity")
    if remediation["branch"] != f"issue-{issue_number}-{digest[:ISSUE_AGENT_BRANCH_DIGEST_LENGTH]}":
        raise IssueAgentAuthorizationError("remediation branch is not the parent authorization's branch")
    for name in ("pull_request_number", "attempt"):
        if type(remediation[name]) is not int or remediation[name] < 1:
            raise IssueAgentAuthorizationError(f"remediation {name} must be a positive integer")
    if not isinstance(remediation["bound_head_sha"], str) or not _COMMIT_SHA_RE.fullmatch(
        remediation["bound_head_sha"]
    ):
        raise IssueAgentAuthorizationError("remediation must bind the exact PR head")
    findings = remediation["findings"]
    if not isinstance(findings, list) or not 1 <= len(findings) <= MAX_REMEDIATION_FINDINGS:
        raise IssueAgentAuthorizationError("a remediation names one to sixteen findings")
    for item in findings:
        if (
            not isinstance(item, dict)
            or set(item) != {"finding_id", "path", "claim"}
            or not isinstance(item["finding_id"], str)
            or not _FINDING_ID_RE.fullmatch(item["finding_id"])
            or not isinstance(item["path"], str)
            or not _FINDING_PATH_RE.fullmatch(item["path"])
            or not isinstance(item["claim"], str)
            or not _FINDING_CLAIM_RE.fullmatch(item["claim"])
        ):
            raise IssueAgentAuthorizationError("remediation finding is malformed")
    identities = [item["finding_id"] for item in findings]
    if identities != sorted(set(identities)):
        raise IssueAgentAuthorizationError("remediation findings must be unique and sorted by finding id")
    return remediation


@dataclass(frozen=True, slots=True)
class IssueAgentRemediationAuthorization(IssueAgentAuthorization):
    """ADR 0039 L4: the live Issue claims plus one closed remediation group.

    Its identity covers the remediation group, so a remediation is never the Issue's own authorization and a
    different PR head, finding set or attempt is a different authorization. The Issue path's v1 payload, bytes
    and identity are unchanged.
    """

    remediation: dict[str, Any] | None = None

    def __post_init__(self) -> None:
        if self.schema_version != ISSUE_AGENT_REMEDIATION_SCHEMA_VERSION:
            raise IssueAgentAuthorizationError("a remediation authorization carries the remediation schema")
        validate_remediation_group(self.remediation, issue_number=self.issue_number)

    @property
    def canonical_claims(self) -> dict[str, Any]:
        return {**super(IssueAgentRemediationAuthorization, self).canonical_claims, "remediation": self.remediation}


@dataclass(frozen=True, slots=True)
class SignedIssueAgentAuthorization:
    """One canonical v1 payload plus the proof that the trusted issuer minted it.

    This is the only executable form. The payload it carries is exactly the
    document accepted ADR 0036 s7 names, unchanged and unredefined; the proof of
    origin lives out here in the transport, so authentication was added without
    touching the meaning of the inner schema.

    The signature covers the whole payload -- every claim, its
    ``authorization_id`` and its ``schema_version`` -- so no field of the
    canonical document can be altered in transit, and a signature minted for one
    payload cannot be transplanted onto another.
    """

    authorization: IssueAgentAuthorization
    implementation_scope: TaskScopeContract
    issuer_signature: str
    schema_version: str = ISSUE_AGENT_SIGNED_AUTHORIZATION_SCHEMA_VERSION

    def __post_init__(self) -> None:
        if not isinstance(self.authorization, IssueAgentAuthorization):
            raise IssueAgentAuthorizationError("signed authorization must carry a canonical v1 payload")
        if not isinstance(self.implementation_scope, TaskScopeContract):
            raise IssueAgentAuthorizationError("signed authorization must carry canonical implementation scope")
        incomplete = self.implementation_scope.incompleteness()
        if incomplete:
            raise IssueAgentAuthorizationError(incomplete)
        if self.schema_version != ISSUE_AGENT_SIGNED_AUTHORIZATION_SCHEMA_VERSION:
            raise IssueAgentAuthorizationError("unknown signed authorization schema version")
        _canonical_issuer_signature(self.issuer_signature)

    @property
    def signed_message(self) -> bytes:
        return ISSUE_AGENT_AUTHORIZATION_SIGNATURE_DOMAIN + _canonical_json(
            {"authorization": asdict(self.authorization), "implementation_scope": asdict(self.implementation_scope)}
        ).encode("utf-8")

    @classmethod
    def from_json(cls, document: str | bytes) -> SignedIssueAgentAuthorization:
        """Parse one bounded exact-schema signed authorization or fail closed.

        A bare ``hunter-issue-agent-authorization-v1`` payload fails here on the
        outer field set: it is no longer an executable document, and the failure
        is a schema mismatch rather than a missing-signature afterthought.
        """
        decoded = _decode_bounded_json_object(document)
        expected = {"authorization", "implementation_scope", "issuer_signature", "schema_version"}
        if set(decoded) != expected:
            raise IssueAgentAuthorizationError("signed authorization document schema mismatch")
        if decoded["schema_version"] != ISSUE_AGENT_SIGNED_AUTHORIZATION_SCHEMA_VERSION:
            raise IssueAgentAuthorizationError("unknown signed authorization schema version")
        if not isinstance(decoded["issuer_signature"], str):
            raise IssueAgentIssuerError("issuer_signature must be text")
        payload = decoded["authorization"]
        if not isinstance(payload, dict):
            raise IssueAgentAuthorizationError("signed authorization must carry a JSON object payload")
        scope_payload = decoded["implementation_scope"]
        if not isinstance(scope_payload, dict):
            raise IssueAgentAuthorizationError("signed authorization implementation_scope must be an object")
        try:
            scope = TaskScopeContract.from_dict(scope_payload)
        except ValueError as error:
            raise IssueAgentAuthorizationError(str(error)) from None
        return cls(
            authorization=IssueAgentAuthorization._from_mapping(payload),
            implementation_scope=scope,
            issuer_signature=decoded["issuer_signature"],
        )

    def to_json(self) -> str:
        return _canonical_json(
            {
                "authorization": asdict(self.authorization),
                "implementation_scope": asdict(self.implementation_scope),
                "issuer_signature": self.issuer_signature,
                "schema_version": self.schema_version,
            }
        )


_EXECUTION_CONTRACT_PREFIX = "<!-- hunter-execution-contract-v1\n"
_EXECUTION_CONTRACT_SUFFIX = "\n-->"


_EXECUTION_CONTRACT_REF_PREFIX = "<!-- hunter-execution-contract-ref-v1\n"


def execution_contract_reference(body: str) -> dict[str, Any] | None:
    marker = "<!-- hunter-execution-contract-ref-v1"
    if marker not in body:
        return None
    if (
        body.count(marker) != 1
        or body.count(_EXECUTION_CONTRACT_REF_PREFIX) != 1
        or "<!-- hunter-execution-contract-v1" in body
    ):
        raise IssueAgentAuthorizationError("related execution contract reference is ambiguous")
    start = body.index(_EXECUTION_CONTRACT_REF_PREFIX)
    end = body.find(_EXECUTION_CONTRACT_SUFFIX, start + len(_EXECUTION_CONTRACT_REF_PREFIX))
    if end < 0:
        raise IssueAgentAuthorizationError("related execution contract reference not closed")
    try:
        pointer = json.loads(
            body[start + len(_EXECUTION_CONTRACT_REF_PREFIX) : end], object_pairs_hook=_reject_duplicate_json_keys
        )
        source = body[:start] + body[end + len(_EXECUTION_CONTRACT_SUFFIX) :]
        if (
            not isinstance(pointer, dict)
            or set(pointer) != {"schema_version", "comment_id", "owner_id", "source_sha256", "contract_sha256"}
            or pointer["schema_version"] != "hunter-execution-contract-ref-v1"
            or any(type(pointer[k]) is not int or pointer[k] <= 0 for k in ("comment_id", "owner_id"))
            or pointer["source_sha256"] != hashlib.sha256(source.encode()).hexdigest()
            or not isinstance(pointer["contract_sha256"], str)
            or re.fullmatch(r"[0-9a-f]{64}", pointer["contract_sha256"]) is None
        ):
            raise ValueError("invalid reference")
        return pointer
    except (ValueError, TypeError, KeyError) as error:
        raise IssueAgentAuthorizationError("related execution contract reference source or digest invalid") from error


def resolve_issue_execution_contract(
    body: str,
    *,
    related_comment: Mapping[str, Any] | None = None,
    repository: str | None = None,
    issue_number: int | None = None,
    owner_login: str | None = None,
) -> dict[str, Any] | None:
    """Project an explicit owner-classified, exact signed Issue source.

    This is not a summarizer. Every source byte belongs to a contiguous
    authenticated range. The owner authorizes the full Issue body and the
    classification together through the existing signed authorization.
    Historical ranges remain in the signed original / Source Handling intake.
    Mission, acceptance criteria and permanent policy sections cannot be
    classified as history. An absent contract preserves the v1 task unchanged.
    """
    if not isinstance(body, str):
        raise IssueAgentAuthorizationError("execution contract requires the exact Issue body")
    pointer = execution_contract_reference(body)
    if pointer is not None:
        comment = related_comment
        if (
            not isinstance(comment, Mapping)
            or not repository
            or not issue_number
            or not owner_login
            or comment.get("id") != pointer["comment_id"]
            or comment.get("issue_url") != f"https://api.github.com/repos/{repository}/issues/{issue_number}"
            or not isinstance(comment.get("user"), Mapping)
            or comment["user"].get("login") != owner_login
            or comment["user"].get("id") != pointer["owner_id"]
            or not isinstance(comment.get("body"), str)
            or hashlib.sha256(comment["body"].encode()).hexdigest() != pointer["contract_sha256"]
        ):
            raise IssueAgentAuthorizationError("related owner execution contract is absent, foreign or changed")
        start = body.index(_EXECUTION_CONTRACT_REF_PREFIX)
        end = body.index(_EXECUTION_CONTRACT_SUFFIX, start + len(_EXECUTION_CONTRACT_REF_PREFIX))
        body = (
            body[:start]
            + _EXECUTION_CONTRACT_PREFIX
            + comment["body"]
            + _EXECUTION_CONTRACT_SUFFIX
            + body[end + len(_EXECUTION_CONTRACT_SUFFIX) :]
        )
    elif related_comment is not None:
        raise IssueAgentAuthorizationError("unreferenced related owner execution contract")
    marker = "<!-- hunter-execution-contract-v1"
    if marker not in body:
        return None
    if body.count(marker) != 1 or body.count(_EXECUTION_CONTRACT_PREFIX) != 1:
        raise IssueAgentAuthorizationError("execution contract marker is ambiguous")
    start = body.index(_EXECUTION_CONTRACT_PREFIX)
    end = body.find(_EXECUTION_CONTRACT_SUFFIX, start + len(_EXECUTION_CONTRACT_PREFIX))
    if end < 0:
        raise IssueAgentAuthorizationError("execution contract is not closed")
    try:
        contract = json.loads(
            body[start + len(_EXECUTION_CONTRACT_PREFIX) : end], object_pairs_hook=_reject_duplicate_json_keys
        )
    except (ValueError, TypeError) as error:
        raise IssueAgentAuthorizationError("execution contract JSON is invalid") from error
    source = body[:start] + body[end + len(_EXECUTION_CONTRACT_SUFFIX) :]
    raw = source.encode("utf-8")
    sha = hashlib.sha256(raw).hexdigest()
    if (
        not isinstance(contract, dict)
        or not {"schema_version", "source_sha256", "ranges", "objective"}
        <= set(contract)
        <= {"schema_version", "source_sha256", "ranges", "objective", "editable_paths"}
        or contract["schema_version"] != "hunter-execution-contract-v1"
        or contract["source_sha256"] != sha
    ):
        raise IssueAgentAuthorizationError("execution contract source identity differs from exact Issue")
    rows = contract["ranges"]
    objective = contract["objective"]
    if (
        not isinstance(objective, str)
        or not objective.strip()
        or not isinstance(rows, list)
        or not 1 <= len(rows) <= 256
    ):
        raise IssueAgentAuthorizationError("invalid owner execution contract objective or range inventory")
    active: list[tuple[int, int, str, list[str]]] = []
    active_scope_paths: set[str] = set()
    cursor = 0
    scope_count = 0
    for row in rows:
        if not isinstance(row, dict) or not {"start", "end", "kind", "sha256", "reason"} <= set(row) <= {
            "start",
            "end",
            "kind",
            "sha256",
            "reason",
            "paths",
        }:
            raise IssueAgentAuthorizationError("execution contract range schema mismatch")
        lo, hi, kind = row["start"], row["end"], row["kind"]
        applies = row.get("paths", [])
        if (
            not isinstance(applies, list)
            or not all(isinstance(p, str) and p for p in applies)
            or len(set(applies)) != len(applies)
            or (applies and kind != "REQUIRED")
        ):
            raise IssueAgentAuthorizationError("execution contract scoped requirement shape invalid")
        if (
            type(lo) is not int
            or type(hi) is not int
            or lo != cursor
            or not lo < hi <= len(raw)
            or (lo and raw[lo - 1 : lo] != b"\n")
            or (hi < len(raw) and raw[hi - 1 : hi] != b"\n")
            or not isinstance(kind, str)
            or kind not in {"REQUIRED", "HISTORY", "SCOPE"}
            or not isinstance(row["reason"], str)
            or not row["reason"].strip()
            or hashlib.sha256(raw[lo:hi]).hexdigest() != row["sha256"]
        ):
            raise IssueAgentAuthorizationError("execution contract source range is incomplete, stale or invalid")
        try:
            text = raw[lo:hi].decode("utf-8", errors="strict")
        except UnicodeDecodeError as error:
            raise IssueAgentAuthorizationError("execution contract range splits UTF-8 bytes") from error
        if kind == "SCOPE":
            # The active machine scope is bound elsewhere by the existing
            # one-scope parser and signed authorization, not task prose.
            if re.fullmatch(r"<!-- hunter-task-scope-v1\n(?:(?!\n-->).)*\n-->\s*", text, flags=re.DOTALL) is None:
                raise IssueAgentAuthorizationError("execution contract scope range is not exactly active metadata")
            scope_count += 1
            try:
                scope_meta = json.loads(
                    text.split("\n", 1)[1].rsplit("\n-->", 1)[0], object_pairs_hook=_reject_duplicate_json_keys
                )
                allowed = scope_meta["allowed_paths"]
                if not isinstance(allowed, list) or not all(isinstance(p, str) for p in allowed):
                    raise ValueError("invalid scope paths")
                active_scope_paths = set(allowed)
            except (KeyError, ValueError, TypeError) as error:
                raise IssueAgentAuthorizationError("execution contract active scope metadata invalid") from error
        elif kind == "REQUIRED":
            active.append((lo, hi, text, applies))
        cursor = hi
    if cursor != len(raw) or scope_count != 1 or source.count("<!-- hunter-task-scope-v1\n") != 1 or not active:
        raise IssueAgentAuthorizationError("execution contract source coverage or active scope missing")

    if any(not set(paths) <= active_scope_paths for _, _, _, paths in active):
        raise IssueAgentAuthorizationError("execution contract requirement names paths outside active scope")
    editable = contract.get("editable_paths")
    if editable is not None and (
        not isinstance(editable, list)
        or not editable
        or not all(isinstance(p, str) for p in editable)
        or len(set(editable)) != len(editable)
        or not set(editable) <= active_scope_paths
    ):
        raise IssueAgentAuthorizationError("execution contract editable paths exceed active scope")
    # Minimum Necessary Complexity (#532 owner comment 8238412011). Permission
    # to inspect a path is not a demonstrated reason to edit it. The existing
    # authenticated REQUIRED ranges already carry exact source bytes, owner
    # classification and a nonempty reason; proposed editable paths must each
    # have a positive binding to one such scoped requirement. The owner may
    # support multiple paths with the same requirement. No second authority or
    # inferred semantic judgement is introduced.
    if editable is not None:
        required_paths = {path for _, _, _, paths in active for path in paths}
        if not set(editable) <= required_paths:
            raise IssueAgentAuthorizationError("execution contract editable path lacks owner-classified necessity")

    # Never allow an apparently historical range to erase the existing issue
    # governing criteria. Include all continuation/sub-detail bytes verbatim
    # through the next real markdown heading.
    headings = list(re.finditer(rb"(?m)^[ \t]*(#{1,6})[ \t]+([^\r\n]+)", raw))
    protected = set()
    for i, match in enumerate(headings):
        title = match.group(2).decode("utf-8").strip().strip("#").strip().casefold()
        if title in {"mission", "acceptance criteria"} or title.startswith("permanent "):
            if title in {"mission", "acceptance criteria"}:
                protected.add(title)
            stop = headings[i + 1].start() if i + 1 < len(headings) else len(raw)
            position = match.start()
            for lo, hi, _, paths in active:
                if not paths and lo <= position < hi:
                    position = min(stop, hi)
                if position == stop:
                    break
            if position != stop:
                raise IssueAgentAuthorizationError(
                    "execution contract omits governing Mission, Acceptance Criteria or permanent policy"
                )
    if protected != {"mission", "acceptance criteria"}:
        raise IssueAgentAuthorizationError("execution contract lacks governing Mission or Acceptance Criteria")
    projections = []
    offset = 0
    for _, _, text, paths in active:
        data = text.encode("utf-8")
        projections.append(
            {"start": offset, "end": offset + len(data), "sha256": hashlib.sha256(data).hexdigest(), "paths": paths}
        )
        offset += len(data)
    return {
        "source_sha256": sha,
        "contract_sha256": hashlib.sha256(_canonical_json(contract).encode("utf-8")).hexdigest(),
        "objective": objective,
        "required_text": "".join(text for _, _, text, _ in active),
        "sections": projections,
        **({"editable_paths": editable} if editable is not None else {}),
    }


def issue_agent_task_text(
    authorization: IssueAgentAuthorization, *, execution_contract: dict[str, Any] | None = None
) -> str:
    """Map one authorization to its exact caller task text.

    Deterministic and lossless over the three Issue-content fields, emitted as
    canonical JSON so the untrusted parts stay individually delimited all the way
    into the Smart Prompt Machine's own ``untrusted_user_task`` wrapper. It
    carries no routing, provider, destination or merge coordinate, because no
    such coordinate is ever taken from Issue text.
    """
    text: dict[str, Any] = {
        "issue_body": strip_task_scope_block(authorization.issue_body),
        "issue_title": authorization.issue_title,
        "issue_url": authorization.issue_url,
    }
    if execution_contract is None:
        execution_contract = resolve_issue_execution_contract(authorization.issue_body)
    if execution_contract is not None:
        text["issue_body"] = execution_contract["required_text"]
        text["execution_contract"] = {key: value for key, value in execution_contract.items() if key != "required_text"}
    if isinstance(authorization, IssueAgentRemediationAuthorization):
        assert authorization.remediation is not None
        if is_validator_recovery(authorization.remediation):
            # ADR 0039 L10: the task again from the same base, plus the exact trusted findings of the failed attempt.
            text["validator_ruff_recovery_of_branch"] = authorization.remediation["branch"]
            text["validator_ruff_failed_base_sha"] = authorization.remediation["bound_head_sha"]
            text["validator_ruff_findings"] = authorization.remediation["validator_failure"]["diagnostics"]
            text["validator_ruff_instruction"] = (
                "A previous attempt at this task was refused before publication because Ruff reported these findings "
                "on the files it wrote. That attempt is not available. Complete the task from the base and do not "
                "reintroduce these findings."
            )
        elif is_timeout_recovery(authorization.remediation):
            # Issue #705: the task again from the same base; the timed-out attempt left no result to continue.
            text["timeout_recovery_of_branch"] = authorization.remediation["branch"]
            text["timeout_failed_base_sha"] = authorization.remediation["bound_head_sha"]
            text["timeout_instruction"] = (
                "A previous attempt at this task reached its execution time budget before producing a result. "
                "That attempt is not available. Complete the task from the base, favouring the smallest change "
                "that satisfies the Issue."
            )
        elif is_preflight_recovery(authorization.remediation):
            # ADR 0039 L9: a bounded recovery task -- the exact failing tests of the exact failed head.
            text["preflight_recovery_of_branch"] = authorization.remediation["branch"]
            text["preflight_failed_head_sha"] = authorization.remediation["bound_head_sha"]
            text["preflight_failed_tests"] = [
                {"test_id": item["test_id"], "reason": item["reason"]}
                for item in authorization.remediation["preflight_failure"]["failed_tests"]
            ]
        else:
            # ADR 0039 L4: a bounded remediation task -- the exact findings, never a repository rediscovery.
            text["remediation_of_pull_request"] = authorization.remediation["pull_request_number"]
            text["review_findings"] = [
                {"path": item["path"], "claim": item["claim"]} for item in authorization.remediation["findings"]
            ]
    return _canonical_json(text)


def issue_agent_intake_reference(authorization: IssueAgentAuthorization) -> EvidenceIntakeReference:
    """Build the deterministic ADR 0036 intake reference for one authorization.

    Identity coordinates come from the repository and Issue number, so the same
    Issue at the same content always resolves to the same governed document
    scope. Metadata is restricted to the two operational fields the Issue Source
    boundary accepts, and the label recorded is the governed constant rather than
    whatever labels the Issue happens to carry.
    """
    if not strip_task_scope_block(authorization.issue_body).strip():
        raise IssueAgentAuthorizationError("an authorized Issue must carry body content to execute")
    identity = f"github-issue:{authorization.repository}#{authorization.issue_number}"
    return EvidenceIntakeReference(
        source_evidence_id=identity,
        raw_evidence_id=f"{identity}:body",
        normalized_evidence_id=f"{identity}:body:normalized",
        candidate_id=authorization.authorization_id,
        identity_resolution_status="resolved",
        source_url=authorization.issue_url,
        source_provider="github",
        source_type="issue",
        source_claimed_authority="repository-owner",
        title=authorization.issue_title,
        content=strip_task_scope_block(authorization.issue_body),
        metadata={
            "issue_number": authorization.issue_number,
            "labels": [ISSUE_AGENT_AUTHORIZATION_LABEL],
        },
    )


def issue_agent_document_id(authorization: IssueAgentAuthorization) -> str:
    """The canonical Evidence document identity for one authorized Issue."""
    return evidence_document_id(issue_agent_intake_reference(authorization))


def issue_agent_task_request(
    authorization: IssueAgentAuthorization, *, execution_contract: dict[str, Any] | None = None
) -> PromptTaskRequest:
    """Map one authorization deterministically onto exactly one task request."""
    return PromptTaskRequest(
        document_id=issue_agent_document_id(authorization),
        execution_owner_id=authorization.authorization_id,
        task_key=ISSUE_AGENT_TASK_KEY,
        task_text=issue_agent_task_text(authorization, execution_contract=execution_contract),
    )


@dataclass(frozen=True, slots=True)
class IssueAgentExecutionTarget:
    """Where one authorization executes: its own branch, forked at its exact base.

    Every field is derived from the verified signed authorization by
    ``derive_execution_target``. Nothing here is configurable, and nothing here
    is taken from Issue text, deployment configuration or provider output.
    """

    authorization_id: str
    issue_number: int
    repository: str
    branch: str
    base_ref: str
    base_sha: str


def issue_agent_execution_branch(authorization: IssueAgentAuthorization) -> str:
    """The deterministic candidate branch ``issue-<n>-<16 hex of the identity digest>``.

    The branch binds the governing Issue in the shape the governance chain reads
    (``issue-<n>-...``), and the digest binds it to exactly one authorization: a
    changed Issue, scope or base is a new authorization and so a new branch.
    """
    prefix, separator, digest = authorization.authorization_id.partition(":")
    if (
        prefix != ISSUE_AGENT_AUTHORIZATION_IDENTITY_PREFIX
        or not separator
        or _AUTHORIZATION_DIGEST_RE.fullmatch(digest) is None
    ):
        raise IssueAgentAuthorizationError("authorization identity is not a canonical digest identity")
    return f"issue-{authorization.issue_number}-{digest[:ISSUE_AGENT_BRANCH_DIGEST_LENGTH]}"


def derive_execution_target(signed: SignedIssueAgentAuthorization) -> IssueAgentExecutionTarget:
    """Derive the execution target from the signed authorization, or refuse it.

    Pure and side-effect free, so it runs before the ledger claim: a document
    whose target cannot be derived is refused without consuming its identity.
    """
    authorization = signed.authorization
    scope = signed.implementation_scope
    if scope.task_id != authorization.authorization_id:
        raise IssueAgentAuthorizationError("implementation scope task_id must bind authorization identity")
    if _COMMIT_SHA_RE.fullmatch(scope.base_sha) is None:
        raise IssueAgentAuthorizationError("signed implementation scope must pin an exact lowercase base_sha")
    if scope.base_ref != ISSUE_AGENT_BASE_REF:
        raise IssueAgentAuthorizationError(
            f"signed implementation scope base_ref must be {ISSUE_AGENT_BASE_REF!r}, the only admitted base"
        )
    if isinstance(authorization, IssueAgentRemediationAuthorization):
        assert authorization.remediation is not None
        branch = authorization.remediation["branch"]
        if scope.base_sha != authorization.remediation["bound_head_sha"]:
            raise IssueAgentAuthorizationError("a remediation's signed base must be the exact PR head it remediates")
    else:
        branch = issue_agent_execution_branch(authorization)
    if not fnmatchcase(branch, scope.branch_pattern):
        raise IssueAgentAuthorizationError(
            f"execution branch {branch!r} does not match the signed branch_pattern {scope.branch_pattern!r}"
        )
    return IssueAgentExecutionTarget(
        authorization_id=authorization.authorization_id,
        issue_number=authorization.issue_number,
        repository=authorization.repository,
        branch=branch,
        base_ref=scope.base_ref,
        base_sha=scope.base_sha,
    )


@dataclass(frozen=True, slots=True)
class IssueAgentLedgerEntry:
    """The durable execution-ownership row for one authorization."""

    authorization_id: str
    authorization_digest: str
    state: str
    document_id: str | None
    build_record_id: str | None
    envelope_id: str | None
    handoff_document: str | None
    failed_at: str | None
    failure_type: str | None
    failure_message: str | None
    owner_instance_id: str | None
    leased_at: str | None
    lease_expires_at: str | None
    claimed_at: str | None = None
    dispatched_at: str | None = None
    completed_at: str | None = None
    execution_branch: str | None = None
    base_sha: str | None = None
    provider: str | None = None
    head_after: str | None = None
    failure_code: str | None = None
    failure_attempts: str | None = None


class IssueAgentExecutionLedger:
    """Durable, restart-surviving execution ownership for Issue authorizations.

    Ownership is claimed before any execution work happens and is never released
    on failure. A crash between the claim and the dispatch therefore leaves a row
    that refuses the next attempt, which is the fail-closed choice: a duplicate
    execution can push commits, while a refused retry cannot.

    Every active row is owned by exactly one issuer instance and carries a
    renewable lease. The owning instance extends the lease while its provider is
    still genuinely running, so a lapsed lease is the deterministic fail-closed
    signal that the owner is no longer running the provider. Startup recovery
    therefore never touches a row whose foreign lease is still valid, which is
    what a rolling deployment of multiple issuer instances relies on: the old
    instance keeps its live executions instead of having them failed underneath
    it by the instance that happens to boot next.
    """

    __slots__ = ("_path", "_instance_id")

    def __init__(self, path: str | Path, *, instance_id: str | None = None) -> None:
        self._path = Path(path)
        self._instance_id = instance_id or _new_ledger_instance_id()
        if instance_id is None:
            logging.getLogger(__name__).warning(
                "Issue Agent execution ledger created without an explicit instance id; "
                "adopting %s for this process only",
                self._instance_id,
            )
        self._path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as connection:
            connection.execute(_LEDGER_SCHEMA)
            columns = {str(row["name"]) for row in connection.execute(f"PRAGMA table_info({_LEDGER_TABLE})").fetchall()}
            for name in _LEDGER_MIGRATED_COLUMNS:
                if name not in columns:
                    connection.execute(f"ALTER TABLE {_LEDGER_TABLE} ADD COLUMN {name} TEXT")
            connection.commit()

    @property
    def path(self) -> Path:
        return self._path

    @property
    def instance_id(self) -> str:
        """The stable issuer instance identity that owns this ledger's rows."""
        return self._instance_id

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self._path, timeout=30.0, isolation_level=None)
        connection.row_factory = sqlite3.Row
        return connection

    def entry(self, authorization_id: str) -> IssueAgentLedgerEntry | None:
        with closing(self._connect()) as connection:
            row = connection.execute(
                f"SELECT * FROM {_LEDGER_TABLE} WHERE authorization_id = ?",
                (authorization_id,),
            ).fetchone()
        if row is None:
            return None
        return IssueAgentLedgerEntry(
            authorization_id=str(row["authorization_id"]),
            authorization_digest=str(row["authorization_digest"]),
            state=str(row["state"]),
            document_id=row["document_id"],
            build_record_id=row["build_record_id"],
            envelope_id=row["envelope_id"],
            handoff_document=row["handoff_document"],
            failed_at=row["failed_at"],
            failure_type=row["failure_type"],
            failure_message=row["failure_message"],
            owner_instance_id=row["owner_instance_id"],
            leased_at=row["leased_at"],
            lease_expires_at=row["lease_expires_at"],
            claimed_at=row["claimed_at"],
            dispatched_at=row["dispatched_at"],
            completed_at=row["completed_at"],
            execution_branch=row["execution_branch"],
            base_sha=row["base_sha"],
            provider=row["provider"],
            head_after=row["head_after"],
            failure_code=row["failure_code"],
            failure_attempts=row["failure_attempts"],
        )

    def claim(self, authorization: IssueAgentAuthorization, *, claimed_at: datetime) -> None:
        """Take durable ownership of one authorization or refuse the execution."""
        moment = _aware_utc("ledger claim time", claimed_at)
        expires_at = moment + timedelta(seconds=ISSUE_AGENT_LEDGER_LEASE_SECONDS)
        with closing(self._connect()) as connection:
            try:
                connection.execute("BEGIN IMMEDIATE")
                existing = connection.execute(
                    f"SELECT state FROM {_LEDGER_TABLE} WHERE authorization_id = ?",
                    (authorization.authorization_id,),
                ).fetchone()
                if existing is not None:
                    raise IssueAgentReplayError(
                        f"authorization was already claimed in state {str(existing['state'])!r}"
                    )
                connection.execute(
                    f"INSERT INTO {_LEDGER_TABLE} "
                    "(authorization_id, authorization_digest, state, claimed_at, "
                    "owner_instance_id, leased_at, lease_expires_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (
                        authorization.authorization_id,
                        authorization.content_digest,
                        _STATE_CLAIMED,
                        moment.isoformat(),
                        self._instance_id,
                        moment.isoformat(),
                        expires_at.isoformat(),
                    ),
                )
                connection.execute("COMMIT")
            except sqlite3.IntegrityError:
                connection.execute("ROLLBACK")
                raise IssueAgentReplayError("authorization was already claimed by a concurrent execution") from None
            except BaseException:
                connection.execute("ROLLBACK")
                raise

    def record_dispatch(
        self,
        authorization: IssueAgentAuthorization,
        *,
        document_id: str,
        build_record_id: str,
        envelope_id: str,
        handoff_document: str,
        target: IssueAgentExecutionTarget,
        dispatched_at: datetime,
    ) -> None:
        """Record the exact handoff and execution target durably *before* the runtime sees them."""
        if not isinstance(target, IssueAgentExecutionTarget) or target.authorization_id != (
            authorization.authorization_id
        ):
            raise IssueAgentExecutionError("ledger dispatch requires the execution target of this authorization")
        moment = _aware_utc("ledger dispatch time", dispatched_at)
        expires_at = moment + timedelta(seconds=ISSUE_AGENT_LEDGER_LEASE_SECONDS)
        self._advance(
            authorization,
            sql=(
                f"UPDATE {_LEDGER_TABLE} SET state = ?, document_id = ?, build_record_id = ?, "
                "envelope_id = ?, handoff_document = ?, execution_branch = ?, base_sha = ?, dispatched_at = ?, "
                "leased_at = ?, lease_expires_at = ? "
                "WHERE authorization_id = ? AND authorization_digest = ? AND state = ? "
                "AND owner_instance_id = ? AND lease_expires_at > ?"
            ),
            parameters=(
                _STATE_DISPATCHED,
                document_id,
                build_record_id,
                envelope_id,
                handoff_document,
                target.branch,
                target.base_sha,
                moment.isoformat(),
                moment.isoformat(),
                expires_at.isoformat(),
                authorization.authorization_id,
                authorization.content_digest,
                _STATE_CLAIMED,
                self._instance_id,
                moment.isoformat(),
            ),
            failure="ledger dispatch state is not the exact claimed authorization owned by this instance",
        )

    def complete(
        self,
        authorization: IssueAgentAuthorization,
        *,
        completed_at: datetime,
        provider: str | None = None,
        head_after: str | None = None,
    ) -> None:
        """Mark one authorization finished after the runtime returned a receipt."""
        moment = _aware_utc("ledger completion time", completed_at).isoformat()
        self._advance(
            authorization,
            sql=(
                f"UPDATE {_LEDGER_TABLE} SET state = ?, completed_at = ?, provider = ?, head_after = ? "
                "WHERE authorization_id = ? AND authorization_digest = ? AND state = ? "
                "AND owner_instance_id = ?"
            ),
            parameters=(
                _STATE_COMPLETED,
                moment,
                provider,
                head_after,
                authorization.authorization_id,
                authorization.content_digest,
                _STATE_DISPATCHED,
                self._instance_id,
            ),
            failure="ledger completion requires the exact dispatched authorization owned by this instance",
        )

    def fail(
        self,
        authorization: IssueAgentAuthorization,
        *,
        failed_at: datetime,
        failure_type: str,
        failure_message: str,
        failure_code: str | None = None,
        failure_attempts: str | None = None,
    ) -> None:
        """Persist a terminal failure without ever releasing replay ownership."""
        moment = _aware_utc("ledger failure time", failed_at).isoformat()
        kind = str(failure_type).strip() or "ExecutionError"
        message = str(failure_message).strip() or kind
        if len(message) > 2000:
            message = message[:2000]
        code = failure_code if failure_code in ISSUE_AGENT_FAILURE_CODES else "EXECUTION_ERROR"
        attempts = failure_attempts[:4000] if isinstance(failure_attempts, str) else None

        self._advance(
            authorization,
            sql=(
                f"UPDATE {_LEDGER_TABLE} "
                "SET state = ?, failed_at = ?, failure_type = ?, failure_message = ?, "
                "failure_code = ?, failure_attempts = ? "
                "WHERE authorization_id = ? AND authorization_digest = ? "
                "AND state IN (?, ?) AND owner_instance_id = ?"
            ),
            parameters=(
                _STATE_FAILED,
                moment,
                kind,
                message,
                code,
                attempts,
                authorization.authorization_id,
                authorization.content_digest,
                _STATE_CLAIMED,
                _STATE_DISPATCHED,
                self._instance_id,
            ),
            failure="ledger failure requires an active exact authorization owned by this instance",
        )

    def renew_lease(
        self,
        authorization: IssueAgentAuthorization,
        *,
        health_at: datetime,
    ) -> None:
        """Extend the execution lease while this instance is still running it.

        A live provider keeps its row non-terminal forever, so an instance that
        boots while it runs must never fail it closed. Replay ownership is
        untouched by renewal: it never resets a terminal row and never lets a
        foreign instance reclaim the authorization.
        """
        moment = _aware_utc("ledger lease health time", health_at)
        expires_at = moment + timedelta(seconds=ISSUE_AGENT_LEDGER_LEASE_SECONDS)
        self._advance(
            authorization,
            sql=(
                f"UPDATE {_LEDGER_TABLE} SET leased_at = ?, lease_expires_at = ? "
                "WHERE authorization_id = ? AND authorization_digest = ? AND state = ? "
                "AND owner_instance_id = ?"
            ),
            parameters=(
                moment.isoformat(),
                expires_at.isoformat(),
                authorization.authorization_id,
                authorization.content_digest,
                _STATE_DISPATCHED,
                self._instance_id,
            ),
            failure="ledger lease renewal requires the exact dispatched authorization owned by this instance",
        )

    def recover_expired_on_startup(self, *, failed_at: datetime) -> int:
        """Fail closed only incomplete rows whose execution lease has lapsed.

        A row whose foreign lease is still valid is proof that another live
        issuer instance still runs that provider, so this instance must leave it
        alone; that is exactly the overlap a rolling deployment or the
        multiple-instance configuration produces. An incomplete row whose lease
        has lapsed means the owning instance stopped renewing it before a
        terminal outcome, so it may be failed closed. Rows with no recorded
        lease (pre-upgrade or otherwise unclaimable) are never guessed at and
        stay as they are. Replay ownership remains held forever: recovery never
        retries an uncertain authorization and therefore cannot double-execute
        it, and lease expiry never permits a reclaim.
        """
        moment = _aware_utc("ledger startup recovery time", failed_at).isoformat()
        with closing(self._connect()) as connection:
            try:
                connection.execute("BEGIN IMMEDIATE")
                cursor = connection.execute(
                    f"UPDATE {_LEDGER_TABLE} "
                    "SET state = ?, failed_at = ?, failure_type = ?, failure_message = ?, failure_code = ? "
                    "WHERE state IN (?, ?) "
                    "AND lease_expires_at IS NOT NULL AND lease_expires_at < ?",
                    (
                        _STATE_FAILED,
                        moment,
                        "ProcessRestart",
                        "issuer lease expired before a durable terminal outcome",
                        "PROCESS_RESTART",
                        _STATE_CLAIMED,
                        _STATE_DISPATCHED,
                        moment,
                    ),
                )
                connection.execute("COMMIT")
                return int(cursor.rowcount)
            except BaseException:
                connection.execute("ROLLBACK")
                raise

    def _advance(
        self,
        authorization: IssueAgentAuthorization,
        *,
        sql: str,
        parameters: tuple[Any, ...],
        failure: str,
    ) -> None:
        del authorization
        with closing(self._connect()) as connection:
            try:
                connection.execute("BEGIN IMMEDIATE")
                cursor = connection.execute(sql, parameters)
                if cursor.rowcount != 1:
                    raise IssueAgentExecutionError(failure)
                connection.execute("COMMIT")
            except BaseException:
                connection.execute("ROLLBACK")
                raise


@dataclass(frozen=True, slots=True)
class IssueAgentExecutionReceipt:
    """Non-secret proof of one governed Issue execution."""

    authorization_id: str
    document_id: str
    build_record_id: str
    envelope_id: str
    handoff_document: str
    fallback: AgentFallbackRuntimeReceipt
    schema_version: str = ISSUE_AGENT_EXECUTION_RECEIPT_SCHEMA_VERSION

    def to_json(self) -> str:
        payload = {
            "authorization_id": self.authorization_id,
            "build_record_id": self.build_record_id,
            "document_id": self.document_id,
            "envelope_id": self.envelope_id,
            "fallback": json.loads(self.fallback.to_json()),
            "handoff_document": self.handoff_document,
            "schema_version": self.schema_version,
        }
        return _canonical_json(payload)


class IssueAgentFallbackRuntime(Protocol):
    """The fallback runtime seam: the handoff unchanged, plus where it executes.

    The target is always the one ``derive_execution_target`` derived from the
    signed authorization and recorded in the ledger before dispatch.
    """

    def dispatch(self, document: str | bytes, target: IssueAgentExecutionTarget) -> AgentFallbackRuntimeReceipt: ...


@dataclass(frozen=True, slots=True)
class IssueAgentExecutionConfiguration:
    """Operational configuration captured once at trusted bootstrap.

    Nothing here is reachable from Issue text, and nothing here is re-read from
    the environment later: a mid-run environment mutation cannot move the
    execution to another repository, workspace root or authority database. The
    branch and base are not configuration at all; they come from the signed
    authorization.
    """

    repository: str
    owner_login: str
    evidence_database: Path
    repository_checkout: Path
    source_handling_verification_key: bytes
    source_handling_operator_root: SourceHandlingOperatorRoot
    # Supplied only by an authenticated trusted runtime bootstrap, not Issue text or arbitrary environment.
    runtime_capacity: VerifiedRuntimeCapacity | None = None

    @classmethod
    def from_environment(cls, environ: Mapping[str, str] | None = None) -> IssueAgentExecutionConfiguration:
        source = os.environ if environ is None else environ
        key_hex = _required_text(SOURCE_HANDLING_VERIFICATION_KEY_ENV, source.get(SOURCE_HANDLING_VERIFICATION_KEY_ENV))
        try:
            verification_key = bytes.fromhex(key_hex)
        except ValueError:
            raise IssueAgentConfigurationError(
                f"{SOURCE_HANDLING_VERIFICATION_KEY_ENV} must be a hex-encoded Ed25519 public key"
            ) from None
        operator_root = SourceHandlingOperatorRoot(
            genesis_rule_sha256=_required_text(
                SOURCE_HANDLING_GENESIS_RULE_SHA256_ENV,
                source.get(SOURCE_HANDLING_GENESIS_RULE_SHA256_ENV),
            ),
            verification_key_sha256=_required_text(
                SOURCE_HANDLING_VERIFICATION_KEY_SHA256_ENV,
                source.get(SOURCE_HANDLING_VERIFICATION_KEY_SHA256_ENV),
            ),
        )
        return cls(
            repository=_required_text(REPOSITORY_ENV, source.get(REPOSITORY_ENV)),
            owner_login=_required_text(OWNER_LOGIN_ENV, source.get(OWNER_LOGIN_ENV)),
            evidence_database=Path(_required_text(EVIDENCE_DATABASE_ENV, source.get(EVIDENCE_DATABASE_ENV))),
            repository_checkout=Path(_required_text(REPOSITORY_CHECKOUT_ENV, source.get(REPOSITORY_CHECKOUT_ENV))),
            source_handling_verification_key=verification_key,
            source_handling_operator_root=operator_root,
        )


def build_production_source_handling_resolver(
    configuration: IssueAgentExecutionConfiguration,
    *,
    provenance_resolver: ProvenanceResolver,
) -> ProductionSourceHandlingAuthorityResolver:
    """Bind the ADR 0036 production read-only authority seam.

    The resolver is constructed from a read-only view, never from
    ``SourceHandlingAuthorityService``: the execution path must be able to read
    published authority and must never be able to publish it. An absent,
    unreadable or tampered authority history raises ``SourceHandlingBlockedError``
    from the view's own constructor, so a missing authority can never degrade to
    an in-memory test double.
    """
    view = SqliteSourceHandlingAuthorityReadView(
        configuration.evidence_database,
        verification_public_key=configuration.source_handling_verification_key,
        operator_root=configuration.source_handling_operator_root,
        provenance_resolver=provenance_resolver,
    )
    return ProductionSourceHandlingAuthorityResolver(view)


def _workspace_runtime(
    configuration: IssueAgentExecutionConfiguration, environ: Mapping[str, str]
) -> IssueAgentFallbackRuntime:
    # Imported here: the workspace runtime builds on this module's contract.
    from hunter.automation.issue_agent_workspace import IssueAgentWorkspaceRuntime

    return IssueAgentWorkspaceRuntime(
        workspace_root=configuration.repository_checkout,
        repository=configuration.repository,
        environ=environ,
    )


def rehearsal_issue_body(base_sha: str) -> str:
    """The one canonical body (and task-scope block) of the S6 rehearsal identity for an exact base."""
    scope = {
        "branch_pattern": f"issue-{REHEARSAL_ISSUE_NUMBER}-*",
        "base_ref": ISSUE_AGENT_BASE_REF,
        "base_sha": base_sha,
        "allowed_paths": [REHEARSAL_RESULT_PATH],
        "prohibited_paths": list(REHEARSAL_PROHIBITED_PATHS),
    }
    return (
        "Non-publishing S6 rehearsal identity. Never executable: no model run, no branch, no pull request.\n"
        f"<!-- hunter-task-scope-v1\n{json.dumps(scope, sort_keys=True, separators=(',', ':'))}\n-->"
    )


def require_canonical_rehearsal_identity(signed: SignedIssueAgentAuthorization, *, owner_login: str) -> None:
    """Refuse anything but the complete canonical S6 rehearsal identity for the signed base.

    The producer builds from the same constants, so a K_AUTH-signed document that merely shares the title
    prefix (another Issue, branch pattern, allowed path, body or timestamp) is not a rehearsal identity.
    """
    authorization, scope = signed.authorization, signed.implementation_scope
    expected = (
        authorization.issue_number == REHEARSAL_ISSUE_NUMBER
        and authorization.issue_url == f"https://github.com/{authorization.repository}/issues/{REHEARSAL_ISSUE_NUMBER}"
        and authorization.issue_title == REHEARSAL_TITLE
        and authorization.issue_body == rehearsal_issue_body(scope.base_sha)
        and authorization.issue_updated_at == REHEARSAL_UPDATED_AT
        and authorization.authorized_by == owner_login
        and authorization.authorization_label == ISSUE_AGENT_AUTHORIZATION_LABEL
        and type(authorization) is IssueAgentAuthorization
        and scope.branch_pattern == f"issue-{REHEARSAL_ISSUE_NUMBER}-*"
        and scope.base_ref == ISSUE_AGENT_BASE_REF
        and _COMMIT_SHA_RE.fullmatch(scope.base_sha) is not None
        and scope.allowed_paths == (REHEARSAL_RESULT_PATH,)
        and scope.prohibited_paths == REHEARSAL_PROHIBITED_PATHS
    )
    if not expected:
        raise IssueAgentAuthorizationError("not the canonical S6 rehearsal identity")


def verify_signed_authorization(
    signed: SignedIssueAgentAuthorization,
    *,
    issuer_verifier: IssueAgentAuthorizationVerifier,
    repository: str,
    owner_login: str,
) -> IssueAgentAuthorization:
    """The canonical trusted-origin and binding checks, shared by every execution entry point.

    The issuer signature is verified first: the identity digest proves only that public claims are
    self-consistent, and only the signature proves the owner's ``issues:labeled`` event.
    """

    issuer_verifier.verify(signed)
    authorization = signed.authorization
    if authorization.issue_title.startswith(ISSUE_AGENT_REHEARSAL_TITLE_PREFIX):
        raise IssueAgentAuthorizationError("a rehearsal authorization is never executable")
    if signed.implementation_scope.task_id != authorization.authorization_id:
        raise IssueAgentAuthorizationError("implementation scope task_id must bind authorization identity")
    if authorization.repository != repository:
        raise IssueAgentAuthorizationError("authorization names a different repository than this deployment")
    if authorization.authorized_by != owner_login:
        raise IssueAgentAuthorizationError("only the configured repository owner may authorize execution")
    return authorization


@dataclass(frozen=True, slots=True)
class GovernedCompilation:
    """The canonical Issue-agent compilation path: ADR 0036 intake, SmartPromptMachine, ingress (ECA/DPM)."""

    boundary: IssueSourceTransientIntakeBoundary
    machine: SmartPromptMachine
    ingress: GovernedEngineeringTaskIngress


def compose_governed_compilation(
    *,
    repository: EvidenceIntelligenceRepository,
    source_handling_resolver: ProductionSourceHandlingAuthorityResolver,
    clock: Clock,
    engineering_context_authority: EngineeringContextAuthority | None = None,
    runtime_capacity: VerifiedRuntimeCapacity | None = None,
) -> GovernedCompilation:
    """Compose the existing authorities in their canonical order; the single definition of that order.

    ``engineering_context_authority`` carries the DPM knowledge overlay (ADR 0039 L2) into the SPM compile.
    """

    boundary = IssueSourceTransientIntakeBoundary(
        intake=EvidenceIntelligenceIntakeService(repository),
        resolver=source_handling_resolver,
        clock=clock,
    )
    profiles = ISSUE_AGENT_PROFILE_REGISTRY
    routes = ISSUE_AGENT_ROUTE_REGISTRY
    if runtime_capacity is not None:
        runtime_capacity.require_current(clock.now())
        profiles = PromptMachineProfileRegistry(
            (ENGINEERING_REVIEW_FIX_PROFILE, runtime_engineering_profile(runtime_capacity))
        )
        routes = PromptTaskRouteRegistry((ENGINEERING_REVIEW_FIX_ROUTE, ENGINEERING_IMPLEMENT_ROUTE), profiles=profiles)
    machine = SmartPromptMachine(
        repository=repository,
        profiles=profiles,
        routes=routes,
        source_handling_resolver=source_handling_resolver,
        clock=clock,
        engineering_context_authority=engineering_context_authority,
        runtime_capacity=runtime_capacity,
    )
    ingress = GovernedEngineeringTaskIngress(
        machine=machine,
        routes=routes,
        profiles=profiles,
    )
    return GovernedCompilation(boundary, machine, ingress)


class GovernedIssueAgentExecutionService:
    """The Issue #390 production composition root.

    One method, one authorization, one execution. It composes existing
    authorities in a fixed order and adds exactly one thing of its own: durable
    execution ownership, taken before work begins and advanced across the
    dispatch boundary.
    """

    __slots__ = (
        "_configuration",
        "_ledger",
        "_machine",
        "_ingress",
        "_boundary",
        "_fallback",
        "_verifier",
        "_issuer_verifier",
        "_clock",
        "_dpm",
        "_expected_lineage",
    )

    def __init__(
        self,
        *,
        configuration: IssueAgentExecutionConfiguration,
        repository: EvidenceIntelligenceRepository,
        source_handling_resolver: ProductionSourceHandlingAuthorityResolver,
        ledger: IssueAgentExecutionLedger,
        fallback: IssueAgentFallbackRuntime,
        verifier: PromptAutomationVerifier,
        issuer_verifier: IssueAgentAuthorizationVerifier,
        clock: Clock | None = None,
        engineering_context_authority: EngineeringContextAuthority | None = None,
        expected_lineage: Mapping[str, str] | None = None,
    ) -> None:
        if not isinstance(configuration, IssueAgentExecutionConfiguration):
            raise IssueAgentConfigurationError("the composition root requires captured bootstrap configuration")
        if not isinstance(repository, EvidenceIntelligenceRepository):
            raise IssueAgentConfigurationError("the composition root requires the canonical Evidence repository")
        if not isinstance(source_handling_resolver, ProductionSourceHandlingAuthorityResolver):
            raise IssueAgentConfigurationError(
                "the composition root requires the ADR 0036 production read-only Source Handling resolver"
            )
        if not isinstance(ledger, IssueAgentExecutionLedger):
            raise IssueAgentConfigurationError("the composition root requires the durable execution ledger")
        if type(verifier) is not PromptAutomationVerifier:
            raise IssueAgentConfigurationError("the composition root requires the process-bound issuer verifier")
        if type(issuer_verifier) is not IssueAgentAuthorizationVerifier:
            raise IssueAgentConfigurationError(
                "the composition root requires the bootstrap-captured Issue authorization verifier"
            )
        if not callable(getattr(fallback, "dispatch", None)):
            raise IssueAgentConfigurationError("the composition root requires the existing fallback runtime seam")
        self._configuration = configuration
        self._ledger = ledger
        self._fallback = fallback
        self._verifier = verifier
        self._issuer_verifier = issuer_verifier
        self._clock = clock or SystemClock()
        if engineering_context_authority is None:
            # Direct construction keeps the legacy default for isolated tests.
            # The production composition root below supplies an explicit,
            # overlay-bound authority and therefore does not use this fallback.
            engineering_context_authority = EngineeringContextAuthority()
        self._dpm = engineering_context_authority
        if expected_lineage is not None:
            if "adaptive_plan_sha256" in expected_lineage:
                raise IssueAgentConfigurationError("adaptive plan requires the native multi-unit executor role")
            required_digests = ("prompt_sha256", "dpm_context_sha256")
            if any(
                not isinstance(expected_lineage.get(key), str) or not expected_lineage[key] for key in required_digests
            ):
                raise IssueAgentConfigurationError(
                    "expected execution lineage must bind prompt and DPM context digests"
                )
        self._expected_lineage = expected_lineage
        composed = compose_governed_compilation(
            repository=repository,
            source_handling_resolver=source_handling_resolver,
            clock=self._clock,
            engineering_context_authority=engineering_context_authority,
            runtime_capacity=configuration.runtime_capacity,
        )
        self._boundary, self._machine, self._ingress = composed.boundary, composed.machine, composed.ingress

    @classmethod
    def from_environment(
        cls,
        *,
        provenance_resolver: ProvenanceResolver,
        environ: Mapping[str, str] | None = None,
        clock: Clock | None = None,
        knowledge_overlay: tuple[dict[str, Any], ...] | None = None,
        expected_lineage: Mapping[str, str] | None = None,
    ) -> GovernedIssueAgentExecutionService:
        """Compose the production path from operational configuration only.

        The canonical provenance resolver is supplied by the operator rather than
        read from the environment, because it is an authority callable and not a
        configuration value; there is deliberately no default, so an unwired
        deployment cannot silently resolve provenance as "absent but fine".
        """
        if expected_lineage is None:
            raise IssueAgentConfigurationError(
                "production execution requires prompt and DPM context digests bound at authorization"
            )
        source = os.environ if environ is None else environ
        configuration = IssueAgentExecutionConfiguration.from_environment(source)
        # Offline/reconstruction callers may still use the legacy compiler,
        # but production dispatch must not silently use its historical byte
        # profile. The existing Lifecycle verifies the runtime at both roles.
        if configuration.runtime_capacity is None:
            raise IssueAgentConfigurationError("production execution requires capacity-bound Lifecycle authorization")
        resolver = build_production_source_handling_resolver(
            configuration,
            provenance_resolver=provenance_resolver,
        )
        dpm = EngineeringContextAuthority(
            registry_path=configuration.repository_checkout / "docs" / "DEFECT_REGISTRY.json",
            knowledge_overlay=knowledge_overlay or (),
        )
        return cls(
            configuration=configuration,
            repository=EvidenceIntelligenceRepository(configuration.evidence_database),
            source_handling_resolver=resolver,
            ledger=IssueAgentExecutionLedger(configuration.evidence_database),
            fallback=_workspace_runtime(configuration, source),
            verifier=PromptAutomationVerifier.from_environment(environ=source),
            issuer_verifier=IssueAgentAuthorizationVerifier.from_environment(environ=source),
            clock=clock,
            engineering_context_authority=dpm,
            expected_lineage=expected_lineage,
        )

    def execute(self, document: str | bytes) -> IssueAgentExecutionReceipt:
        """Run one signed authorization through the existing governed runtime.

        The only accepted input is a ``hunter-issue-agent-signed-authorization-v2``
        envelope. A bare canonical v1 payload is refused on the outer schema, so
        an unsigned document has no execution path here at all.
        """
        signed = SignedIssueAgentAuthorization.from_json(document)
        # Trusted origin first: nothing durable or external happens until the issuer signature verifies.
        authorization = verify_signed_authorization(
            signed,
            issuer_verifier=self._issuer_verifier,
            repository=self._configuration.repository,
            owner_login=self._configuration.owner_login,
        )

        # Deterministic mapping is pure and reaches nothing durable or external,
        # so it is done before ownership is taken. A document that could never
        # execute does not burn its own authorization identity, and the claim
        # still precedes every step that can actually run something.
        target = derive_execution_target(signed)
        reference = issue_agent_intake_reference(authorization)
        document_id = evidence_document_id(reference)
        resolved_contract = resolve_issue_execution_contract(authorization.issue_body)
        if resolved_contract is not None and (
            "editable_paths" in resolved_contract or any(row["paths"] for row in resolved_contract["sections"])
        ):
            raise IssueAgentExecutionError("owner scoped delivery requires the native adaptive role")
        request = issue_agent_task_request(authorization)
        if request.document_id != document_id:
            raise IssueAgentExecutionError("Issue task request does not bind the ingested document identity")

        # Source Handling preflight: validate authority before claiming ownership.
        # This is side-effect free -- no ledger row, no persisted artifacts, no
        # dispatch. A failed preflight allows retry once authority is corrected.
        self._boundary.preflight(
            reference,
            processing_run_id=authorization.authorization_id,
            processed_at=_aware_utc("Issue execution preflight time", self._clock.now()),
        )

        self._ledger.claim(authorization, claimed_at=self._clock.now())

        self._boundary.ingest(
            reference,
            processing_run_id=authorization.authorization_id,
            processed_at=_aware_utc("Issue execution intake time", self._clock.now()),
        )

        compiled = self._ingress.compile(request, implementation_scope=signed.implementation_scope)
        envelope = compiled.envelope
        artifact = compiled.compilation.orchestration.build_result.prompt_artifact
        if artifact is None:
            raise IssueAgentExecutionError("no concrete prompt artifact was compiled for execution")
        prompt_sha256 = hashlib.sha256(artifact.content.encode("utf-8")).hexdigest()
        dpm_context_sha256 = hashlib.sha256(
            self._dpm.canonical_json(ISSUE_AGENT_TASK_KEY, scope=signed.implementation_scope).encode("utf-8")
        ).hexdigest()
        if self._expected_lineage is not None:
            bound_prompt = str(self._expected_lineage["prompt_sha256"])
            bound_dpm = str(self._expected_lineage["dpm_context_sha256"])
            if not hmac.compare_digest(bound_prompt, prompt_sha256):
                raise IssueAgentExecutionError("execution prompt digest differs from signed authorization lineage")
            if not hmac.compare_digest(bound_dpm, dpm_context_sha256):
                raise IssueAgentExecutionError("execution DPM context digest differs from signed authorization lineage")
        envelope.verify_issuer_signature(self._verifier)
        if envelope.build_record_id != compiled.compilation.manifest.build_record_id:
            raise IssueAgentExecutionError("signed envelope and persisted build refer to different lineage")

        handoff_document = serialize_prompt_automation_handoff(envelope)
        self._ledger.record_dispatch(
            authorization,
            document_id=document_id,
            build_record_id=envelope.build_record_id,
            envelope_id=envelope.envelope_id,
            handoff_document=handoff_document,
            target=target,
            dispatched_at=self._clock.now(),
        )

        receipt = self._fallback.dispatch(handoff_document, target)
        if not isinstance(receipt, AgentFallbackRuntimeReceipt):
            raise IssueAgentRuntimeReceiptError("fallback runtime did not return a canonical execution receipt")
        self._ledger.complete(
            authorization,
            completed_at=self._clock.now(),
            provider=receipt.provider,
            head_after=receipt.head_after,
        )
        return IssueAgentExecutionReceipt(
            authorization_id=authorization.authorization_id,
            document_id=document_id,
            build_record_id=envelope.build_record_id,
            envelope_id=envelope.envelope_id,
            handoff_document=handoff_document,
            fallback=receipt,
        )


__all__ = [
    "GovernedCompilation",
    "compose_governed_compilation",
    "verify_signed_authorization",
    "EVIDENCE_DATABASE_ENV",
    "EXECUTION_BRANCH_ENV",
    "GovernedIssueAgentExecutionService",
    "ISSUE_AGENT_BASE_REF",
    "ISSUE_AGENT_BRANCH_DIGEST_LENGTH",
    "ISSUE_AGENT_FAILURE_CODES",
    "IssueAgentExecutionTarget",
    "IssueAgentRuntimeReceiptError",
    "IssueAgentWorkspaceError",
    "derive_execution_target",
    "issue_agent_execution_branch",
    "issue_agent_failure_attempts",
    "issue_agent_failure_code",
    "ISSUE_AGENT_AUTHORIZATION_LABEL",
    "ISSUE_AGENT_AUTHORIZATION_SCHEMA_VERSION",
    "ISSUE_AGENT_EXECUTION_RECEIPT_SCHEMA_VERSION",
    "ISSUE_AGENT_LEDGER_LEASE_SECONDS",
    "ISSUE_AGENT_PROFILE_REGISTRY",
    "ISSUE_AGENT_ROUTE_REGISTRY",
    "ISSUE_AGENT_SIGNED_AUTHORIZATION_SCHEMA_VERSION",
    "ISSUE_AGENT_TASK_KEY",
    "ISSUE_AGENT_VERIFYING_KEY_ENV",
    "IssueAgentAuthorization",
    "IssueAgentAuthorizationError",
    "IssueAgentAuthorizationVerifier",
    "IssueAgentIssuerError",
    "IssueAgentConfigurationError",
    "IssueAgentExecutionConfiguration",
    "IssueAgentExecutionError",
    "IssueAgentExecutionLedger",
    "IssueAgentExecutionReceipt",
    "IssueAgentFallbackRuntime",
    "IssueAgentLedgerEntry",
    "IssueAgentReplayError",
    "OWNER_LOGIN_ENV",
    "PROMOTION_PATHS",
    "REPOSITORY_CHECKOUT_ENV",
    "REPOSITORY_ENV",
    "SOURCE_HANDLING_GENESIS_RULE_SHA256_ENV",
    "SOURCE_HANDLING_VERIFICATION_KEY_ENV",
    "SOURCE_HANDLING_VERIFICATION_KEY_SHA256_ENV",
    "SignedIssueAgentAuthorization",
    "SourceHandlingBlockedError",
    "build_production_source_handling_resolver",
    "issue_agent_document_id",
    "issue_agent_intake_reference",
    "issue_agent_task_request",
    "issue_agent_task_text",
]
