"""Signed, anchored durable ledger for the GitHub-native Issue Agent lifecycle (ADR 0037 D2/D2a/D5).

The ledger is the relocated execution ledger: one forward-only branch per Issue,
``refs/heads/hunter-state/v1/issue-<n>``, under a no-bypass ``deletion`` + ``non_fast_forward`` ruleset.
Every state change is one commit whose tree holds the transition record (``record.json``) and the derived
Issue index (``index.json``).

A record is authority only when the whole chain verifies (ADR 0037 D2 checks 1-7):

1. its Ed25519 signature by a pinned K_STATE key;
2. the hash chain and contiguous sequence;
3. a legal transition carrying its required, cross-bound evidence;
4. immutable bindings;
5. trusted workflow provenance;
6. compare-and-swap lineage;
7. anchor integrity.

Nothing in process memory, the runner filesystem, the Actions cache or an artifact is authority.
Unknown fields and free text are refused by a closed schema, so the public ledger can hold only non-secret
identities, digests, enums and timestamps.

``advance`` is the single pure decision function (state machine spec section 6). It never treats an
indefinite observation as a negative fact, and it never re-dispatches the model.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import tempfile
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from hunter.automation.issue_agent_fallback_policy import FallbackEvidence, permit_codex_fallback

RECORD_SCHEMA_VERSION: Final = "hunter-issue-agent-execution-record-v1"
INDEX_SCHEMA_VERSION: Final = "hunter-issue-agent-index-v1"
STATE_SIGNATURE_DOMAIN: Final = "hunter-issue-agent-state-v1"
LEDGER_REF_PREFIX: Final = "refs/heads/hunter-state/v1/"
MAX_RECORD_BYTES: Final = 64 * 1024
_MAX_DEPTH: Final = 6

AUTHORIZED: Final = "AUTHORIZED"
RESULT_BOUND: Final = "RESULT_BOUND"
VALIDATED: Final = "VALIDATED"
PUBLISHED: Final = "PUBLISHED"
COMPLETED: Final = "COMPLETED"
FAILED: Final = "FAILED"
#: ADR 0041 F4: the single governed Codex fallback admitted after a probe-verified recoverable Kilo failure.
FALLBACK_AUTHORIZED: Final = "FALLBACK_AUTHORIZED"
STATES: Final = (AUTHORIZED, FALLBACK_AUTHORIZED, RESULT_BOUND, VALIDATED, PUBLISHED, COMPLETED, FAILED)
TERMINAL_STATES: Final = frozenset({COMPLETED, FAILED})
LEGAL_TRANSITIONS: Final[Mapping[str | None, frozenset[str]]] = {
    None: frozenset({AUTHORIZED}),
    AUTHORIZED: frozenset({RESULT_BOUND, FALLBACK_AUTHORIZED, FAILED}),
    FALLBACK_AUTHORIZED: frozenset({RESULT_BOUND, FAILED}),
    RESULT_BOUND: frozenset({VALIDATED, FAILED}),
    VALIDATED: frozenset({PUBLISHED, FAILED}),
    PUBLISHED: frozenset({COMPLETED, FAILED}),
}
#: Which control role may write which target state (state machine spec section 3).
WRITER_ROLES: Final[Mapping[str, frozenset[str]]] = {
    AUTHORIZED: frozenset({"authorize"}),
    FALLBACK_AUTHORIZED: frozenset({"bind"}),
    RESULT_BOUND: frozenset({"bind", "reconcile"}),
    VALIDATED: frozenset({"record-validation", "reconcile"}),
    PUBLISHED: frozenset({"finalize", "reconcile"}),
    COMPLETED: frozenset({"candidate-pr-record", "reconcile"}),
    FAILED: frozenset(
        {"authorize", "bind", "record-validation", "finalize", "reconcile", "candidate-pr-record", "owner-decision"}
    ),
}
#: ``owner-decision`` (ADR 0041 F1): only the owner's explicit approval requests a fallback run, and only the owner's
#: explicit rejection withdraws a pending fallback.
RESUME_ROLES: Final = frozenset({"bind", "record-validation", "finalize", "reconcile", "owner-decision"})
#: Model-free stages that may resume, with their attempt caps. The model never resumes.
RESUME_STAGES: Final[Mapping[str, tuple[str, int | None]]] = {
    "validation": (RESULT_BOUND, 2),
    "publication": (VALIDATED, 3),
    # ADR 0041 F1: the admitted fallback starts only in an owner-approved resume run. It has no cap and no deadline:
    # every attempt is the owner's explicit approval, and an attempt whose sign-in never completed ran no model.
    "fallback": (FALLBACK_AUTHORIZED, None),
}
#: An unbound resume whose dispatch produced no run within this grace is re-dispatched with the same nonce.
RESUME_DISPATCH_GRACE_SECONDS: Final = 600

FAILURE_CODES: Final = frozenset(
    {
        "BASE_NOT_ON_MAIN",
        "REMOTE_BRANCH_CONFLICT",
        "EXECUTOR_RESULT_TIMEOUT",
        "EXECUTOR_RESULT_REJECTED",
        "EXECUTION_NOT_STARTED",
        "EXECUTION_NOT_COMPLETED",
        "SECRET_IN_RESULT",
        "TRANSPORT_INTEGRITY_FAILED",
        "PRE_PUSH_SAFETY_FAILED",
        # ADR 0039 L10: the one narrow validator refusal an automated repair may start from. Never inferred from the
        # generic PRE_PUSH_SAFETY_FAILED, which stays terminal.
        "PRE_PUSH_RUFF_FAILED",
        "VALIDATION_UNAVAILABLE",
        "RESULT_TRANSPORT_EXPIRED",
        "PUBLICATION_UNAVAILABLE",
        "PUBLICATION_CONTRACT_REFUSED",
        "WORKSPACE_AUTHORITY_MISMATCH",
        "PUBLICATION_REJECTED_BY_PLATFORM",
        "OWNER_WITHDREW",
        "ISSUE_CLOSED",
        "ISSUE_CHANGED_AFTER_AUTHORIZATION",
        "LIFECYCLE_DEADLINE_EXCEEDED",
        "CANDIDATE_PREFLIGHT_FAILED",
        "CANDIDATE_PREFLIGHT_TIMEOUT",
        "CONTROL_SHA_NOT_ON_MAIN",
    }
)
FREEZE_CODES: Final = frozenset({"STATE_CORRUPT", "STATE_ROLLBACK_SUSPECTED", "ANCHOR_INTEGRITY_FAILED"})
ADVISORY_CODES: Final = frozenset(
    {
        "PROVIDER_UNAVAILABLE",
        "PROVIDER_QUOTA",
        "MODEL_TIMEOUT",
        "NO_CHANGES",
        "MISSING_CONFIGURATION",
        "SECRET_IN_RESULT",
        "EXECUTOR_RESULT_REJECTED",
        # ADR 0041 F1/F6: the fallback run ended before Codex was launched (no owner sign-in, or no attestation).
        "FALLBACK_SESSION_NOT_STARTED",
    }
)
EXECUTOR_CONCLUSIONS: Final = frozenset({"success", "failure", "cancelled", "timed_out", "skipped"})
#: Closed vocabularies the primary executor job reports for a fallback decision (ADR 0041 F2). Untrusted job outputs:
#: they can only *withhold* a fallback, because admission also requires the policy's agreement and every ledger fact.
FALLBACK_CAUSES: Final = frozenset({"RATE_LIMIT", "QUOTA_EXCEEDED", "NETWORK"})
#: ADR 0041 F8: the owner-armed canary's own cause. Never a real provider failure, never admitted without the signed
#: ``AUTHORIZED.fallback_canary`` flag, and the only cause a canary authorization can admit.
CANARY_FALLBACK_CAUSE: Final = "CANARY_NETWORK"
FALLBACK_PRIMARY_CAUSES: Final = frozenset(FALLBACK_CAUSES | {CANARY_FALLBACK_CAUSE})
#: The pinned provider host the canary gateway profile removes (``issue_agent_provider_probe.KILO_PROVIDER_HOST``).
CANARY_PROVIDER_HOST: Final = "ai-gateway.kilo.ai"
FALLBACK_SIGNAL_CATEGORIES: Final = frozenset(
    FALLBACK_CAUSES
    | {
        "MODEL_NOT_FOUND",
        "AUTHENTICATION",
        "PERMISSION",
        "PROVIDER_UNAVAILABLE",
        "PROVIDER_OVERLOADED",
        "PROVIDER_CALL_FAILED",
        "PROVIDER_ERROR",
        "NOT_FOUND",
        "UNCLASSIFIED",
    }
)
FALLBACK_EXECUTORS: Final = frozenset({"codex"})
#: Terminal refusals the trusted validator step may report (SM T3 outcomes).
VALIDATION_REFUSAL_CODES: Final = frozenset(
    {
        "TRANSPORT_INTEGRITY_FAILED",
        "EXECUTOR_RESULT_REJECTED",
        "SECRET_IN_RESULT",
        "PRE_PUSH_SAFETY_FAILED",
        "PRE_PUSH_RUFF_FAILED",
    }
)
#: Terminal refusals the trusted publisher step may report (SM T4: live Issue gate, platform refusal, transport).
PUBLICATION_REFUSAL_CODES: Final = frozenset(
    {
        "ISSUE_CLOSED",
        "OWNER_WITHDREW",
        "ISSUE_CHANGED_AFTER_AUTHORIZATION",
        "PUBLICATION_REJECTED_BY_PLATFORM",
        "PUBLICATION_CONTRACT_REFUSED",
        "WORKSPACE_AUTHORITY_MISMATCH",
        "TRANSPORT_INTEGRITY_FAILED",
    }
)


class LedgerError(RuntimeError):
    """Base class. Every subclass is a fail-closed refusal, never a permissive default."""


class LedgerSchemaError(LedgerError):
    """A record or index is outside the closed schema."""


class LedgerCorruptError(LedgerError):
    """The chain does not verify; the Issue freezes as ``STATE_CORRUPT``."""

    freeze_code = "STATE_CORRUPT"


class AnchorIntegrityError(LedgerError):
    """The anti-rollback anchor ruleset is not provably intact; every ledger freezes."""

    freeze_code = "ANCHOR_INTEGRITY_FAILED"


class LedgerConflictError(LedgerError):
    """The compare-and-swap lost: another writer advanced the ledger first. Re-read and re-decide."""


# --- canonical encoding and identities ---------------------------------------------------------------


def canonical_json(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8")


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def record_digest(record: Mapping[str, Any]) -> str:
    """The digest the next record's ``prev_record_sha256`` must carry (signature included)."""

    return sha256_hex(canonical_json(record))


def public_key_id(public_key: Ed25519PublicKey) -> str:
    return sha256_hex(public_key.public_bytes(Encoding.Raw, PublicFormat.Raw))


def execution_identity(
    *,
    authorization_id: str,
    authorize_run_id: int,
    control_sha: str,
    handoff_sha256: str,
    execution_attempt: int = 1,
) -> str:
    """``execution_id`` (state machine spec section 2): run attempt is always 1 for a fresh lifecycle.

    ``execution_attempt`` is the ledger's model-execution attempt (ADR 0041 F4), not GitHub's ``run_attempt``. The
    attempt-1 derivation is byte-identical to the original one, so every existing ``execution_id`` stays valid.
    """

    if execution_attempt not in (1, 2):
        raise LedgerSchemaError("an authorization has at most one primary and one fallback execution")
    material: dict[str, object] = {
        "authorization_id": authorization_id,
        "authorize_run_id": authorize_run_id,
        "run_attempt": 1,
        "control_sha": control_sha,
        "handoff_sha256": handoff_sha256,
    }
    if execution_attempt == 2:
        material["execution_attempt"] = 2
    return sha256_hex(canonical_json(material))


def publication_identity(
    *,
    repository_id: int,
    issue_number: int,
    authorization_id: str,
    base_sha: str,
    task_scope_sha256: str,
    execution_id: str,
    result_sha256: str,
    tree_sha: str,
    unsigned_commit_sha: str,
    control_sha: str,
    writer_login: str,
) -> str:
    """Deterministic idempotency identity of one publication (ADR 0037 D6)."""

    return sha256_hex(
        canonical_json(
            {
                "repository_id": repository_id,
                "issue_number": issue_number,
                "authorization_id": authorization_id,
                "base_sha": base_sha,
                "task_scope_sha256": task_scope_sha256,
                "execution_id": execution_id,
                "result_sha256": result_sha256,
                "tree_sha": tree_sha,
                "unsigned_commit_sha": unsigned_commit_sha,
                "control_sha": control_sha,
                "writer_login": writer_login,
            }
        )
    )


# --- closed schema -------------------------------------------------------------------------------------

Validator = Callable[[object, str], None]

_SHA40 = re.compile(r"[0-9a-f]{40}")
#: The canonical Issue authorization identity (``issue_agent_execution.ISSUE_AGENT_AUTHORIZATION_IDENTITY_PREFIX``).
AUTHORIZATION_ID_PATTERN: Final = re.compile(r"hunter-issue-agent-authorization:([0-9a-f]{64})")
_SHA64 = re.compile(r"[0-9a-f]{64}")
_SIG = re.compile(r"[0-9a-f]{128}")
_TIMESTAMP = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?Z")
_LOGIN = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})(?:\[bot\])?")
_IDENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/#+@=-]{0,199}")
_NODE_ID = re.compile(r"[A-Za-z0-9_=-]{1,128}")
_WORKFLOW = re.compile(r"\.github/workflows/[A-Za-z0-9._-]{1,100}\.ya?ml")
_JOB = re.compile(r"[a-z][a-z0-9-]{0,63}")
_BRANCH = re.compile(r"issue-[1-9][0-9]{0,9}-[0-9a-f]{16}")
_ARTIFACT_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
_SCOPE_PATH = re.compile(r"[A-Za-z0-9._@+*/-]{1,512}")
_BRANCH_GLOB = re.compile(r"[A-Za-z0-9._/*-]{1,200}")
_LABEL = re.compile(r"[a-z0-9][a-z0-9-]{0,49}")


def _fail(where: str, why: str) -> LedgerSchemaError:
    return LedgerSchemaError(f"{where}: {why}")


def _pattern(regex: re.Pattern[str]) -> Validator:
    def check(value: object, where: str) -> None:
        if not isinstance(value, str) or regex.fullmatch(value) is None:
            raise _fail(where, "malformed value")

    return check


def _int(minimum: int) -> Validator:
    def check(value: object, where: str) -> None:
        if type(value) is not int or value < minimum:
            raise _fail(where, f"must be an integer >= {minimum}")

    return check


def _exact(expected: object) -> Validator:
    def check(value: object, where: str) -> None:
        if type(value) is not type(expected) or value != expected:
            raise _fail(where, f"must be exactly {expected!r}")

    return check


def _enum(values: Iterable[str]) -> Validator:
    allowed = frozenset(values)

    def check(value: object, where: str) -> None:
        if not isinstance(value, str) or value not in allowed:
            raise _fail(where, "value outside the closed vocabulary")

    return check


def _bool(value: object, where: str) -> None:
    if type(value) is not bool:
        raise _fail(where, "must be a boolean")


FALLBACK_MODEL_PROVENANCE: Final = frozenset(
    {"REPORTED", "REROUTED", "REROUTED_UNIDENTIFIED", "NOT_OBSERVED", "STREAM_INVALID"}
)
_FALLBACK_OBSERVING: Final = frozenset({"REPORTED", "REROUTED"})
_MODEL_SLUG: Final = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")


def _fallback_model(value: object, where: str) -> None:
    """ADR 0041 F5a: a closed model record that can name an observed model only when the CLI reported one."""

    if not isinstance(value, dict) or set(value) != {"requested", "requested_listed", "observed", "provenance"}:
        raise _fail(where, "fields differ from the closed schema")
    observed, provenance = value["observed"], value["provenance"]
    if not isinstance(value["requested"], str) or _MODEL_SLUG.fullmatch(value["requested"]) is None:
        raise _fail(where, "malformed requested model")
    if type(value["requested_listed"]) is not bool:
        raise _fail(where, "requested_listed must be a boolean")
    if not isinstance(provenance, str) or provenance not in FALLBACK_MODEL_PROVENANCE:
        raise _fail(where, "provenance outside the closed vocabulary")
    names = isinstance(observed, str) and _MODEL_SLUG.fullmatch(observed) is not None
    if (provenance in _FALLBACK_OBSERVING) != names or (not names and observed is not None):
        raise _fail(where, "an observed model is recorded only when the CLI reported one")
    if provenance == "REPORTED" and observed != value["requested"]:
        raise _fail(where, "a reported model that differs from the request is a reroute")


def fallback_model_conforms(value: object) -> bool:
    try:
        _fallback_model(value, "fallback.model")
    except LedgerSchemaError:
        return False
    return True


def _optional(inner: Validator) -> Validator:
    def check(value: object, where: str) -> None:
        if value is not None:
            inner(value, where)

    return check


def _scope_path(value: object, where: str) -> None:
    if not isinstance(value, str) or _SCOPE_PATH.fullmatch(value) is None or value.startswith("/"):
        raise _fail(where, "not a canonical repository path")
    if any(part in {"", ".", ".."} for part in value.rstrip("/").split("/")):
        raise _fail(where, "not a canonical repository path")


def _list(inner: Validator, *, maximum: int, unique: bool = True) -> Validator:
    def check(value: object, where: str) -> None:
        if not isinstance(value, list) or len(value) > maximum:
            raise _fail(where, f"must be a list of at most {maximum}")
        for index, item in enumerate(value):
            inner(item, f"{where}[{index}]")
        if unique and len({canonical_json(item) for item in value}) != len(value):
            raise _fail(where, "duplicate entries")

    return check


def _object(spec: Mapping[str, Validator], *, optional: Mapping[str, Validator] | None = None) -> Validator:
    """A closed object. ``optional`` keys may be absent; when present they are validated like the rest."""

    extra = dict(optional or {})

    def check(value: object, where: str) -> None:
        if not isinstance(value, dict):
            raise _fail(where, "must be an object")
        if not set(spec) <= set(value) <= set(spec) | set(extra):
            raise _fail(where, "fields differ from the closed schema")
        for key, validator in {**spec, **extra}.items():
            if key in value:
                validator(value[key], f"{where}.{key}")

    return check


SHA40, SHA64 = _pattern(_SHA40), _pattern(_SHA64)
AUTHORIZATION_ID = _pattern(AUTHORIZATION_ID_PATTERN)


def authorization_digest(authorization_id: str) -> str:
    """The 64-hex digest of a canonical authorization identity (artifact names cannot contain ``:``)."""

    match = AUTHORIZATION_ID_PATTERN.fullmatch(authorization_id)
    if match is None:
        raise LedgerSchemaError("not a canonical authorization identity")
    return match.group(1)


def result_artifact_name(authorization_id: str) -> str:
    return f"hunter-ia-result-{authorization_digest(authorization_id)}"


def handoff_artifact_name(authorization_id: str) -> str:
    return f"hunter-ia-handoff-{authorization_digest(authorization_id)}"


def fallback_result_artifact_name(authorization_id: str) -> str:
    """ADR 0041 F4: attempt 2 has its own result name, so neither attempt's artifact can stand in for the other."""

    return f"hunter-ia-result-fb-{authorization_digest(authorization_id)}"


def stage_checkpoint_artifact_name(authorization_id: str, stage_index: int) -> str:
    if type(stage_index) is not int or stage_index < 1:
        raise LedgerSchemaError("invalid stage index")
    return f"hunter-ia-checkpoint-{authorization_digest(authorization_id)}-{stage_index}"


def fallback_handoff_artifact_name(authorization_id: str) -> str:
    return f"hunter-ia-handoff-fb-{authorization_digest(authorization_id)}"


TIMESTAMP = _pattern(_TIMESTAMP)
POSITIVE = _int(1)

#: ADR 0039: a proven classification names only repository test ids, canonical families and bounded, printable
#: ASCII model prose. Nothing confidential (prompt, source corpus, evidence database) can pass these shapes.
_TEST_ID = re.compile(r"tests/[A-Za-z0-9_./-]{1,200}\.py::[A-Za-z0-9_\[\]-]{1,200}")
_PATH = re.compile(r"[A-Za-z0-9._@+/-]{1,512}")
#: ADR 0039 L10: the closed facts of one trusted Ruff finding. Never a message: a message can quote source.
_RUFF_CODE = re.compile(r"[A-Z]{1,4}[0-9]{1,4}")
_RUFF_PATH = re.compile(r"[A-Za-z0-9_.@+-]{1,128}(?:/[A-Za-z0-9_.@+-]{1,128}){0,31}")
MAX_RUFF_DIAGNOSTICS: Final = 32
_RUFF_DIAGNOSTIC = _object(
    {"path": _pattern(_RUFF_PATH), "code": _pattern(_RUFF_CODE), "row": _int(1), "column": _int(1)}
)
_RUFF_FAILURE: Final[Mapping[str, Validator]] = {
    "result_sha256": SHA64,
    "validator_run_id": POSITIVE,
    "validator_run_attempt": POSITIVE,
    "validator_job_id": POSITIVE,
    "diagnostics_sha256": SHA64,
    "diagnostics": _list(_RUFF_DIAGNOSTIC, maximum=MAX_RUFF_DIAGNOSTICS),
}
_FAMILY_ID = re.compile(r"DFF-[0-9]{3}")
_FAMILY_TITLE = re.compile(r"[a-z0-9][a-z0-9-]{2,99}")
_FAMILY_TEXT = re.compile(r"[\x20-\x7e]{12,1000}")


def _disposition(value: object, where: str) -> None:
    """ADR 0039 L3.2: exactly one of ``family_id`` or ``new_family`` -- never both, never neither."""

    if not isinstance(value, dict) or set(value) not in ({"family_id"}, {"new_family"}):
        raise LedgerSchemaError(f"{where}: disposition must be exactly one family_id or new_family")
    if "family_id" in value:
        _pattern(_FAMILY_ID)(value["family_id"], f"{where}.family_id")
        return
    _object({"title": _pattern(_FAMILY_TITLE), "invariant": _pattern(_FAMILY_TEXT)})(
        value["new_family"], f"{where}.new_family"
    )


#: ADR 0041 F8: the canary's gateway refusal evidence: the primary was refused the pinned provider host at least once,
#: the trusted probe exactly once more through the same gateway instance, and no other host or request was denied.
_CANARY_REFUSAL = _object(
    {
        "provider_host": _exact(CANARY_PROVIDER_HOST),
        "primary_refusals": _int(1),
        "probe_refusals": _exact(1),
        "refusal_digest": SHA64,
    }
)
_ARTIFACT = _object(
    {
        "run_id": POSITIVE,
        "artifact_id": POSITIVE,
        "artifact_digest": _pattern(_ARTIFACT_DIGEST),
        "ciphertext_sha256": SHA64,
        "aad_sha256": SHA64,
        "recipient_key_id": SHA64,
    }
)
_RECORDED_BY = _object(
    {
        "workflow_path": _pattern(_WORKFLOW),
        "job": _pattern(_JOB),
        "role": _enum(
            {
                "authorize",
                "bind",
                "record-validation",
                "finalize",
                "reconcile",
                "candidate-pr-record",
                "source-handling-bootstrap",
                "knowledge-ingest",
                "owner-decision",  # ADR 0041 F1: the owner's explicit fallback approval or rejection
            }
        ),
        "run_id": POSITIVE,
        "run_attempt": POSITIVE,
        "head_sha": SHA40,
    }
)
#: Public alias: the closed ``recorded_by`` schema shared by every anchored ledger.
RECORDED_BY_VALIDATOR: Final = _RECORDED_BY
_SIGNATURE = _object(
    {
        "alg": _exact("ed25519"),
        "key_id": SHA64,
        "domain": _exact(STATE_SIGNATURE_DOMAIN),
        "value": _pattern(_SIG),
    }
)


EVIDENCE_SCHEMAS: Final[Mapping[str, Validator]] = {
    AUTHORIZED: _object(
        {
            "authorization_envelope_sha256": SHA64,
            "claims": _object(
                {
                    "owner_login": _pattern(_LOGIN),
                    "label": _pattern(_LABEL),
                    "issue_updated_at": TIMESTAMP,
                    "schema_version": _pattern(_IDENT),
                    "title_sha256": SHA64,
                    "body_sha256": SHA64,
                }
            ),
            "task_scope": _object(
                {
                    "task_id": _pattern(_IDENT),
                    "branch_pattern": _pattern(_BRANCH_GLOB),
                    "base_ref": _exact("main"),
                    "base_sha": SHA40,
                    "allowed_paths": _list(_scope_path, maximum=256),
                    "prohibited_paths": _list(_scope_path, maximum=256),
                }
            ),
            "task_scope_sha256": SHA64,
            "execution_branch": _pattern(_BRANCH),
            "base_sha": SHA40,
            "control_sha": SHA40,
            "authorize_run_id": POSITIVE,
            "execution_id": SHA64,
            "prompt_input_manifest_sha256": SHA64,
            "compiler_identity_sha256": SHA64,
            "deadline_published_at": TIMESTAMP,
            "lineage": _object(
                {
                    "document_id": _pattern(_IDENT),
                    "build_record_id": _pattern(_IDENT),
                    "envelope_id": _pattern(_IDENT),
                    "prompt_artifact_id": _pattern(_IDENT),
                    "prompt_sha256": SHA64,
                    "handoff_sha256": SHA64,
                    "dpm_context_sha256": SHA64,
                    "source_handling_record_ids": _list(_pattern(_IDENT), maximum=64),
                    "reconstruction": _exact("EXACT_RECONSTRUCTION_UNAVAILABLE"),
                    "reconstruction_reason": _exact("NO_CONFIDENTIAL_DURABLE_STORE"),
                },
                optional={
                    "adaptive_plan_sha256": SHA64,
                    "adaptive_unit_count": POSITIVE,
                    "adaptive_required_rule_count": POSITIVE,
                    "adaptive_execution": _exact("staged-v1"),
                },
            ),
            "handoff_artifact": _ARTIFACT,
        },
        optional={
            # ADR 0041 F3: present only when a fallback recipient is provisioned. The second seal of the identical
            # handoff plaintext, bound to the attempt-2 execution identity and the distinct fallback key.
            "fallback": _object({"execution_id": SHA64, "handoff_artifact": _ARTIFACT}),
            # ADR 0041 F8: whether the owner armed the single-use canary before the authorizing label event.
            "fallback_canary": _bool,
            # ADR 0039 L9: present only on a recovery from the parent's verified failed exact-head Pre-PR Preflight.
            "preflight_recovery": _object(
                {
                    "parent_authorization_id": AUTHORIZATION_ID,
                    "bound_head_sha": SHA40,
                    "attempt": _int(1),
                    "preflight_run_id": POSITIVE,
                    "preflight_run_attempt": POSITIVE,
                    "preflight_job_id": POSITIVE,
                    "failed_test_ids": _list(_pattern(_TEST_ID), maximum=16),
                }
            ),
            # ADR 0039 L10: present only on a repair of the parent's signed pre-publication Ruff failure.
            "validator_recovery": _object(
                {
                    "parent_authorization_id": AUTHORIZATION_ID,
                    "bound_base_sha": SHA40,
                    "attempt": _int(1),
                    **_RUFF_FAILURE,
                }
            ),
            # Issue #705: present only on a recovery of the parent's signed pre-publication executor timeout.
            "timeout_recovery": _object(
                {
                    "parent_authorization_id": AUTHORIZATION_ID,
                    "bound_base_sha": SHA40,
                    "attempt": _int(1),
                    "failed_run_id": POSITIVE,
                }
            ),
            # ADR 0039 L4: present only on a finding-driven remediation of the parent's open PR.
            "remediation": _object(
                {
                    "parent_authorization_id": AUTHORIZATION_ID,
                    "pull_request_number": POSITIVE,
                    "bound_head_sha": SHA40,
                    "finding_ids": _list(SHA64, maximum=16),
                    "attempt": POSITIVE,
                }
            ),
        },
    ),
    FALLBACK_AUTHORIZED: _object(
        {
            "primary_executor_job_id": POSITIVE,
            "primary_executor_conclusion": _enum(EXECUTOR_CONCLUSIONS),
            "primary_cause": _enum(FALLBACK_PRIMARY_CAUSES),
            "stderr_category": _enum(FALLBACK_CAUSES),
            "probe_category": _enum(FALLBACK_CAUSES),
            "primary_result_artifacts": _exact(0),
            "fallback_executor": _enum(FALLBACK_EXECUTORS),
            "fallback_execution_id": SHA64,
        },
        optional={
            # ADR 0041 F8: present exactly when ``primary_cause`` is ``CANARY_NETWORK``.
            "canary_refusal": _CANARY_REFUSAL
        },
    ),
    RESULT_BOUND: _object(
        {
            "result_artifact": _ARTIFACT,
            "result_plaintext_sha256": SHA64,
            "executor_job_id": POSITIVE,
            "executor_conclusion": _enum(EXECUTOR_CONCLUSIONS),
            "executor_advisory_code": _optional(_enum(ADVISORY_CODES)),
        },
        optional={
            # ADR 0041 F4: present exactly when the bound result came from the admitted fallback execution.
            "fallback": _object(
                {
                    "execution_attempt": _exact(2),
                    "executor": _enum(FALLBACK_EXECUTORS),
                    "attestation_sha256": SHA64,
                    # The publish deadline restarts at the fallback's bind: an owner may approve days later.
                    "deadline_published_at": TIMESTAMP,
                },
                optional={
                    # ADR 0041 F5a: requested and observed model, as the attested launcher reported them. A permitted
                    # provider reroute is recorded here, never hidden; ``observed`` is null unless the CLI named it.
                    "model": _fallback_model,
                },
            )
        },
    ),
    VALIDATED: _object(
        {
            "receipt_sha256": SHA64,
            "result_sha256": SHA64,
            "tree_sha": SHA40,
            "unsigned_commit_sha": SHA40,
            "validation_definition": SHA64,
            "toolchain_sha256": SHA64,
            "validator_run_id": POSITIVE,
            "validation_attempts": POSITIVE,
        },
        optional={
            # ADR 0039 L5/L6: the proven-mapping group of a finding-driven remediation. The ledger records the
            # proof facts and the delta's digest; the publisher re-derives the delta from the same trusted
            # inputs and must match that digest before it pushes anything.
            "remediation": _object(
                {
                    "bound_head_sha": SHA40,
                    "finding_ids": _list(SHA64, maximum=16),
                    "proven_finding_ids": _list(SHA64, maximum=16),
                    "regression_tests": _list(_pattern(_TEST_ID), maximum=32),
                    "disposition": _optional(_disposition),
                    "promotion_sha256": SHA64,
                }
            )
        },
    ),
    PUBLISHED: _object(
        {
            "writer_login": _pattern(_LOGIN),
            "publication_identity": SHA64,
            "head_sha": SHA40,
            "commit_verified": _exact(True),
            "publish_attempts": POSITIVE,
            "deadline_completed_at": TIMESTAMP,
        }
    ),
    COMPLETED: _object(
        {
            "pull_request_number": POSITIVE,
            "pull_request_node_id": _pattern(_NODE_ID),
            "pull_request_head_sha": SHA40,
            "draft": _exact(True),
            "preflight_run_id": POSITIVE,
            "preflight_conclusion": _exact("success"),
        }
    ),
    FAILED: _object(
        {
            "code": _enum(FAILURE_CODES),
            "failed_from_state": _enum({AUTHORIZED, FALLBACK_AUTHORIZED, RESULT_BOUND, VALIDATED, PUBLISHED}),
        },
        # ADR 0039 L10: present exactly on PRE_PUSH_RUFF_FAILED (cross-checked in the ledger fold).
        optional={"ruff_failure": _object(_RUFF_FAILURE)},
    ),
}
_RESUME_REQUESTED = _object(
    {"stage": _enum(RESUME_STAGES), "nonce": SHA64, "attempt": POSITIVE, "dispatched_at": TIMESTAMP}
)
_RESUME_BOUND = _object({"nonce": SHA64, "run_id": POSITIVE})
_STAGE_CHECKPOINT = _object(
    {
        "nonce": SHA64,
        "stage_index": POSITIVE,
        "plan_sha256": SHA64,
        "checkpoint_artifact": _ARTIFACT,
        "checkpoint_plaintext_sha256": SHA64,
        "executor_job_id": POSITIVE,
        "attestation_sha256": SHA64,
    }
)
_RESUME_ABANDONED = _object({"nonce": SHA64, "reason": _enum({"run_concluded_without_output"})})
_INDEX = _object(
    {
        "schema_version": _exact(INDEX_SCHEMA_VERSION),
        "repository_id": POSITIVE,
        "issue_number": POSITIVE,
        "claimed_authorization_ids": _list(AUTHORIZATION_ID, maximum=10_000),
        "active_authorization_id": _optional(AUTHORIZATION_ID),
        "pending_resume": _optional(
            _object(
                {
                    "authorization_id": AUTHORIZATION_ID,
                    "stage": _enum(RESUME_STAGES),
                    "nonce": SHA64,
                    "attempt": POSITIVE,
                    "dispatched_at": TIMESTAMP,
                    "bound_run_id": _optional(POSITIVE),
                }
            )
        ),
    }
)
_RECORD_BASE: Final[Mapping[str, Validator]] = {
    "schema_version": _exact(RECORD_SCHEMA_VERSION),
    "kind": _enum({"transition", "resume_requested", "resume_bound", "resume_abandoned", "stage_checkpoint"}),
    "record_seq": _int(0),
    "prev_record_sha256": _optional(SHA64),
    "recorded_at": TIMESTAMP,
    "recorded_by": _RECORDED_BY,
    "repository_id": POSITIVE,
    "issue_number": POSITIVE,
    "authorization_id": AUTHORIZATION_ID,
    "state": _enum(STATES),
    "evidence": lambda _value, _where: None,  # validated per kind/state in validate_record_schema
    "signature": _SIGNATURE,
}


def _depth(value: object, level: int = 0) -> int:
    if isinstance(value, dict):
        return max([level, *(_depth(item, level + 1) for item in value.values())])
    if isinstance(value, list):
        return max([level, *(_depth(item, level + 1) for item in value)])
    return level


def validate_record_schema(record: object) -> dict[str, Any]:
    """Refuse anything outside the closed record schema (types, vocabulary, size, depth)."""

    if not isinstance(record, dict):
        raise LedgerSchemaError("record must be an object")
    if len(canonical_json(record)) > MAX_RECORD_BYTES or _depth(record) > _MAX_DEPTH:
        raise LedgerSchemaError("record exceeds the size or depth bound")
    _object(_RECORD_BASE)(record, "record")
    kind, state, evidence = record["kind"], record["state"], record["evidence"]
    if kind == "transition":
        EVIDENCE_SCHEMAS[state](evidence, f"record.evidence[{state}]")
    elif kind == "resume_requested":
        _RESUME_REQUESTED(evidence, "record.evidence[resume_requested]")
    elif kind == "resume_bound":
        _RESUME_BOUND(evidence, "record.evidence[resume_bound]")
    elif kind == "stage_checkpoint":
        _STAGE_CHECKPOINT(evidence, "record.evidence[stage_checkpoint]")
    else:
        _RESUME_ABANDONED(evidence, "record.evidence[resume_abandoned]")
    return record


def validate_index_schema(index: object) -> dict[str, Any]:
    if not isinstance(index, dict):
        raise LedgerSchemaError("index must be an object")
    _INDEX(index, "index")
    return index


# --- signing -------------------------------------------------------------------------------------------


def _unsigned(record: Mapping[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in record.items() if key != "signature"}


def sign_record(
    unsigned: Mapping[str, Any], private_key: Ed25519PrivateKey, *, domain: str = STATE_SIGNATURE_DOMAIN
) -> dict[str, Any]:
    """Return the record with its K_STATE signature over the canonical unsigned bytes."""

    body = _unsigned(unsigned)
    value = private_key.sign(_signature_prefix(domain) + canonical_json(body)).hex()
    signature = {
        "alg": "ed25519",
        "key_id": public_key_id(private_key.public_key()),
        "domain": domain,
        "value": value,
    }
    return {**body, "signature": signature}


def _signature_prefix(domain: str) -> bytes:
    return (domain + "\x00").encode("utf-8")


def verify_record_signature(
    record: Mapping[str, Any],
    pinned_keys: Mapping[str, Ed25519PublicKey],
    *,
    domain: str = STATE_SIGNATURE_DOMAIN,
) -> None:
    signature = record.get("signature")
    if not isinstance(signature, dict):
        raise LedgerCorruptError("record is unsigned")
    if signature.get("domain") != domain:
        raise LedgerCorruptError("record is signed for another ledger domain")
    key = pinned_keys.get(str(signature.get("key_id")))
    if key is None:
        raise LedgerCorruptError("record signer key is not pinned")
    try:
        key.verify(
            bytes.fromhex(str(signature.get("value"))), _signature_prefix(domain) + canonical_json(_unsigned(record))
        )
    except (InvalidSignature, ValueError):
        raise LedgerCorruptError("record signature does not verify") from None


# --- trust roots, provenance, anchor -------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class AnchorPin:
    """The pinned anti-rollback ruleset (ADR 0037 D2a)."""

    ruleset_id: int
    updated_at: str
    required_rules: frozenset[str] = frozenset({"deletion", "non_fast_forward"})


def verify_anchor_ruleset(pin: AnchorPin, ruleset: Mapping[str, Any] | None) -> None:
    """Verify the pinned anchor itself without claiming that a not-yet-created branch is covered.

    This is only sufficient for the creation half of the S6 Source Handling bootstrap.  Every existing
    ledger branch, and the newly-created branch immediately after its first CAS write, must still pass
    :func:`verify_anchor_integrity`.
    """

    if ruleset is None or ruleset.get("id") != pin.ruleset_id:
        raise AnchorIntegrityError("anchor ruleset missing or replaced")
    if ruleset.get("enforcement") != "active":
        raise AnchorIntegrityError("anchor ruleset not active")

    def instant(value: object) -> datetime:
        if not isinstance(value, str):
            raise ValueError("timestamp is not a string")
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            raise ValueError("timestamp has no timezone")
        return parsed.astimezone(UTC)

    try:
        same_updated_at = instant(ruleset.get("updated_at")) == instant(pin.updated_at)
    except (TypeError, ValueError):
        same_updated_at = False
    if not same_updated_at:
        raise AnchorIntegrityError("anchor ruleset modified since it was pinned")
    declared = {str(rule.get("type")) for rule in ruleset.get("rules") or [] if isinstance(rule, dict)}
    if not pin.required_rules <= declared:
        raise AnchorIntegrityError("anchor ruleset rules weakened")


def verify_anchor_integrity(
    pin: AnchorPin, ruleset: Mapping[str, Any] | None, rules_for_branch: Sequence[Mapping[str, Any]]
) -> None:
    """Fail closed unless the anchor ruleset is provably intact for this branch.

    ``ruleset`` is an *authenticated* ``GET /repos/{r}/rulesets/{id}`` and ``rules_for_branch`` an
    authenticated ``GET /repos/{r}/rules/branches/{branch}``. Anonymous reads were proven CDN-stale in S0.
    """

    verify_anchor_ruleset(pin, ruleset)
    applied = {
        str(rule.get("type"))
        for rule in rules_for_branch
        if isinstance(rule, Mapping) and rule.get("ruleset_id") == pin.ruleset_id
    }
    if not pin.required_rules <= applied:
        raise AnchorIntegrityError("anchor ruleset does not cover this ledger branch")


@dataclass(frozen=True, slots=True)
class TrustRoots:
    """Repository-pinned public trust roots, read at ``control_sha`` (never from the environment)."""

    state_keys: Mapping[str, Ed25519PublicKey]
    repository_id: int


#: ``provenance(recorded_by, record) -> bool``: the writing run is a trusted lifecycle run (ADR 0037 D2 check 5).
ProvenanceCheck = Callable[[Mapping[str, Any], Mapping[str, Any]], bool]


# --- chain verification and fold ------------------------------------------------------------------------


@dataclass(slots=True)
class AuthorizationView:
    authorization_id: str
    state: str
    records: list[dict[str, Any]]
    evidence: dict[str, dict[str, Any]]
    pending_resume: dict[str, Any] | None = None
    resume_attempts: dict[str, int] | None = None

    @property
    def staged_execution(self) -> bool:
        return self.evidence.get(AUTHORIZED, {}).get("lineage", {}).get("adaptive_execution") == "staged-v1"

    @property
    def stage_checkpoints(self) -> tuple[dict[str, Any], ...]:
        return tuple(record["evidence"] for record in self.records if record["kind"] == "stage_checkpoint")

    @property
    def latest_stage_checkpoint(self) -> dict[str, Any] | None:
        checkpoints = self.stage_checkpoints
        return checkpoints[-1] if checkpoints else None

    @property
    def terminal(self) -> bool:
        return self.state in TERMINAL_STATES

    def binding(self, field: str) -> Any:
        return self.evidence[AUTHORIZED][field]

    @property
    def execution_id(self) -> str:
        """The identity of the execution whose result this authorization carries (ADR 0041 F4).

        Once ``FALLBACK_AUTHORIZED`` is on the ledger the primary attempt can never be bound again, so every later
        reader (bind, validator, publisher, publication identity) binds the attempt-2 identity instead.
        """

        admitted = self.evidence.get(FALLBACK_AUTHORIZED)
        if admitted is not None:
            return str(admitted["fallback_execution_id"])
        return str(self.evidence[AUTHORIZED]["execution_id"])

    @property
    def publish_deadline(self) -> str:
        """The bound result's publish deadline: the fallback's own when the result came from the fallback."""

        fallback = self.evidence.get(RESULT_BOUND, {}).get("fallback")
        return str(fallback["deadline_published_at"] if fallback else self.binding("deadline_published_at"))


@dataclass(slots=True)
class LedgerView:
    repository_id: int
    issue_number: int
    authorizations: dict[str, AuthorizationView]
    claimed: list[str]
    active: str | None
    head_record_digest: str | None
    next_seq: int

    def index(self) -> dict[str, Any]:
        pending = None
        if self.active is not None:
            view = self.authorizations[self.active]
            if view.pending_resume is not None:
                pending = {"authorization_id": self.active, **view.pending_resume}
        return {
            "schema_version": INDEX_SCHEMA_VERSION,
            "repository_id": self.repository_id,
            "issue_number": self.issue_number,
            "claimed_authorization_ids": list(self.claimed),
            "active_authorization_id": self.active,
            "pending_resume": pending,
        }


def empty_view(repository_id: int, issue_number: int) -> LedgerView:
    return LedgerView(repository_id, issue_number, {}, [], None, None, 0)


#: ADR 0039 L9 (owner decision D1, 2026-11-09): automated recovery attempts per failed candidate lineage.
MAX_PREFLIGHT_RECOVERY_ATTEMPTS: Final = 2
#: Owner D1 accounting (Issue #716): a recovery proven never to have reached execution does not consume the execution
#: budget above, but such recoveries have their own finite budget, so a recurring dispatch failure cannot loop.
MAX_UNSTARTED_PREFLIGHT_RECOVERIES: Final = 3
#: The hard bound on recovery authorizations of one lineage, whatever their outcome.
MAX_PREFLIGHT_RECOVERY_AUTHORIZATIONS: Final = MAX_PREFLIGHT_RECOVERY_ATTEMPTS + MAX_UNSTARTED_PREFLIGHT_RECOVERIES
#: The one terminal failure an automated recovery may start from: a deterministic exact-head Pre-PR failure.
PREFLIGHT_RECOVERY_TRIGGER: Final = "CANDIDATE_PREFLIGHT_FAILED"
#: ADR 0039 L10: the one validator refusal a repair may start from, before anything was published.
VALIDATOR_RECOVERY_TRIGGER: Final = "PRE_PUSH_RUFF_FAILED"
#: Issue #705: the one signed executor failure a timeout recovery may start from. It fails from AUTHORIZED,
#: so nothing was ever published: it is never an L9 preflight recovery, which starts from PUBLISHED.
TIMEOUT_RECOVERY_TRIGGER: Final = "EXECUTOR_RESULT_TIMEOUT"
_RUFF_FAILURE_FIELDS: Final = tuple(_RUFF_FAILURE)


def ruff_diagnostics_digest(diagnostics: Sequence[Mapping[str, Any]]) -> str:
    """The digest that binds one exact, ordered list of trusted Ruff findings."""

    return sha256_hex(canonical_json(list(diagnostics)))


def ruff_diagnostics_conform(diagnostics: object) -> bool:
    """One to ``MAX_RUFF_DIAGNOSTICS`` closed findings on repository-relative paths, canonically sorted."""

    if not isinstance(diagnostics, list) or not 1 <= len(diagnostics) <= MAX_RUFF_DIAGNOSTICS:
        return False
    try:
        for index, item in enumerate(diagnostics):
            _RUFF_DIAGNOSTIC(item, f"diagnostics[{index}]")
    except LedgerSchemaError:
        return False
    if any({".", ".."} & set(item["path"].split("/")) for item in diagnostics):
        return False
    keys = [(item["path"], item["row"], item["column"], item["code"]) for item in diagnostics]
    return keys == sorted(set(keys))


def _ruff_failure_conforms(group: Mapping[str, Any]) -> bool:
    return ruff_diagnostics_conform(group["diagnostics"]) and group["diagnostics_sha256"] == ruff_diagnostics_digest(
        group["diagnostics"]
    )


def recovery_group(item: AuthorizationView) -> Mapping[str, Any] | None:
    """This authorization's automated-repair group (ADR 0039 L9 or L10, or Issue #705), or ``None``."""

    bound = item.evidence[AUTHORIZED]
    for name in ("preflight_recovery", "validator_recovery", "timeout_recovery"):
        group = bound.get(name)
        if group is not None:
            return group
    return None


def preflight_recoveries(view: LedgerView, branch: str) -> list[AuthorizationView]:
    """Every preflight recovery already claimed on one lineage branch, in claim order."""

    return [
        view.authorizations[identity]
        for identity in view.claimed
        if recovery_group(view.authorizations[identity]) is not None
        and view.authorizations[identity].binding("execution_branch") == branch
    ]


def recovery_unstarted_on_ledger(item: AuthorizationView) -> bool:
    """The signed-ledger half of the proof that a recovery never reached execution (Issue #716).

    Necessary, never sufficient: ``EXECUTION_NOT_STARTED`` is also raised inside a started executor, so the
    controller additionally requires every ``execute`` job of the authorizing run to have been skipped. Any other
    lifecycle evidence (a fallback admission, a bound result, a validation, a publication) means it was not.
    """

    failure = item.evidence.get(FAILED)
    return (
        item.state == FAILED
        and failure is not None
        and failure.get("code") == "EXECUTION_NOT_STARTED"
        and failure.get("failed_from_state") == AUTHORIZED
        and recovery_group(item) is not None
        and set(item.evidence) == {AUTHORIZED, FAILED}
    )


def preflight_recovery_budget_refusal(
    done: list[AuthorizationView], *, unstarted: Callable[[AuthorizationView], bool] = recovery_unstarted_on_ledger
) -> str | None:
    """Why one more recovery of a lineage is over budget, or ``None`` (owner D1, Issue #716).

    A recovery counts against the execution budget unless ``unstarted`` proves it never reached execution; such
    recoveries count against their own finite budget instead, so the total stays bounded.
    """

    started = sum(1 for item in done if not unstarted(item))
    if started >= MAX_PREFLIGHT_RECOVERY_ATTEMPTS:
        return "the recovery execution budget of this lineage is exhausted"
    if len(done) - started >= MAX_UNSTARTED_PREFLIGHT_RECOVERIES:
        return "the unstarted-recovery budget of this lineage is exhausted"
    return None


def _recovers(item: AuthorizationView, parent_authorization_id: str) -> bool:
    group = recovery_group(item)
    return group is not None and group["parent_authorization_id"] == parent_authorization_id


def validator_failure_source(parent: AuthorizationView) -> Mapping[str, Any] | None:
    """ADR 0039 L10: the signed Ruff failure this parent carries, or ``None`` when it is not recoverable.

    Either the parent itself failed ``PRE_PUSH_RUFF_FAILED`` from ``RESULT_BOUND``, or it is a repair the ledger
    shows never reached execution, in which case the signed failure it was authorized for still stands.
    """

    failure = parent.evidence.get(FAILED)
    if (
        parent.state == FAILED
        and failure is not None
        and failure.get("code") == VALIDATOR_RECOVERY_TRIGGER
        and failure.get("failed_from_state") == RESULT_BOUND
    ):
        return failure.get("ruff_failure")
    if recovery_unstarted_on_ledger(parent):
        return parent.evidence[AUTHORIZED].get("validator_recovery")
    return None


def validator_recovery_refusal(view: LedgerView, group: Mapping[str, Any], *, branch: str) -> str | None:
    """ADR 0039 L10: why this repair of a signed pre-publication Ruff failure may not be claimed, or ``None``.

    The one rule both ``authorize`` and the ledger fold apply. The repair binds the parent's exact signed failure
    (result digest, validator run, attempt and job, diagnostic digest), the same base and the same branch, and
    shares the lineage's one repair budget with L9.
    """

    parent_id = group["parent_authorization_id"]
    parent = view.authorizations.get(parent_id)
    if parent is None:
        return "the recovery parent is not an authorization of this Issue"
    if parent.binding("execution_branch") != branch:
        return "a recovery runs only on its parent authorization's branch"
    source = validator_failure_source(parent)
    if source is None:
        return "the recovery parent carries no signed pre-publication Ruff failure"
    if parent.evidence[AUTHORIZED].get("remediation") is not None or (
        parent.evidence[AUTHORIZED].get("preflight_recovery") is not None
    ):
        return "only a candidate that was never published is repaired before publication"
    if parent.binding("base_sha") != group["bound_base_sha"]:
        return "the bound base is not the parent's exact base"
    if any(group[field] != source[field] for field in _RUFF_FAILURE_FIELDS):
        return "the recovery does not bind the parent's exact signed failure"
    if not _ruff_failure_conforms(group):
        return "the recovery diagnostics do not conform to their digest"
    lineage = [
        identity for identity in view.claimed if view.authorizations[identity].binding("execution_branch") == branch
    ]
    if not lineage or lineage[-1] != parent_id:
        return "the recovery parent is not the newest authorization on its branch"
    done = preflight_recoveries(view, branch)
    if any(_recovers(item, parent_id) for item in done):
        return "this failed validation was already recovered"
    if group["attempt"] != len(done) + 1:
        return "the recovery attempt is not the next attempt of this lineage"
    return preflight_recovery_budget_refusal(done)


def timeout_failure_source(parent: AuthorizationView) -> Mapping[str, Any] | None:
    """Issue #705: the signed executor timeout this parent carries, or ``None`` when it is not recoverable.

    Either the parent itself failed ``EXECUTOR_RESULT_TIMEOUT`` from ``AUTHORIZED`` (so nothing was published and
    no branch exists), or it is a recovery the ledger shows never reached execution, in which case the signed
    failure it was authorized for still stands. The source names the signed run that recorded the exact failure.
    """

    failure = parent.evidence.get(FAILED)
    if (
        parent.state == FAILED
        and failure is not None
        and failure.get("code") == TIMEOUT_RECOVERY_TRIGGER
        and failure.get("failed_from_state") == AUTHORIZED
    ):
        failed = [record for record in parent.records if record.get("state") == FAILED]
        if len(failed) != 1:
            return None
        return {"failed_run_id": failed[0]["recorded_by"]["run_id"]}
    if recovery_unstarted_on_ledger(parent):
        group = parent.evidence[AUTHORIZED].get("timeout_recovery")
        return None if group is None else {"failed_run_id": group["failed_run_id"]}
    return None


def timeout_recovery_refusal(view: LedgerView, group: Mapping[str, Any], *, branch: str) -> str | None:
    """Issue #705: why this recovery of a signed executor timeout may not be claimed, or ``None``.

    The one rule both ``authorize`` and the ledger fold apply. The recovery binds the parent's exact signed
    failed run, the same base and the same branch, and shares the lineage's one repair budget (owner D1) with
    L9 and L10. A published lineage (a remediation or an L9 recovery) is never repaired here.
    """

    parent_id = group["parent_authorization_id"]
    parent = view.authorizations.get(parent_id)
    if parent is None:
        return "the recovery parent is not an authorization of this Issue"
    if parent.binding("execution_branch") != branch:
        return "a recovery runs only on its parent authorization's branch"
    source = timeout_failure_source(parent)
    if source is None:
        return "the recovery parent carries no signed pre-publication executor timeout"
    if parent.evidence[AUTHORIZED].get("remediation") is not None or (
        parent.evidence[AUTHORIZED].get("preflight_recovery") is not None
    ):
        return "only a candidate that was never published is repaired before publication"
    if parent.binding("base_sha") != group["bound_base_sha"]:
        return "the bound base is not the parent's exact base"
    if group["failed_run_id"] != source["failed_run_id"]:
        return "the recovery does not bind the parent's exact signed failed run"
    lineage = [
        identity for identity in view.claimed if view.authorizations[identity].binding("execution_branch") == branch
    ]
    if not lineage or lineage[-1] != parent_id:
        return "the recovery parent is not the newest authorization on its branch"
    done = preflight_recoveries(view, branch)
    if any(_recovers(item, parent_id) for item in done):
        return "this failed execution was already recovered"
    if group["attempt"] != len(done) + 1:
        return "the recovery attempt is not the next attempt of this lineage"
    return preflight_recovery_budget_refusal(done)


def preflight_recovery_refusal(
    view: LedgerView, *, parent_authorization_id: str, branch: str, bound_head_sha: str, attempt: int
) -> str | None:
    """ADR 0039 L9: why a preflight recovery may not be claimed now, or ``None`` when it may.

    The single rule both ``authorize`` (before the claim) and the ledger fold (on every read) apply, so a recovery
    the controller could mint but the ledger would reject cannot exist. The parent must be the newest
    authorization on its lineage branch; it must have failed exactly ``CANDIDATE_PREFLIGHT_FAILED`` from
    ``PUBLISHED``; the bound head must be the head it published; it must not be a finding remediation; it must not
    already have a recovery; and the attempt must be the next one inside the approved budget. A recovery that the
    ledger shows never reached execution may itself be recovered, and spends the unstarted budget, not the
    execution budget (Issue #716).
    """

    parent = view.authorizations.get(parent_authorization_id)
    if parent is None:
        return "the recovery parent is not an authorization of this Issue"
    if parent.binding("execution_branch") != branch:
        return "a recovery runs only on its parent authorization's branch"
    failure = parent.evidence.get(FAILED)
    original_preflight_failure = (
        failure is not None
        and failure.get("code") == PREFLIGHT_RECOVERY_TRIGGER
        and failure.get("failed_from_state") == PUBLISHED
    )
    interrupted_recovery = (
        recovery_unstarted_on_ledger(parent) and parent.evidence[AUTHORIZED].get("preflight_recovery") is not None
    )
    if parent.state != FAILED or not (original_preflight_failure or interrupted_recovery):
        return "the recovery parent did not fail its exact-head Pre-PR Preflight from PUBLISHED or an authorized recovery before execution"
    if parent.evidence[AUTHORIZED].get("remediation") is not None:
        return "a finding remediation is not recovered by a preflight recovery"
    previous_head = (
        parent.evidence[AUTHORIZED]["preflight_recovery"]["bound_head_sha"]
        if interrupted_recovery
        else (parent.evidence.get(PUBLISHED) or {}).get("head_sha")
    )
    if previous_head != bound_head_sha or (interrupted_recovery and parent.binding("base_sha") != bound_head_sha):
        return (
            "the bound head is not the parent's exact authorized lineage head"
            if interrupted_recovery
            else "the bound head is not the head the parent published"
        )
    lineage = [
        identity for identity in view.claimed if view.authorizations[identity].binding("execution_branch") == branch
    ]
    if not lineage or lineage[-1] != parent_authorization_id:
        return "the recovery parent is not the newest authorization on its branch"
    done = preflight_recoveries(view, branch)
    if any(_recovers(item, parent_authorization_id) for item in done):
        return "this failed preflight was already recovered"
    if attempt != len(done) + 1:
        return "the recovery attempt is not the next attempt of this lineage"
    return preflight_recovery_budget_refusal(done)


def _check_authorized_bindings(record: Mapping[str, Any], view: LedgerView | None = None) -> None:
    evidence = record["evidence"]
    authorization_id = record["authorization_id"]
    remediation = evidence.get("remediation")
    recovery = evidence.get("preflight_recovery")
    validator = evidence.get("validator_recovery")
    timeout = evidence.get("timeout_recovery")
    if timeout is not None:
        if remediation is not None or recovery is not None or validator is not None:
            raise LedgerCorruptError("an authorization carries exactly one recovery or remediation group")
        if view is None:
            raise LedgerCorruptError("a timeout recovery needs the Issue ledger it recovers")
        refusal = timeout_recovery_refusal(view, timeout, branch=evidence["execution_branch"])
        if refusal is not None:
            raise LedgerCorruptError(refusal)
        if evidence["base_sha"] != timeout["bound_base_sha"]:
            raise LedgerCorruptError("a timeout recovery's base is not its parent's exact base")
    elif validator is not None:
        if remediation is not None or recovery is not None:
            raise LedgerCorruptError("an authorization carries exactly one recovery or remediation group")
        if view is None:
            raise LedgerCorruptError("a validator recovery needs the Issue ledger it recovers")
        refusal = validator_recovery_refusal(view, validator, branch=evidence["execution_branch"])
        if refusal is not None:
            raise LedgerCorruptError(refusal)
        if evidence["base_sha"] != validator["bound_base_sha"]:
            raise LedgerCorruptError("a validator recovery's base is not its parent's exact base")
    elif recovery is not None:
        if remediation is not None:
            raise LedgerCorruptError("an authorization is either a finding remediation or a preflight recovery")
        if view is None:
            raise LedgerCorruptError("a preflight recovery needs the Issue ledger it recovers")
        refusal = preflight_recovery_refusal(
            view,
            parent_authorization_id=recovery["parent_authorization_id"],
            branch=evidence["execution_branch"],
            bound_head_sha=recovery["bound_head_sha"],
            attempt=recovery["attempt"],
        )
        if refusal is not None:
            raise LedgerCorruptError(refusal)
        if evidence["base_sha"] != recovery["bound_head_sha"]:
            raise LedgerCorruptError("a preflight recovery's base is not the exact failed head")
        if not recovery["failed_test_ids"] or recovery["failed_test_ids"] != sorted(recovery["failed_test_ids"]):
            raise LedgerCorruptError("a preflight recovery names its failed tests, sorted")
    elif remediation is not None:
        parent = None if view is None else view.authorizations.get(remediation["parent_authorization_id"])
        if parent is None or parent.state != COMPLETED:
            raise LedgerCorruptError("a remediation's parent is not a completed authorization of this Issue")
        if evidence["execution_branch"] != parent.binding("execution_branch"):
            raise LedgerCorruptError("a remediation runs only on its parent authorization's branch")
        if evidence["base_sha"] != remediation["bound_head_sha"]:
            raise LedgerCorruptError("a remediation's base is not the exact PR head it remediates")
        if not remediation["finding_ids"] or remediation["finding_ids"] != sorted(remediation["finding_ids"]):
            raise LedgerCorruptError("a remediation names its findings, sorted")
    elif (
        evidence["execution_branch"] != f"issue-{record['issue_number']}-{authorization_digest(authorization_id)[:16]}"
    ):
        raise LedgerCorruptError("execution branch is not derived from the Issue and authorization identity")
    if evidence["base_sha"] != evidence["task_scope"]["base_sha"]:
        raise LedgerCorruptError("bound base differs from the signed TaskScope base")
    lineage = evidence["lineage"]
    adaptive_keys = {"adaptive_plan_sha256", "adaptive_unit_count", "adaptive_required_rule_count"}
    actual_adaptive = adaptive_keys.intersection(lineage)
    if "adaptive_execution" in lineage and actual_adaptive != adaptive_keys:
        raise LedgerCorruptError("staged execution requires the exact adaptive authorization lineage")
    if actual_adaptive and (
        actual_adaptive != adaptive_keys
        or lineage["adaptive_plan_sha256"] != lineage["prompt_sha256"]
        or not 1
        <= lineage["adaptive_unit_count"]
        <= len(evidence["task_scope"]["allowed_paths"]) * max(1, lineage["adaptive_required_rule_count"])
    ):
        raise LedgerCorruptError("incomplete or inconsistent adaptive authorization lineage")
    # Full manifest is sealed with its prompts, not copied into the public
    # ledger or allowed to exceed the existing record depth/size bounds. The
    # executor and validator each verify it against this signed digest.
    if record["recorded_by"]["run_id"] != evidence["authorize_run_id"] or record["recorded_by"]["run_attempt"] != 1:
        raise LedgerCorruptError("AUTHORIZED is not bound to attempt 1 of its own authorize run")
    if record["recorded_by"]["head_sha"] != evidence["control_sha"]:
        raise LedgerCorruptError("AUTHORIZED was not written by the bound control commit")
    expected = execution_identity(
        authorization_id=authorization_id,
        authorize_run_id=evidence["authorize_run_id"],
        control_sha=evidence["control_sha"],
        handoff_sha256=evidence["lineage"]["handoff_sha256"],
    )
    if evidence["execution_id"] != expected:
        raise LedgerCorruptError("execution identity does not derive from the bound run and handoff")
    fallback = evidence.get("fallback")
    if "fallback_canary" in evidence and fallback is None:
        raise LedgerCorruptError("a fallback canary was armed for an authorization that bound no fallback")
    if fallback is not None:
        if fallback["execution_id"] != execution_identity(
            authorization_id=authorization_id,
            authorize_run_id=evidence["authorize_run_id"],
            control_sha=evidence["control_sha"],
            handoff_sha256=evidence["lineage"]["handoff_sha256"],
            execution_attempt=2,
        ):
            raise LedgerCorruptError("fallback execution identity does not derive from the bound run and handoff")
        primary, second = evidence["handoff_artifact"], fallback["handoff_artifact"]
        if second["recipient_key_id"] == primary["recipient_key_id"]:
            raise LedgerCorruptError("the fallback handoff is not sealed to a distinct recipient")
        if second["run_id"] != primary["run_id"] or second["artifact_id"] == primary["artifact_id"]:
            raise LedgerCorruptError("the fallback handoff is not a distinct artifact of the authorize run")


def _check_failed_bindings(view: AuthorizationView, evidence: Mapping[str, Any]) -> None:
    """ADR 0039 L10: only ``PRE_PUSH_RUFF_FAILED`` carries findings, and they bind the result it refused."""

    ruff = evidence.get("ruff_failure")
    if (evidence["code"] == VALIDATOR_RECOVERY_TRIGGER) != (ruff is not None):
        raise LedgerCorruptError("a Ruff failure and its signed diagnostics come together or not at all")
    if ruff is not None and (
        evidence["failed_from_state"] != RESULT_BOUND
        or ruff["result_sha256"] != view.evidence[RESULT_BOUND]["result_plaintext_sha256"]
        or not _ruff_failure_conforms(ruff)
    ):
        raise LedgerCorruptError("the signed Ruff failure does not bind the validated result and its digest")


def _check_cross_bindings(view: AuthorizationView, record: Mapping[str, Any]) -> None:
    state, evidence = record["state"], record["evidence"]
    if state == FALLBACK_AUTHORIZED:
        offered = view.evidence[AUTHORIZED].get("fallback")
        if offered is None:
            raise LedgerCorruptError("a fallback was admitted for an authorization that bound none")
        if evidence["fallback_execution_id"] != offered["execution_id"]:
            raise LedgerCorruptError("admitted fallback identity is not the bound fallback identity")
        if view.evidence[AUTHORIZED].get("fallback_canary") is True:
            # ADR 0041 F8: a canary admits only its own cause, from two NETWORK observations and the refusal evidence.
            if (
                evidence["primary_cause"] != CANARY_FALLBACK_CAUSE
                or not evidence["stderr_category"] == evidence["probe_category"] == "NETWORK"
                or "canary_refusal" not in evidence
            ):
                raise LedgerCorruptError("a canary authorization admitted something other than its armed canary")
        elif evidence["primary_cause"] == CANARY_FALLBACK_CAUSE or "canary_refusal" in evidence:
            raise LedgerCorruptError("a canary cause was admitted without the signed canary flag")
        elif not evidence["primary_cause"] == evidence["stderr_category"] == evidence["probe_category"]:
            raise LedgerCorruptError("a fallback cause is not agreed by the untrusted hint and the trusted probe")
    if state == RESULT_BOUND and (view.state == FALLBACK_AUTHORIZED) != ("fallback" in evidence):
        raise LedgerCorruptError("a bound result does not match the execution attempt it left")
    if state == RESULT_BOUND and view.staged_execution:
        total = view.binding("lineage")["adaptive_unit_count"]
        if len(view.stage_checkpoints) != total - 1:
            raise LedgerCorruptError("final result before all predecessor stages were checkpointed")
        if view.state == FALLBACK_AUTHORIZED:
            pending = view.pending_resume
            if pending is None or evidence["result_artifact"]["run_id"] != pending["bound_run_id"]:
                raise LedgerCorruptError("final result does not belong to the current stage nonce")
    if state == PUBLISHED:
        bound, validated = view.evidence[AUTHORIZED], view.evidence[VALIDATED]
        expected = publication_identity(
            repository_id=record["repository_id"],
            issue_number=record["issue_number"],
            authorization_id=view.authorization_id,
            base_sha=bound["base_sha"],
            task_scope_sha256=bound["task_scope_sha256"],
            execution_id=view.execution_id,
            result_sha256=validated["result_sha256"],
            tree_sha=validated["tree_sha"],
            unsigned_commit_sha=validated["unsigned_commit_sha"],
            control_sha=bound["control_sha"],
            writer_login=evidence["writer_login"],
        )
        if evidence["publication_identity"] != expected:
            raise LedgerCorruptError("publication identity does not derive from the bound evidence")
    if state == VALIDATED and evidence["result_sha256"] != view.evidence[RESULT_BOUND]["result_plaintext_sha256"]:
        raise LedgerCorruptError("validated result digest is not the bound result")
    if state == COMPLETED and evidence["pull_request_head_sha"] != view.evidence[PUBLISHED]["head_sha"]:
        raise LedgerCorruptError("completed pull request is not at the published head")


def apply_record(
    view: LedgerView,
    record: Mapping[str, Any],
    *,
    trust: TrustRoots,
    provenance: ProvenanceCheck,
    index: Mapping[str, Any] | None = None,
) -> LedgerView:
    """Verify one record against the verified prefix and fold it in. Any failure is ``STATE_CORRUPT``."""

    try:
        record = validate_record_schema(json.loads(canonical_json(record)))
    except LedgerSchemaError as error:
        raise LedgerCorruptError(f"schema: {error}") from None
    verify_record_signature(record, trust.state_keys)
    if record["record_seq"] != view.next_seq:
        raise LedgerCorruptError("record sequence is not contiguous")
    if record["prev_record_sha256"] != view.head_record_digest:
        raise LedgerCorruptError("record does not chain to the previous record")
    if record["repository_id"] != view.repository_id or record["issue_number"] != view.issue_number:
        raise LedgerCorruptError("record binds a different repository or Issue")
    if record["repository_id"] != trust.repository_id:
        raise LedgerCorruptError("record binds a foreign repository")
    if not provenance(record["recorded_by"], record):
        raise LedgerCorruptError("record was not written by a trusted lifecycle run")

    authorization_id, state, kind = record["authorization_id"], record["state"], record["kind"]
    role = record["recorded_by"]["role"]
    current = view.authorizations.get(authorization_id)
    if kind == "transition":
        previous_state = None if current is None else current.state
        if state not in LEGAL_TRANSITIONS.get(previous_state, frozenset()):
            raise LedgerCorruptError(f"illegal transition {previous_state} -> {state}")
        if role not in WRITER_ROLES[state]:
            raise LedgerCorruptError(f"role {role} may not write {state}")
        if state == AUTHORIZED:
            if authorization_id in view.claimed:
                raise LedgerCorruptError("authorization replayed")
            if view.active is not None:
                raise LedgerCorruptError("a second authorization became active for one Issue")
            _check_authorized_bindings(record, view)
            current = AuthorizationView(authorization_id, state, [], {}, None, {})
            view.authorizations[authorization_id] = current
            view.claimed.append(authorization_id)
            view.active = authorization_id
        else:
            assert current is not None
            if state == FAILED and record["evidence"]["failed_from_state"] != current.state:
                raise LedgerCorruptError("failure does not name the state it left")
            if state == FAILED:
                _check_failed_bindings(current, record["evidence"])
            else:
                _check_cross_bindings(current, record)
            current.state = state
            current.pending_resume = None
            if state in TERMINAL_STATES:
                view.active = None
        current.evidence[state] = dict(record["evidence"])
    else:
        if current is None or current.terminal or view.active != authorization_id:
            raise LedgerCorruptError("resume record for an inactive authorization")
        if role not in RESUME_ROLES or state != current.state:
            raise LedgerCorruptError("resume record does not match the current state or role")
        evidence = record["evidence"]
        if kind == "stage_checkpoint":
            pending = current.pending_resume
            if (
                not current.staged_execution
                or current.state != FALLBACK_AUTHORIZED
                or role not in {"bind", "reconcile"}
                or pending is None
                or pending["stage"] != "fallback"
                or pending["bound_run_id"] is None
                or pending["nonce"] != evidence["nonce"]
                or pending["bound_run_id"] != evidence["checkpoint_artifact"]["run_id"]
            ):
                raise LedgerCorruptError("stage checkpoint does not match the active stage nonce and ownership")
            prior = current.stage_checkpoints
            lineage = current.binding("lineage")
            if (
                evidence["stage_index"] != len(prior) + 1
                or evidence["stage_index"] >= lineage["adaptive_unit_count"]
                or evidence["plan_sha256"] != lineage["adaptive_plan_sha256"]
                or evidence["checkpoint_artifact"]["recipient_key_id"]
                != current.binding("fallback")["handoff_artifact"]["recipient_key_id"]
                or any(
                    item["checkpoint_artifact"]["artifact_id"] == evidence["checkpoint_artifact"]["artifact_id"]
                    for item in prior
                )
            ):
                raise LedgerCorruptError("stage checkpoint inventory, recipient or sequence differs")
            current.pending_resume = None
        elif kind == "resume_requested":
            stage = evidence["stage"]
            if (
                current.staged_execution
                and stage == "fallback"
                and role != "owner-decision"
                and (
                    role not in {"bind", "reconcile"}
                    or not current.records
                    or current.records[-1]["kind"] != "stage_checkpoint"
                )
            ):
                raise LedgerCorruptError(
                    "staged resume needs initial owner decision or the immediately preceding checkpoint"
                )
            stage_state, cap = RESUME_STAGES[stage]
            attempts = (current.resume_attempts or {}).get(stage, 0) + 1
            if current.state != stage_state or current.pending_resume is not None:
                raise LedgerCorruptError("resume requested outside its stage or while one is pending")
            if evidence["attempt"] != attempts or (cap is not None and attempts > cap - 1):
                raise LedgerCorruptError("resume attempt is not the next attempt within the cap")
            current.resume_attempts = {**(current.resume_attempts or {}), stage: attempts}
            current.pending_resume = {
                "stage": stage,
                "nonce": evidence["nonce"],
                "attempt": evidence["attempt"],
                "dispatched_at": evidence["dispatched_at"],
                "bound_run_id": None,
            }
        elif kind == "resume_abandoned":
            pending = current.pending_resume
            if pending is None or pending["nonce"] != evidence["nonce"]:
                raise LedgerCorruptError("resume abandonment does not name the pending nonce")
            current.pending_resume = None  # the attempt stays consumed; the next attempt needs a new nonce
        else:
            pending = current.pending_resume
            if pending is None or pending["nonce"] != evidence["nonce"] or pending["bound_run_id"] is not None:
                raise LedgerCorruptError("resume bind does not match one unbound pending nonce")
            if evidence["run_id"] != record["recorded_by"]["run_id"]:
                raise LedgerCorruptError("resume bound by a different run")
            pending["bound_run_id"] = evidence["run_id"]
    current.records.append(dict(record))
    view.head_record_digest = record_digest(record)
    view.next_seq += 1
    if index is not None and canonical_json(validate_index_schema(dict(index))) != canonical_json(view.index()):
        raise LedgerCorruptError("stored index differs from the verified chain")
    return view


def verify_chain(
    records: Sequence[Mapping[str, Any]],
    *,
    repository_id: int,
    issue_number: int,
    trust: TrustRoots,
    provenance: ProvenanceCheck,
    indexes: Sequence[Mapping[str, Any] | None] | None = None,
) -> LedgerView:
    view = empty_view(repository_id, issue_number)
    for position, record in enumerate(records):
        index = None if indexes is None else indexes[position]
        apply_record(view, record, trust=trust, provenance=provenance, index=index)
    return view


# --- git-backed compare-and-swap store ------------------------------------------------------------------

_LEDGER_IDENTITY = {
    "GIT_AUTHOR_NAME": "Hunter State Ledger",
    "GIT_AUTHOR_EMAIL": "state-ledger@hunter.invalid",
    "GIT_COMMITTER_NAME": "Hunter State Ledger",
    "GIT_COMMITTER_EMAIL": "state-ledger@hunter.invalid",
}
_HARDENED_CONFIG = ("-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false", "-c", "protocol.file.allow=always")


def ledger_ref(issue_number: int) -> str:
    if type(issue_number) is not int or issue_number < 1:
        raise LedgerError("Issue number must be a positive integer")
    return f"{LEDGER_REF_PREFIX}issue-{issue_number}"


@dataclass(frozen=True, slots=True)
class LedgerEntry:
    commit: str
    record: dict[str, Any]
    index: dict[str, Any]


class GitLedgerStore:
    """Lease-CAS ledger over a private, hook-free git directory (never a candidate worktree).

    ``auth_header`` (for example a GitHub token as an ``AUTHORIZATION: basic ...`` header) is passed per
    command with ``-c http.extraheader`` and is never placed in the environment, argv logs or a URL.
    """

    def __init__(self, remote: str, *, auth_header: str | None = None, workdir: Path | None = None) -> None:
        self._remote = remote
        self._auth = auth_header
        self._dir = Path(workdir or tempfile.mkdtemp(prefix="hunter-ledger-"))
        self._git("init", "--quiet", "--bare", str(self._dir), cwd=None)

    def _git(
        self, *args: str, cwd: Path | None | str = "", stdin: bytes | None = None, env: Mapping[str, str] | None = None
    ) -> bytes:
        command = ["git", *_HARDENED_CONFIG]
        if self._auth is not None:
            command += ["-c", f"http.extraheader={self._auth}"]
        command += list(args)
        environment = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_TERMINAL_PROMPT": "0",
            "HOME": str(self._dir),
            **(env or {}),
        }
        directory = None if cwd is None else (self._dir if cwd == "" else Path(cwd))
        try:
            completed = subprocess.run(
                command, cwd=directory, input=stdin, env=environment, capture_output=True, check=False, timeout=120
            )
        except subprocess.TimeoutExpired:
            # A stalled git must be the same ledger failure as a non-zero exit: only a non-zero status was
            # wrapped before, so a hang or a missing git binary still escaped as an unhandled exception. The
            # OS error text is deliberately not carried -- an execution error carries argv, and argv holds
            # the authentication header.
            raise LedgerError(f"git {args[0]} exceeded the execution timeout") from None
        except OSError as error:
            raise LedgerError(f"git {args[0]} could not be executed ({type(error).__name__})") from None
        if completed.returncode != 0:
            raise LedgerError(f"git {args[0]} failed with exit status {completed.returncode}")
        return completed.stdout

    def ref_head(self, ref: str) -> str | None:
        output = self._git("ls-remote", self._remote, ref).decode().split()
        if not output:
            return None
        if _SHA40.fullmatch(output[0]) is None:
            raise LedgerError("remote returned a malformed head")
        return output[0]

    def remote_head(self, issue_number: int) -> str | None:
        return self.ref_head(ledger_ref(issue_number))

    def _read_chain(self, ref: str) -> tuple[str | None, list[str]]:
        head = self.ref_head(ref)
        if head is None:
            return None, []
        self._git("fetch", "--quiet", "--no-tags", self._remote, f"+{ref}:refs/ledger/read")
        if self._git("rev-parse", "refs/ledger/read").decode().strip() != head:
            raise LedgerError("ledger head moved during read; retry")
        commits = self._git("rev-list", "--reverse", "--first-parent", head).decode().split()
        for position, commit in enumerate(commits):
            parents = self._git("rev-list", "--parents", "-n", "1", commit).decode().split()[1:]
            if len(parents) != (0 if position == 0 else 1) or (position and parents[0] != commits[position - 1]):
                raise LedgerCorruptError("ledger commit lineage is not a single first-parent chain")
        return head, commits

    def read_files(self, ref: str, names: frozenset[str]) -> tuple[str | None, list[tuple[str, dict[str, bytes]]]]:
        """Read a single first-parent ledger chain whose every commit tree is exactly ``names``."""
        head, commits = self._read_chain(ref)
        entries: list[tuple[str, dict[str, bytes]]] = []
        for commit in commits:
            if set(self._git("ls-tree", "--name-only", commit).decode().split()) != set(names):
                raise LedgerCorruptError("ledger commit tree differs from the closed layout")
            entries.append((commit, {name: self._git("cat-file", "blob", f"{commit}:{name}") for name in names}))
        return head, entries

    def read_knowledge_files(
        self, consume: Callable[[bytes, Callable[[Mapping[str, int]], dict[str, bytes]]], None]
    ) -> str | None:
        """Replay the existing knowledge chain; load attachments only after its Reader verifies the manifest.

        The trusted Reader determines exact names and byte lengths from the authenticated record. No
        attachment paths are taken directly from an unverified tree; ordinary Issue/source ledgers
        retain their fixed layout. Every blob and manifest belongs to the same immutable commit.
        """
        head, commits = self._read_chain(f"{LEDGER_REF_PREFIX}knowledge")
        for commit in commits:
            self._consume_knowledge_commit(commit, consume)
        return head

    def _consume_knowledge_commit(
        self, commit: str, consume: Callable[[bytes, Callable[[Mapping[str, int]], dict[str, bytes]]], None]
    ) -> None:
        tree: dict[str, tuple[str, int]] = {}
        for entry in self._git("ls-tree", "-l", "-z", commit).split(b"\x00"):
            if not entry:
                continue
            try:
                metadata, name_bytes = entry.split(b"\t", 1)
                mode, kind, oid, size = metadata.split()
                name = name_bytes.decode("ascii")
                if mode != b"100644" or kind != b"blob" or name in tree:
                    raise ValueError("nonregular or duplicate member")
                tree[name] = (oid.decode("ascii"), int(size))
            except (ValueError, UnicodeError):
                raise LedgerCorruptError("knowledge commit has an invalid blob layout") from None
        record_entry = tree.get("record.json")
        if record_entry is None or not 0 < record_entry[1] <= MAX_RECORD_BYTES:
            raise LedgerCorruptError("knowledge record missing or exceeds its size bound")

        def load_attachments(expected: Mapping[str, int]) -> dict[str, bytes]:
            if set(tree) != {"record.json", *expected} or "record.json" in expected:
                raise LedgerCorruptError("knowledge commit tree differs from the closed layout")
            if any(tree[name][1] != length for name, length in expected.items()):
                raise LedgerCorruptError("knowledge attachment size mismatch")
            return {name: self._git("cat-file", "blob", tree[name][0]) for name in expected}

        consume(self._git("cat-file", "blob", record_entry[0]), load_attachments)

    def read(self, issue_number: int) -> tuple[str | None, list[LedgerEntry]]:
        head, raw = self.read_files(ledger_ref(issue_number), frozenset({"record.json", "index.json"}))
        entries: list[LedgerEntry] = []
        for commit, files in raw:
            try:
                entries.append(LedgerEntry(commit, json.loads(files["record.json"]), json.loads(files["index.json"])))
            except (json.JSONDecodeError, UnicodeDecodeError):
                raise LedgerCorruptError("ledger blob is not canonical JSON") from None
        return head, entries

    def append_files(
        self, ref: str, expected_head: str | None, files: Mapping[str, bytes], *, message: str, timestamp: str
    ) -> str:
        """Compare-and-swap one commit holding exactly ``files``.

        Returns the new head, or raises ``LedgerConflictError`` if another writer won. A push whose
        acknowledgement is lost is resolved by reading the ledger back. If the head is exactly our commit
        (or a byte-identical write already landed), the write succeeded; otherwise the CAS was lost and is
        never retried blindly.
        """

        entries = []
        for name in sorted(files):
            if "/" in name or "\t" in name or "\n" in name or not name:
                raise LedgerError("ledger file names must be flat")
            blob = self._git("hash-object", "-w", "--stdin", stdin=files[name]).decode().strip()
            entries.append(f"100644 blob {blob}\t{name}\n")
        tree = self._git("mktree", stdin="".join(entries).encode()).decode().strip()
        parents = [] if expected_head is None else ["-p", expected_head]
        observed_head = self.ref_head(ref)
        if observed_head is not None:
            self._git("fetch", "--quiet", "--no-tags", self._remote, f"+{ref}:refs/ledger/base")
        try:
            commit = (
                self._git(
                    "commit-tree",
                    tree,
                    *parents,
                    "-m",
                    message,
                    env={**_LEDGER_IDENTITY, "GIT_AUTHOR_DATE": timestamp, "GIT_COMMITTER_DATE": timestamp},
                )
                .decode()
                .strip()
            )
        except LedgerError:
            raise LedgerConflictError("expected head is not part of the ledger; re-read and re-decide") from None
        if observed_head == commit:
            return commit  # byte-identical write already applied (idempotent)
        # A moved head is refused by the server-side lease below (S0 A-1); no client-side pre-check is relied on.
        try:
            self._git(
                "push", "--quiet", f"--force-with-lease={ref}:{expected_head or ''}", self._remote, f"{commit}:{ref}"
            )
        except LedgerError:
            pass  # resolved by the read-back below
        if self.ref_head(ref) == commit:
            return commit
        raise LedgerConflictError("another writer advanced the ledger; re-read and re-decide")

    def append(
        self, issue_number: int, expected_head: str | None, record: Mapping[str, Any], index: Mapping[str, Any]
    ) -> str:
        """Compare-and-swap one Issue ledger record (see ``append_files``)."""

        return self.append_files(
            ledger_ref(issue_number),
            expected_head,
            {"record.json": canonical_json(record), "index.json": canonical_json(index)},
            message=f"{record['state']} {record['authorization_id']} {record['kind']} {record['record_seq']}",
            timestamp=str(record["recorded_at"]),
        )


# --- advance: the single pure decision function (state machine spec section 6) --------------------------


class _Unknown:
    _instance: _Unknown | None = None

    def __new__(cls) -> _Unknown:
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance

    def __repr__(self) -> str:
        return "UNKNOWN"


#: An indefinite observation (5xx, 429, timeout, partial response). Never a negative fact.
UNKNOWN: Final = _Unknown()


@dataclass(frozen=True, slots=True)
class ArtifactFact:
    artifact_id: int
    name: str
    digest: str
    size: int
    expired: bool


@dataclass(frozen=True, slots=True)
class Facts:
    """Definitive GitHub observations for one authorization. ``UNKNOWN`` makes ``advance`` a no-op."""

    stage_run_active: bool | _Unknown = UNKNOWN
    executor_conclusion: str | None | _Unknown = UNKNOWN
    #: The executor job's own advisory output. Untrusted: it only selects among terminal failure codes.
    executor_advisory_code: str | None = None
    #: ADR 0041 F2: the primary executor's stderr hint and its trusted model-free provider probe, as job outputs.
    #: Only the agreement of both, inside the closed cause set, together with every ledger fact, admits a fallback.
    executor_stderr_category: str | None = None
    executor_probe_category: str | None = None
    #: ADR 0041 F8: the primary job's gateway refusal evidence. Untrusted; it only completes an armed canary.
    executor_canary_refusal: Mapping[str, Any] | None = None
    result_artifacts: tuple[ArtifactFact, ...] | _Unknown = UNKNOWN
    checkpoint_artifacts: tuple[ArtifactFact, ...] | _Unknown = UNKNOWN
    receipt: Mapping[str, Any] | None | _Unknown = UNKNOWN
    remote_branch_head: str | None | _Unknown = UNKNOWN
    remote_head_conforms: bool | _Unknown = UNKNOWN
    open_draft_pr: Mapping[str, Any] | None | _Unknown = UNKNOWN
    preflight_conclusion: str | None | _Unknown = UNKNOWN
    #: The workflow run carrying the pending resume nonce: ``None`` (no such run), "active" or "concluded".
    resume_run_status: str | None | _Unknown = UNKNOWN
    #: A terminal refusal the trusted publisher step reported for the current attempt (SM T4), if any.
    publication_refusal_code: str | None = None
    now: str = "1970-01-01T00:00:00Z"


@dataclass(frozen=True, slots=True)
class Decision:
    action: str  # "noop" | "transition" | "fail" | "resume" | "redispatch" | "abandon_resume" | "freeze"
    target_state: str | None = None
    code: str | None = None
    stage: str | None = None
    reason: str = ""
    evidence_hint: Mapping[str, Any] | None = None


def _instant(text: str) -> datetime:
    if _TIMESTAMP.fullmatch(text) is None:
        raise LedgerSchemaError("malformed UTC timestamp")
    return datetime.fromisoformat(text[:-1]).replace(tzinfo=UTC)


def _deadline_passed(deadline: str, now: str) -> bool:
    return _instant(now) >= _instant(deadline)


def advance(view: AuthorizationView, facts: Facts) -> Decision:
    """Decide at most one step for an authorization whose stage run has concluded.

    The model stage is never resumed: an AUTHORIZED authorization without a bound result fails closed.
    Forward facts never skip a state whose evidence is missing; a contradiction freezes the ledger.
    """

    if view.terminal:
        return Decision("noop", reason="terminal")
    if facts.stage_run_active is UNKNOWN:
        return Decision("noop", reason="stage run status unknown")
    if facts.stage_run_active is True:
        return Decision("noop", reason="owning run still active")
    state = view.state
    branch = view.binding("execution_branch")
    if state in {AUTHORIZED, FALLBACK_AUTHORIZED, RESULT_BOUND}:
        bound = view.evidence[AUTHORIZED]
        lineage = bound.get("remediation") is not None or bound.get("preflight_recovery") is not None
        if lineage and facts.remote_branch_head is UNKNOWN:
            return Decision("noop", reason="lineage branch head unknown")
        if facts.remote_branch_head not in (None, UNKNOWN):
            # ADR 0039 L4/L9: a signed remediation/recovery reuses the existing lineage branch.
            # Only its exact authorized base head is admissible; any movement remains a freeze.
            if not (lineage and facts.remote_branch_head == bound["base_sha"]):
                return Decision("freeze", code="STATE_ROLLBACK_SUSPECTED", reason=f"{branch} exists before VALIDATED")
    if state in {AUTHORIZED, FALLBACK_AUTHORIZED, RESULT_BOUND, VALIDATED} and facts.open_draft_pr not in (
        None,
        UNKNOWN,
    ):
        return Decision("freeze", code="STATE_ROLLBACK_SUSPECTED", reason="a Draft PR exists before PUBLISHED")

    if state == AUTHORIZED:
        if facts.result_artifacts is UNKNOWN or facts.executor_conclusion is UNKNOWN:
            return Decision("noop", reason="executor facts unknown")
        artifacts = [a for a in facts.result_artifacts if a.name == result_artifact_name(view.authorization_id)]
        if len(artifacts) > 1:
            return Decision("fail", code="TRANSPORT_INTEGRITY_FAILED", reason="duplicate result artifacts at bind")
        if len(artifacts) == 1:
            if artifacts[0].expired:
                return Decision("fail", code="RESULT_TRANSPORT_EXPIRED")
            return Decision(
                "transition", target_state=RESULT_BOUND, evidence_hint={"artifact_id": artifacts[0].artifact_id}
            )
        if facts.executor_conclusion in (None, "skipped"):
            return Decision("fail", code="EXECUTION_NOT_STARTED")
        if _fallback_admissible(view, facts, primary_result_artifacts=len(artifacts)):
            return Decision(
                "transition",
                target_state=FALLBACK_AUTHORIZED,
                evidence_hint={
                    "cause": (
                        CANARY_FALLBACK_CAUSE
                        if view.evidence[AUTHORIZED].get("fallback_canary") is True
                        else facts.executor_probe_category
                    )
                },
            )
        return _executor_failure(facts)

    if state == FALLBACK_AUTHORIZED:
        return _fallback_decision(view, facts)

    if state == RESULT_BOUND:
        if facts.receipt is UNKNOWN:
            return Decision("noop", reason="receipt unknown")
        if facts.receipt is not None:
            if facts.receipt.get("verdict") == "REFUSED":
                return Decision("fail", code=_terminal_refusal(facts.receipt.get("code"), VALIDATION_REFUSAL_CODES))
            return Decision("transition", target_state=VALIDATED)
        return _resume_or_fail(view, "validation", facts, "VALIDATION_UNAVAILABLE")

    if state == VALIDATED:
        if facts.remote_branch_head is UNKNOWN:
            return Decision("noop", reason="remote branch unknown")
        if facts.remote_branch_head is not None:
            if facts.remote_head_conforms is UNKNOWN:
                return Decision("noop", reason="remote head conformance unknown")
            if facts.remote_head_conforms:
                return Decision("transition", target_state=PUBLISHED)
            return Decision("fail", code="REMOTE_BRANCH_CONFLICT")
        if facts.publication_refusal_code is not None:
            return Decision("fail", code=_terminal_refusal(facts.publication_refusal_code, PUBLICATION_REFUSAL_CODES))
        if _deadline_passed(view.publish_deadline, facts.now):
            return Decision("fail", code="LIFECYCLE_DEADLINE_EXCEEDED")
        return _resume_or_fail(view, "publication", facts, "PUBLICATION_UNAVAILABLE")

    # PUBLISHED: terminal success needs BOTH a definitive successful exact-head preflight and the Draft PR.
    if facts.open_draft_pr is UNKNOWN or facts.preflight_conclusion is UNKNOWN:
        return Decision("noop", reason="pull request or preflight facts unknown")
    if facts.preflight_conclusion not in (None, "success"):
        return Decision("fail", code="CANDIDATE_PREFLIGHT_FAILED")
    if facts.open_draft_pr is not None and facts.preflight_conclusion == "success":
        return Decision("transition", target_state=COMPLETED)
    if _deadline_passed(view.evidence[PUBLISHED]["deadline_completed_at"], facts.now):
        return Decision("fail", code="CANDIDATE_PREFLIGHT_TIMEOUT")
    return Decision("noop", reason="awaiting exact-head Pre-PR Preflight and Draft PR")


def _fallback_decision(view: AuthorizationView, facts: Facts) -> Decision:
    """ADR 0041 F1: pending until the owner decides; one owner-approved run at a time; no deadline.

    A run whose sign-in never completed launched no model, so it returns the request to pending and the next owner
    approval renews the device code. Once Codex has been launched, its outcome is final: the fallback never repeats.
    """

    pending = view.pending_resume
    if pending is None:
        if view.staged_execution and view.records and view.records[-1]["kind"] == "stage_checkpoint":
            return Decision("resume", stage="fallback", reason="signed stage checkpoint permits the next exact stage")
        return Decision("noop", reason="fallback awaits the owner's explicit approval or rejection")
    status = facts.resume_run_status
    if status is UNKNOWN or status == "active":
        return Decision("noop", reason="owner-approved fallback run unknown or still active")
    if pending["bound_run_id"] is None:
        if status == "concluded":
            return Decision("abandon_resume", stage="fallback", reason="run_concluded_without_output")
        elapsed = (_instant(facts.now) - _instant(pending["dispatched_at"])).total_seconds()
        if elapsed < RESUME_DISPATCH_GRACE_SECONDS:
            return Decision("noop", reason="fallback dispatch within its grace period")
        return Decision("redispatch", stage="fallback", reason="dispatch produced no run; same nonce")
    if facts.result_artifacts is UNKNOWN or facts.executor_conclusion is UNKNOWN:
        return Decision("noop", reason="fallback executor facts unknown")
    primary = [a for a in facts.result_artifacts if a.name == result_artifact_name(view.authorization_id)]
    second = [a for a in facts.result_artifacts if a.name == fallback_result_artifact_name(view.authorization_id)]
    if primary or len(second) > 1:
        return Decision("fail", code="TRANSPORT_INTEGRITY_FAILED", reason="a result other than one fallback result")
    if view.staged_execution:
        checkpoints = facts.checkpoint_artifacts
        if not isinstance(checkpoints, tuple):
            return Decision("noop", reason="checkpoint artifact facts unknown")
        stage_index = len(view.stage_checkpoints) + 1
        total = view.binding("lineage")["adaptive_unit_count"]
        if checkpoints:
            expected_name = stage_checkpoint_artifact_name(view.authorization_id, stage_index)
            if (
                facts.executor_advisory_code is not None
                or len(checkpoints) != 1
                or second
                or stage_index >= total
                or checkpoints[0].name != expected_name
                or checkpoints[0].expired
                or facts.executor_conclusion != "success"
            ):
                return Decision("fail", code="TRANSPORT_INTEGRITY_FAILED", reason="invalid stage checkpoint artifact")
            return Decision("checkpoint", evidence_hint={"artifact_id": checkpoints[0].artifact_id})
        if second and (
            stage_index != total or facts.executor_advisory_code is not None or facts.executor_conclusion != "success"
        ):
            return Decision("fail", code="TRANSPORT_INTEGRITY_FAILED", reason="invalid final stage result")
    if len(second) == 1:
        if second[0].expired:
            return Decision("fail", code="RESULT_TRANSPORT_EXPIRED")
        return Decision("transition", target_state=RESULT_BOUND, evidence_hint={"artifact_id": second[0].artifact_id})
    if (
        view.staged_execution
        and view.stage_checkpoints
        and facts.executor_advisory_code in {"MODEL_TIMEOUT", "PROVIDER_QUOTA", "PROVIDER_UNAVAILABLE"}
    ):
        return Decision("abandon_resume", stage="fallback", reason="resume from last signed stage checkpoint")
    if facts.executor_advisory_code == "FALLBACK_SESSION_NOT_STARTED" or facts.executor_conclusion in (None, "skipped"):
        return Decision("abandon_resume", stage="fallback", reason="run_concluded_without_output")
    return _executor_failure(facts)


def _executor_failure(facts: Facts) -> Decision:
    advisory = {"SECRET_IN_RESULT": "SECRET_IN_RESULT", "MODEL_TIMEOUT": "EXECUTOR_RESULT_TIMEOUT"}
    return Decision("fail", code=advisory.get(str(facts.executor_advisory_code), "EXECUTION_NOT_COMPLETED"))


def _fallback_admissible(view: AuthorizationView, facts: Facts, *, primary_result_artifacts: int) -> bool:
    """ADR 0041 F1/F2: one fallback, only when it was bound at authorization and the policy admits the cause.

    The order is fixed here, in trusted code: Kilo is the primary and Codex the only fallback. A probe category is
    only ever reported after a launched, isolated primary run, so its presence is what proves the primary started.
    """

    if view.evidence[AUTHORIZED].get("fallback") is None or FALLBACK_AUTHORIZED in view.evidence:
        return False
    if _deadline_passed(view.binding("deadline_published_at"), facts.now):
        return False
    stderr, probe = facts.executor_stderr_category, facts.executor_probe_category
    if stderr not in FALLBACK_SIGNAL_CATEGORIES or probe not in FALLBACK_SIGNAL_CATEGORIES:
        return False
    if view.evidence[AUTHORIZED].get("fallback_canary") is True:
        # ADR 0041 F8: the armed canary admits only an induced gateway refusal both observers saw, with its evidence.
        # It never admits RATE_LIMIT or QUOTA_EXCEEDED, and its NETWORK is recorded only as CANARY_NETWORK.
        if not (stderr == probe == "NETWORK" and canary_refusal_conforms(facts.executor_canary_refusal)):
            return False
    return permit_codex_fallback(
        FallbackEvidence(
            primary="kilo",
            secondary="codex",
            stderr_category=str(stderr),
            probe_category=str(probe),
            primary_result_artifacts=primary_result_artifacts,
            authorization_valid=view.state == AUTHORIZED and not view.terminal,
            proof_published=False,
            isolation_verified=probe is not None,
            workspace_exclusive=True,
            attempts_started=1,
        )
    )


def canary_refusal_conforms(refusal: object) -> bool:
    """The F8 gateway refusal evidence, in its closed ledger form (``FALLBACK_AUTHORIZED.canary_refusal``)."""

    if not isinstance(refusal, Mapping):
        return False
    try:
        _CANARY_REFUSAL(dict(refusal), "canary_refusal")
    except LedgerSchemaError:
        return False
    return True


def _terminal_refusal(code: object, allowed: frozenset[str]) -> str:
    """A trusted stage's refusal selects its terminal code only from that stage's closed set."""

    if not isinstance(code, str) or code not in allowed:
        raise LedgerSchemaError("stage refusal code is outside the stage's closed vocabulary")
    return code


def _resume_or_fail(view: AuthorizationView, stage: str, facts: Facts, exhausted_code: str) -> Decision:
    if facts.result_artifacts is UNKNOWN:
        return Decision("noop", reason="transport facts unknown")
    bound_id = view.evidence[RESULT_BOUND]["result_artifact"]["artifact_id"]
    bound = [a for a in facts.result_artifacts if a.artifact_id == bound_id]
    if not bound or bound[0].expired:
        return Decision("fail", code="RESULT_TRANSPORT_EXPIRED")
    _state, cap = RESUME_STAGES[stage]
    pending = view.pending_resume
    if pending is not None:
        status = facts.resume_run_status
        if status is UNKNOWN or status == "active":
            return Decision("noop", reason="pending resume run unknown or still active")
        if status == "concluded":
            return Decision("abandon_resume", stage=stage, reason="run_concluded_without_output")
        if pending["bound_run_id"] is not None:
            return Decision("noop", reason="bound resume run not observable yet")
        elapsed = (_instant(facts.now) - _instant(pending["dispatched_at"])).total_seconds()
        if elapsed < RESUME_DISPATCH_GRACE_SECONDS:
            return Decision("noop", reason="resume dispatch within its grace period")
        return Decision("redispatch", stage=stage, reason="dispatch produced no run; same nonce, no attempt consumed")
    attempts = (view.resume_attempts or {}).get(stage, 0)
    if attempts + 1 >= cap:
        return Decision("fail", code=exhausted_code)
    return Decision("resume", stage=stage)
