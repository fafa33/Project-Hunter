"""Anchored knowledge ledger for the review → knowledge → prevention → remediation loop (ADR 0039 L1–L3, L8).

One forward-only chain on ``refs/heads/hunter-state/v1/knowledge``: one ``record.json`` per commit,
K_STATE-signed under its own domain, under the same anchor, lease CAS and run provenance as the Issue and
Source Handling ledgers (ADR 0037 D2/D2a). Every record kind is insert-only and unique per key, so duplicate
delivery, crashes and lost acknowledgements resolve to exactly one record.

The ledger stores only what is already public on the PR (provenance, path, a bounded normalized claim) plus
digests. Reviewer prose is evidence: it is never an invariant. A family mapping is either deterministic
(structured tag or an already-mapped fingerprint) or proven by a RED→GREEN regression (``basis: proven``).
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
import subprocess
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from hunter.automation import issue_agent_state as state
from hunter.automation.issue_agent_state import (
    POSITIVE,
    RECORDED_BY_VALIDATOR,
    SHA40,
    SHA64,
    TIMESTAMP,
    GitLedgerStore,
    LedgerCorruptError,
    LedgerSchemaError,
    ProvenanceCheck,
    TrustRoots,
    _enum,
    _exact,
    _int,
    _list,
    _object,
    _optional,
    _pattern,
    canonical_json,
    record_digest,
    sha256_hex,
    sign_record,
    verify_record_signature,
)
from hunter.evidence_intelligence.knowledge_extraction_authority import (
    KnowledgeExtractionAuthority,
    KnowledgeExtractionError,
    learning_clause_id,
    validate_owner_adjudication,
)

KNOWLEDGE_LEDGER_REF: Final = "refs/heads/hunter-state/v1/knowledge"
KNOWLEDGE_LEDGER_DOMAIN: Final = "hunter-knowledge-ledger-v1"
RECORD_SCHEMA_VERSION: Final = "hunter-knowledge-record-v1"
_RECEIPT_RECORD_V2: Final = "hunter-knowledge-record-v2"
# GitHub's per-blob hard limit. Larger invariants use ordered chunks, not a larger record or truncated text.
_MAX_ATTACHMENT_BYTES: Final = 100 * 1024 * 1024
MAX_CLAIM_CHARS: Final = 280
MAX_REMEDIATIONS_PER_FINDING: Final = 2
MAX_REMEDIATIONS_PER_PR: Final = 5

_LOGIN = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})(?:\[bot\])?")
_PATH = re.compile(r"[A-Za-z0-9._@+/-]{1,512}")
_FAMILY = re.compile(r"DFF-[0-9]{3}")
_FAMILY_TAG = re.compile(r"\[family:(DFF-[0-9]{3})\]", re.IGNORECASE)
_TEST_ID = re.compile(r"tests/[A-Za-z0-9_./-]{1,200}\.py::[A-Za-z0-9_\[\]-]{1,200}")
_CLAIM = re.compile(r"[\x20-\x7e]{1,280}")
_TITLE = re.compile(r"[a-z0-9][a-z0-9-]{2,99}")
_TEXT = re.compile(r"[\x20-\x7e]{12,1000}")

#: Which ledger role may write which kind (ADR 0039 L2).
WRITER_ROLES: Final[Mapping[str, frozenset[str]]] = {
    "finding_ingested": frozenset({"knowledge-ingest", "reconcile"}),
    "sonar_material_observed": frozenset({"knowledge-ingest"}),
    "finding_classified": frozenset({"knowledge-ingest", "record-validation", "reconcile"}),
    "family_candidate": frozenset({"record-validation", "reconcile"}),
    "remediation_requested": frozenset({"reconcile"}),
    "finding_proven": frozenset({"reconcile"}),
    "historical_evidence_assessed": frozenset({"knowledge-ingest"}),
    "thread_resolved": frozenset({"reconcile"}),
    "recurrence": frozenset({"reconcile"}),
    "verified_e2e_outcome": frozenset({"knowledge-ingest"}),
    "knowledge_receipt": frozenset({"knowledge-ingest", "reconcile"}),
    "knowledge_receipt_promoted": frozenset({"knowledge-ingest"}),
    "knowledge_receipt_superseded": frozenset({"knowledge-ingest"}),
}

_PROVENANCE = _object(
    {
        "pull_request_number": POSITIVE,
        "reviewed_head_sha": SHA40,
        "reviewed_base_sha": SHA40,
        "source_event_head_sha": _optional(SHA40),
        "provider": _enum({"github-review", "sonar"}),
        "reviewer": _pattern(_LOGIN),
        "comment_id": POSITIVE,
        "path": _pattern(_PATH),
        "line": _optional(POSITIVE),
    },
    optional={"source_issue_key": _pattern(re.compile(r"[A-Za-z0-9_-]{1,128}"))},
)
_CLASSIFICATION = _object(
    {
        "finding_id": SHA64,
        "outcome": _enum({"matched", "candidate-new-family", "false-positive-claimed", "ambiguous"}),
        "family_id": _optional(_pattern(_FAMILY)),
        "candidate_id": _optional(SHA64),
        "basis": _enum({"deterministic", "proven"}),
        "regression_tests": _list(_pattern(_TEST_ID), maximum=32),
        "authorization_id": _optional(state.AUTHORIZATION_ID),
    }
)
_RECEIPT_FIELDS = {
    "finding_id": SHA64,
    "fingerprint": SHA64,
    "invariant": _pattern(_TEXT),
    "affected_paths": _list(_pattern(_PATH), maximum=32),
    "correction_commit": SHA40,
    "regression_evidence": _list(_pattern(_TEST_ID), maximum=32),
    "outcome": _enum({"matched-family", "pending-adjudication"}),
    "family_id": _optional(_pattern(_FAMILY)),
}

EVIDENCE_SCHEMAS: Final = {
    # Positive lifecycle evidence is not a finding and cannot authorize proof by itself.
    "verified_e2e_outcome": _object(
        {
            "issue_number": POSITIVE,
            "pull_request_number": POSITIVE,
            "head_sha": SHA40,
            "base_sha": SHA40,
            "merge_commit_sha": SHA40,
            "lifecycle_run_id": POSITIVE,
            "lifecycle_run_attempt": POSITIVE,
            "authoritative_job": _pattern(_PATH),
            "proof_digest": SHA64,
            "conclusion": _exact("success"),
            "admission_run_id": POSITIVE,
            "source": _exact("github-authenticated-canonical-proof"),
        }
    ),
    "finding_ingested": _object(
        {
            "finding_id": SHA64,
            "fingerprint": SHA64,
            "claim": _pattern(_CLAIM),
            "provenance": _PROVENANCE,
        }
    ),
    "finding_classified": _CLASSIFICATION,
    # A retrospective assessment describes authenticated old commits and check runs.
    # It NEVER substitutes for exact-head Issue-agent finding_proven or thread_resolved.
    "historical_evidence_assessed": _object(
        {
            "finding_id": SHA64,
            "pull_request_number": POSITIVE,
            "comment_id": POSITIVE,
            "reviewed_head_sha": SHA40,
            "remediation_commit_sha": SHA40,
            "final_head_sha": SHA40,
            "merge_commit_sha": SHA40,
            "hosted_preflight_run_id": POSITIVE,
            "regression_tests": _list(_pattern(_TEST_ID), maximum=16),
            "disposition": _enum({"historical-fix-evidence", "historical-regression-gap"}),
            "source": _exact("github-authenticated-historical-review"),
        },
        optional={"ingested_head_sha": SHA40},
    ),
    "family_candidate": _object(
        {
            "candidate_id": SHA64,
            "title": _pattern(_TITLE),
            "invariant": _pattern(_TEXT),
            "changed_paths": _list(_pattern(_PATH), maximum=32),
            "source_finding_ids": _list(SHA64, maximum=64),
            "regression_tests": _list(_pattern(_TEST_ID), maximum=32),
        }
    ),
    "remediation_requested": _object(
        {
            "finding_id": SHA64,
            "attempt": _int(1),
            "pull_request_number": POSITIVE,
            "bound_head_sha": SHA40,
            "authorization_id": state.AUTHORIZATION_ID,
        }
    ),
    "finding_proven": _object(
        {
            "finding_id": SHA64,
            "authorization_id": state.AUTHORIZATION_ID,
            "remediated_head_sha": SHA40,
            "receipt_sha256": SHA64,
            "preflight_run_id": POSITIVE,
            "regression_tests": _list(_pattern(_TEST_ID), maximum=32),
        }
    ),
    "thread_resolved": _object(
        {
            "finding_id": SHA64,
            "remediated_head_sha": SHA40,
            "reply_comment_id": POSITIVE,
        },
        # A manually created PR is adopted from a signed Knowledge Receipt instead of a fabricated
        # Issue Agent authorization. The digest binds this resolution to that exact signed record.
        optional={"adoption_receipt_sha256": SHA64, "owner_reply_sha256": SHA64, "reviewed_base_sha": SHA40},
    ),
    "recurrence": _object({"family_id": _pattern(_FAMILY), "finding_id": SHA64}),
    # ADR 0039 L11 (Issue #527): the fast-path Knowledge Receipt. Deterministic, bounded,
    # repository-local evidence that a confirmed finding was corrected with regression proof,
    # written before thread resolution. ``outcome`` is ``pending-adjudication`` whenever a
    # deterministic family link is not yet available; that is a valid, non-blocking terminal
    # receipt state, never an absence of one.
    "sonar_material_observed": _object({"finding_id": SHA64, "observed_head_sha": SHA40}),
    "knowledge_receipt": _object(_RECEIPT_FIELDS),
    "knowledge_receipt_superseded": _object({**_RECEIPT_FIELDS, "previous_receipt_sha256": SHA64}),
    "knowledge_receipt_promoted": _object(
        {"finding_id": SHA64, "pending_receipt_sha256": SHA64, "family_id": _pattern(_FAMILY)}
    ),
}
_RECORD = _object(
    {
        "schema_version": _enum({RECORD_SCHEMA_VERSION, _RECEIPT_RECORD_V2}),
        "kind": _enum(EVIDENCE_SCHEMAS),
        "key": SHA64,
        "record_seq": _int(0),
        "prev_record_sha256": _optional(SHA64),
        "recorded_at": TIMESTAMP,
        "recorded_by": RECORDED_BY_VALIDATOR,
        "repository_id": POSITIVE,
        "evidence": lambda _value, _where: None,
        "signature": lambda _value, _where: None,
    }
)


class KnowledgeLedgerError(LedgerCorruptError):
    """The knowledge ledger failed verification or a write would break an L2 invariant."""


class FindingRefused(ValueError):
    """A reviewer observation is not an admissible finding (malformed, unauthenticated, wrong head)."""


# --- identity, normalization, fingerprint (L1) ----------------------------------------------------------


def finding_id(repository_id: int, pull_request_number: int, comment_id: int) -> str:
    return sha256_hex(
        canonical_json(
            {"repository_id": repository_id, "pull_request_number": pull_request_number, "comment_id": comment_id}
        )
    )


_MARKUP = (
    re.compile(r"<!--.*?-->", re.S),
    re.compile(r"!\[[^\]]*\]\([^)]*\)"),
    re.compile(r"<[^>]+>"),
    re.compile(r"\[([^\]]*)\]\([^)]*\)"),
    re.compile(r"```.*?```", re.S),
)


def normalized_claim(message: str) -> str:
    """The first sentence of a finding, without markup, badges, links or numbers; printable ASCII, bounded."""

    text = message
    for pattern in _MARKUP[:3]:
        text = pattern.sub(" ", text)
    text = _MARKUP[3].sub(r"\1", text)
    text = _MARKUP[4].sub(" ", text)
    text = _FAMILY_TAG.sub(" ", text)
    text = re.sub(r"[*_`#>|~]", " ", text)
    text = " ".join(text.split())
    sentence = re.split(r"(?<=[.!?])\s", text, maxsplit=1)[0] if text else ""
    sentence = re.sub(r"\d+", " ", sentence.lower())
    sentence = "".join(ch if 0x20 <= ord(ch) < 0x7F else " " for ch in sentence)
    sentence = " ".join(sentence.split())[:MAX_CLAIM_CHARS].strip()
    if not sentence:
        raise FindingRefused("the finding has no textual claim")
    return sentence


def fingerprint(path: str, claim: str) -> str:
    return sha256_hex(canonical_json({"path": path, "claim": claim}))


def finding_from_observation(
    observation: Mapping[str, Any], *, repository_id: int, trusted_reviewers: frozenset[str]
) -> dict[str, Any]:
    """L1 evidence for one authenticated GitHub inline thread observation."""

    event = str(observation.get("event_id", ""))
    match = re.fullmatch(r"review-comment-([1-9][0-9]{0,18})", event)
    sonar = re.fullmatch(r"sonar-issue-([A-Za-z0-9_-]{1,128})", event)
    if match is None and (sonar is None or observation.get("provider") != "sonar"):
        raise FindingRefused("only authenticated inline reviews or Sonar issues are findings")
    if match is not None and observation.get("provider") != "github-review":
        raise FindingRefused("GitHub comment identity requires GitHub provenance")
    reviewer = str(observation.get("reviewer", ""))
    # Reviewer authority is independent of learning ingestion. GitHub API
    # authenticates the source; reviewer identity remains evidence, not a gate.
    if not reviewer.strip():
        raise FindingRefused("an inline finding must identify its author")
    path = observation.get("path")
    if not isinstance(path, str) or not path:
        raise FindingRefused("an inline finding must name its path")
    claim = normalized_claim(str(observation.get("message", "")))
    # Domain-separate provider identities from GitHub's numeric comment IDs.
    comment = (
        int(match.group(1))
        if match is not None
        else int(sha256_hex(canonical_json({"sonar_issue_key": sonar.group(1)}))[:15], 16) + 10**18
    )
    provenance = {
        "pull_request_number": observation.get("source_pr"),
        "reviewed_head_sha": observation.get("reviewed_head_sha"),
        "reviewed_base_sha": observation.get("reviewed_base_sha"),
        "source_event_head_sha": observation.get("source_event_head_sha"),
        "provider": observation.get("provider"),
        "reviewer": reviewer,
        "comment_id": comment,
        "path": path,
        "line": observation.get("line"),
    }
    if sonar is not None:
        provenance["source_issue_key"] = sonar.group(1)
    evidence = {
        "finding_id": finding_id(repository_id, int(provenance["pull_request_number"] or 0), comment),
        "fingerprint": fingerprint(path, claim),
        "claim": claim,
        "provenance": provenance,
    }
    try:
        EVIDENCE_SCHEMAS["finding_ingested"](evidence, "finding")
    except LedgerSchemaError as error:
        raise FindingRefused(f"malformed finding: {error}") from None
    return evidence


def family_tag(message: str) -> str | None:
    tags = {match.upper() for match in _FAMILY_TAG.findall(message)}
    if len(tags) > 1:
        raise FindingRefused("a finding names more than one family")
    return next(iter(tags), None)


def candidate_id(invariant: str, changed_paths: Sequence[str]) -> str:
    return sha256_hex(canonical_json({"invariant": invariant, "changed_paths": sorted(changed_paths)}))


def receipt_schema_problems(
    *,
    correction_commit: str,
    invariant: str,
    affected_path: str,
    regression_evidence: Sequence[str],
    v2: bool = False,
) -> list[str]:
    """The single source of truth for ``knowledge_receipt`` field conformance (ADR 0039 L11, Issue #527).

    Reused both by the collector, to decide fast-path receipt eligibility *before* any abbreviated or
    malformed owner-disposition evidence is treated as satisfying the obligation, and by
    ``receipt_writes``, as its own last line of defense so a write it builds can never reach
    ``append()`` already known to be schema-invalid and abort an otherwise-valid batch. An empty
    result means every field already satisfies the exact pattern ``EVIDENCE_SCHEMAS["knowledge_receipt"]``
    enforces at append time -- never a looser or stricter check than the schema itself.
    """

    problems: list[str] = []
    for value, validator, name in (
        (correction_commit, SHA40, "correction_commit"),
        (invariant, _pattern(_TEXT), "invariant"),
        (affected_path, _pattern(_PATH), "affected_path"),
    ):
        try:
            if name == "invariant" and v2:
                if not isinstance(value, str) or len(value.strip()) < 12 or "\x00" in value:
                    raise LedgerSchemaError("invariant is incomplete")
                value.encode("utf-8")
            else:
                validator(value, name)
        except (LedgerSchemaError, UnicodeError):
            problems.append(name)
    evidence_validator = _list(_pattern(_TEST_ID), maximum=32)
    if not regression_evidence:
        problems.append("regression_evidence")
    else:
        try:
            evidence_validator(list(regression_evidence), "regression_evidence")
        except LedgerSchemaError:
            problems.append("regression_evidence")
    return problems


# --- the verified view -----------------------------------------------------------------------------------


@dataclass(slots=True)
class Finding:
    ingested: dict[str, Any]
    classifications: dict[str, dict[str, Any]] = field(default_factory=dict)  # basis -> evidence
    remediations: list[dict[str, Any]] = field(default_factory=list)
    proven: dict[str, Any] | None = None
    resolved: dict[str, Any] | None = None
    historical_assessment: dict[str, Any] | None = None
    receipt: dict[str, Any] | None = None
    receipt_digest: str | None = None
    receipt_v2_transport_only: bool = False
    sonar_material: bool = False

    @property
    def path(self) -> str:
        return str(self.ingested["provenance"]["path"])

    @property
    def pull_request_number(self) -> int:
        return int(self.ingested["provenance"]["pull_request_number"])

    @property
    def classification(self) -> dict[str, Any] | None:
        return self.classifications.get("proven") or self.classifications.get("deterministic")

    @property
    def open(self) -> bool:
        return self.resolved is None


@dataclass(slots=True)
class KnowledgeView:
    repository_id: int
    findings: dict[str, Finding] = field(default_factory=dict)
    verified_e2e_outcomes: dict[str, dict[str, Any]] = field(default_factory=dict)
    candidates: dict[str, dict[str, Any]] = field(default_factory=dict)
    recurrences: set[tuple[str, str]] = field(default_factory=set)
    keys: dict[tuple[str, str], str] = field(default_factory=dict)  # (kind, key) -> evidence digest
    head_record_digest: str | None = None
    next_seq: int = 0

    def matched_family_for(self, print_: str) -> str | None:
        families = {
            classification["family_id"]
            for item in self.findings.values()
            if item.ingested["fingerprint"] == print_
            and (classification := item.classification) is not None
            and classification["outcome"] == "matched"
        }
        return next(iter(families)) if len(families) == 1 else None

    def remediations_for_pr(self, pull_request_number: int) -> int:
        return sum(
            len(item.remediations) for item in self.findings.values() if item.pull_request_number == pull_request_number
        )


def record_key(kind: str, evidence: Mapping[str, Any]) -> str:
    """The L2 uniqueness key of a record, derived only from its evidence."""

    if kind in {
        "finding_ingested",
        "sonar_material_observed",
        "finding_proven",
        "thread_resolved",
        "historical_evidence_assessed",
        "knowledge_receipt",
        "knowledge_receipt_promoted",
    }:
        return str(evidence["finding_id"])
    if kind == "knowledge_receipt_superseded":
        return sha256_hex(
            canonical_json(
                {"finding_id": evidence["finding_id"], "previous_receipt_sha256": evidence["previous_receipt_sha256"]}
            )
        )
    if kind == "verified_e2e_outcome":
        return sha256_hex(
            canonical_json(
                {"issue_number": evidence["issue_number"], "pull_request_number": evidence["pull_request_number"]}
            )
        )
    if kind == "finding_classified":
        return sha256_hex(canonical_json({"finding_id": evidence["finding_id"], "basis": evidence["basis"]}))
    if kind == "family_candidate":
        return str(evidence["candidate_id"])
    if kind == "remediation_requested":
        return sha256_hex(canonical_json({"finding_id": evidence["finding_id"], "attempt": evidence["attempt"]}))
    if kind == "recurrence":
        return sha256_hex(canonical_json({"family_id": evidence["family_id"], "finding_id": evidence["finding_id"]}))
    raise KnowledgeLedgerError(f"unknown kind {kind}")


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise KnowledgeLedgerError(message)


# v2 changes only the invariant transport. Logical kind, key and existing receipt semantics are unchanged.
_CHUNK_SCHEMA = _object({"byte_length": POSITIVE, "sha256": SHA64})
_MANIFEST_SCHEMA = _object(
    {
        "encoding": _exact("utf-8"),
        "byte_length": POSITIVE,
        "sha256": SHA64,
        # The signed record's physical bound already limits the number of descriptors.
        "chunks": _list(_CHUNK_SCHEMA, maximum=state.MAX_RECORD_BYTES, unique=False),
    }
)
_V2_EVIDENCE = {
    "knowledge_receipt": _object(
        {**_RECEIPT_FIELDS, "invariant": _MANIFEST_SCHEMA},
        optional={"adjudication": _MANIFEST_SCHEMA, "registry_witness": _MANIFEST_SCHEMA},
    ),
    "knowledge_receipt_superseded": _object(
        {**_RECEIPT_FIELDS, "invariant": _MANIFEST_SCHEMA, "previous_receipt_sha256": SHA64},
        optional={"adjudication": _MANIFEST_SCHEMA, "registry_witness": _MANIFEST_SCHEMA},
    ),
}


def _decode_json_object(raw: bytes) -> dict[str, Any]:
    def unique_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate key")
            result[key] = value
        return result

    try:
        record = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_pairs)
        if not isinstance(record, dict):
            raise ValueError("record not object")
        canonical_json(record)  # Reject nonfinite or invalid Unicode values before signature verification.
    except (ValueError, UnicodeError, RecursionError):
        raise KnowledgeLedgerError("knowledge record is not valid closed UTF-8 JSON") from None
    return record


def _decode_record(raw: bytes) -> dict[str, Any]:
    _require(len(raw) <= state.MAX_RECORD_BYTES, "knowledge record exceeds its size bound")
    return _decode_json_object(raw)


def _verify_record(
    view: KnowledgeView, record: Mapping[str, Any], *, trust: TrustRoots, provenance: ProvenanceCheck
) -> dict[str, Any]:
    """Authenticate the envelope and prefix before deriving any attachment layout."""
    try:
        record = _decode_record(canonical_json(record))
        _RECORD(record, "knowledge record")
        kind = record["kind"]
        schema = _V2_EVIDENCE if record["schema_version"] == _RECEIPT_RECORD_V2 else EVIDENCE_SCHEMAS
        if kind not in schema:
            raise LedgerSchemaError("v2 is restricted to receipt transport")
        schema[kind](record["evidence"], f"knowledge evidence[{kind}]")
    except (LedgerSchemaError, ValueError, UnicodeError, RecursionError) as error:
        raise KnowledgeLedgerError(f"schema: {error}") from None
    verify_record_signature(record, trust.state_keys, domain=KNOWLEDGE_LEDGER_DOMAIN)
    _require(record["record_seq"] == view.next_seq, "knowledge record sequence is not contiguous")
    _require(record["prev_record_sha256"] == view.head_record_digest, "knowledge record does not chain")
    _require(record["repository_id"] == view.repository_id == trust.repository_id, "foreign repository")
    _require(record["recorded_by"]["role"] in WRITER_ROLES[kind], f"role may not write {kind}")
    _require(bool(provenance(record["recorded_by"], record)), "knowledge record was not written by a trusted run")
    evidence = record["evidence"]
    _require(record["key"] == record_key(kind, evidence), "knowledge record key is not derived from its evidence")
    _require((kind, record["key"]) not in view.keys, f"{kind} is insert-only and already recorded")
    return dict(record)


def _manifest_layout(prefix: str, manifest: Mapping[str, Any]) -> dict[str, int]:
    chunks = manifest["chunks"]
    _require(bool(chunks), "empty invariant attachment manifest")
    _require(
        all(chunk["byte_length"] <= _MAX_ATTACHMENT_BYTES for chunk in chunks),
        "invariant chunk exceeds physical blob limit",
    )
    _require(sum(chunk["byte_length"] for chunk in chunks) == manifest["byte_length"], "invariant length mismatch")
    _require(
        all(chunk["byte_length"] == _MAX_ATTACHMENT_BYTES for chunk in chunks[:-1]),
        "invariant chunks must split only at the physical blob limit",
    )
    return {f"{prefix}-{index:06d}.utf8": chunk["byte_length"] for index, chunk in enumerate(chunks, 1)}


def _attachment_layout(record: Mapping[str, Any]) -> dict[str, int]:
    if record["schema_version"] == RECORD_SCHEMA_VERSION:
        return {}
    evidence = record["evidence"]
    layout = _manifest_layout("invariant", evidence["invariant"])
    _require(
        ("adjudication" in evidence) == ("registry_witness" in evidence),
        "v2 scoped adjudication requires registry witness",
    )
    if "adjudication" in evidence:
        layout.update(_manifest_layout("adjudication", evidence["adjudication"]))
        layout.update(_manifest_layout("registry", evidence["registry_witness"]))
    return layout


def _hydrate_manifest(prefix: str, manifest: Mapping[str, Any], attachments: Mapping[str, bytes]) -> bytes:
    pieces = []
    for (name, length), chunk in zip(_manifest_layout(prefix, manifest).items(), manifest["chunks"], strict=True):
        raw = attachments[name]
        _require(len(raw) == length and sha256_hex(raw) == chunk["sha256"], "invariant chunk digest or size mismatch")
        pieces.append(raw)
    full = b"".join(pieces)
    _require(sha256_hex(full) == manifest["sha256"], "invariant aggregate digest mismatch")
    return full


def _logical_evidence(record: Mapping[str, Any], attachments: Mapping[str, bytes]) -> dict[str, Any]:
    evidence = dict(record["evidence"])
    layout = _attachment_layout(record)
    _require(set(attachments) == set(layout), "knowledge attachment layout mismatch")
    if record["schema_version"] == RECORD_SCHEMA_VERSION:
        return evidence
    full = _hydrate_manifest("invariant", evidence["invariant"], attachments)
    try:
        invariant = full.decode("utf-8", errors="strict")
    except UnicodeError:
        raise KnowledgeLedgerError("invariant is not valid UTF-8") from None
    _require(len(invariant.strip()) >= 12 and "\x00" not in invariant, "invariant text is incomplete or invalid")
    evidence["invariant"] = invariant
    if "adjudication" in evidence:
        raw = _hydrate_manifest("adjudication", evidence["adjudication"], attachments)
        # Exact canonical bytes; reject duplicate keys / alternate encodings.
        adjudication = _decode_json_object(raw)
        _require(canonical_json(adjudication) == raw, "adjudication is not canonical UTF-8 JSON")
        evidence["adjudication"] = adjudication
        witness_raw = _hydrate_manifest("registry", evidence.pop("registry_witness"), attachments)
        witness = _decode_json_object(witness_raw)
        _require(canonical_json(witness) == witness_raw, "registry witness is not canonical UTF-8 JSON")
        registry_bytes = _verify_registry_witness(witness, record["recorded_by"]["head_sha"])
        _validate_scoped_receipt(evidence, registry_bytes=registry_bytes)
    return evidence


def _git_object_id(kind: str, raw: bytes) -> str:
    # Git SHA-1 object identifiers, NOT the security digest of knowledge. The
    # commit ID is independently authenticated by existing run provenance;
    # all transported bytes, including the registry, also have signed SHA256.
    framed = f"{kind} {len(raw)}\0".encode("ascii") + raw
    return hashlib.sha1(framed, usedforsecurity=False).hexdigest()


def _tree_member(raw: bytes, name: bytes, mode: bytes) -> str:
    entries: dict[bytes, tuple[bytes, str]] = {}
    offset = 0
    while offset < len(raw):
        space = raw.find(b" ", offset)
        nul = raw.find(b"\0", space + 1)
        _require(space > offset and nul > space + 1 and nul + 21 <= len(raw), "registry Git tree is malformed")
        key = raw[space + 1 : nul]
        _require(key not in entries and b"/" not in key, "registry Git tree has ambiguous members")
        entries[key] = (raw[offset:space], raw[nul + 1 : nul + 21].hex())
        offset = nul + 21
    selected = entries.get(name)
    _require(selected is not None and selected[0] == mode, "registry Git tree has missing or noncanonical member")
    assert selected is not None
    return selected[1]


def _commit_root(raw: bytes) -> str:
    first = raw.split(b"\n", 1)[0]
    _require(first.startswith(b"tree ") and len(first) == 45, "registry commit has no canonical root tree")
    try:
        root = first[5:].decode("ascii")
        SHA40(root, "registry root tree")
    except (UnicodeError, LedgerSchemaError) as error:
        raise KnowledgeLedgerError("registry commit tree identity invalid") from error
    return root


def _verify_registry_witness(witness: Mapping[str, Any], writer_head: str) -> bytes:
    """Verify native Git object inclusion at the already-authenticated Writer run HEAD.

    This is portable offline proof, not another trust root or mutable registry reference.
    """
    _require(
        set(witness) == {"commit", "root_tree", "docs_tree", "registry"}, "registry witness fields are not canonical"
    )
    try:
        commit, root, docs = (base64.b64decode(witness[k], validate=True) for k in ("commit", "root_tree", "docs_tree"))
        registry = witness["registry"].encode("utf-8")
    except (AttributeError, TypeError, ValueError, UnicodeError) as error:
        raise KnowledgeLedgerError("registry witness bytes are malformed") from error
    _require(
        _git_object_id("commit", commit) == writer_head, "registry witness does not bind authenticated writer head"
    )
    _require(_git_object_id("tree", root) == _commit_root(commit), "registry root tree digest mismatch")
    _require(
        _git_object_id("tree", docs) == _tree_member(root, b"docs", b"40000"), "registry docs tree digest mismatch"
    )
    _require(
        _git_object_id("blob", registry) == _tree_member(docs, b"DEFECT_REGISTRY.json", b"100644"),
        "registry blob digest mismatch",
    )
    return registry


def _registry_witness(path: Path, writer_head: str) -> dict[str, str]:
    try:
        SHA40(writer_head, "registry writer head")
    except LedgerSchemaError as error:
        raise KnowledgeLedgerError("registry writer head invalid") from error
    _require(
        path.name == "DEFECT_REGISTRY.json" and path.parent.name == "docs", "registry must be the canonical Git path"
    )
    repo = path.resolve().parents[1]

    def read_object(kind: str, oid: str) -> bytes:
        try:
            result = subprocess.run(
                ["git", "-C", str(repo), "--no-replace-objects", "cat-file", kind, oid],
                capture_output=True,
                check=True,
                timeout=30,
            )
        except (OSError, subprocess.SubprocessError) as error:
            raise KnowledgeLedgerError("registry commit or object unavailable at writer head") from error
        return result.stdout

    commit = read_object("commit", writer_head)
    root = read_object("tree", _commit_root(commit))
    docs = read_object("tree", _tree_member(root, b"docs", b"40000"))
    raw = read_object("blob", _tree_member(docs, b"DEFECT_REGISTRY.json", b"100644"))
    try:
        _require(raw == path.read_bytes(), "registry checkout differs from authenticated writer head")
        witness = {
            "commit": base64.b64encode(commit).decode("ascii"),
            "root_tree": base64.b64encode(root).decode("ascii"),
            "docs_tree": base64.b64encode(docs).decode("ascii"),
            "registry": raw.decode("utf-8"),
        }
    except (OSError, UnicodeError) as error:
        raise KnowledgeLedgerError("registry witness source unreadable") from error
    _verify_registry_witness(witness, writer_head)
    return witness


def _validate_scoped_receipt(
    evidence: Mapping[str, Any],
    *,
    registry: Path | None = None,
    registry_bytes: bytes | None = None,
    repository: str | None = None,
    owner_login: str | None = None,
    require_registry: bool = False,
) -> dict[str, Any]:
    raw = evidence.get("adjudication")
    _require(isinstance(raw, dict) and set(raw) == {"source", "scoped_clause"}, "v2 adjudication is incomplete")
    assert isinstance(raw, dict)
    try:
        proof = validate_owner_adjudication(raw["source"], repository=repository, owner_login=owner_login)
    except KnowledgeExtractionError as error:
        raise KnowledgeLedgerError(str(error)) from error
    binding = raw["scoped_clause"]
    _require(
        isinstance(binding, dict) and set(binding) == {"clause_id", "canonical_clause", "registry_digest"},
        "v2 clause binding is incomplete",
    )
    assert isinstance(binding, dict)
    _require(
        isinstance(binding["canonical_clause"], str)
        and bool(binding["canonical_clause"].strip())
        and binding["clause_id"] == learning_clause_id(proof["family_id"], binding["canonical_clause"]),
        "v2 canonical clause identity mismatch",
    )
    try:
        SHA64(binding["registry_digest"], "v2 registry digest")
    except LedgerSchemaError as error:
        raise KnowledgeLedgerError(str(error)) from error
    _require(
        evidence.get("outcome") == "matched-family"
        and evidence.get("family_id") == proof["family_id"]
        and evidence.get("invariant") == proof["invariant"]
        and evidence.get("affected_paths") == [proof["affected_path"]]
        and evidence.get("correction_commit") == proof["correction_commit"]
        and evidence.get("regression_evidence") == proof["regression_evidence"],
        "v2 receipt contradicts owner adjudication",
    )
    if require_registry:
        _require(
            registry is not None and repository is not None and owner_login is not None,
            "v2 emitter requires explicit trusted registry and owner context",
        )
        assert registry is not None and repository is not None and owner_login is not None
        try:
            registry_bytes = registry.read_bytes()
        except OSError as error:
            raise KnowledgeLedgerError("v2 trusted registry unavailable") from error
    if registry_bytes is not None:
        try:
            expected = KnowledgeExtractionAuthority.bind_owner_clause_bytes(
                proof,
                registry_bytes,
                repository=repository or proof["repository"],
                owner_login=owner_login or proof["owner_login"],
            )
        except KnowledgeExtractionError as error:
            raise KnowledgeLedgerError(str(error)) from error
        _require(expected is not None and expected == binding, "v2 clause or protected registry digest mismatch")
    return proof


def _pack_manifest(prefix: str, raw: bytes) -> tuple[dict[str, Any], dict[str, bytes]]:
    _require(bool(raw), "v2 attachment is empty")
    chunks = [raw[i : i + _MAX_ATTACHMENT_BYTES] for i in range(0, len(raw), _MAX_ATTACHMENT_BYTES)]
    return (
        {
            "encoding": "utf-8",
            "byte_length": len(raw),
            "sha256": sha256_hex(raw),
            "chunks": [{"byte_length": len(chunk), "sha256": sha256_hex(chunk)} for chunk in chunks],
        },
        {f"{prefix}-{i:06d}.utf8": chunk for i, chunk in enumerate(chunks, 1)},
    )


def apply(
    view: KnowledgeView,
    record: Mapping[str, Any],
    *,
    trust: TrustRoots,
    provenance: ProvenanceCheck,
    attachments: Mapping[str, bytes] | None = None,
) -> None:
    """Verify one record against the verified prefix and fold it in. Any failure is ``STATE_CORRUPT``."""
    verified = _verify_record(view, record, trust=trust, provenance=provenance)
    _apply_verified(view, verified, attachments or {})


def _apply_verified(view: KnowledgeView, record: Mapping[str, Any], attachments: Mapping[str, bytes]) -> None:
    kind = record["kind"]
    evidence = _logical_evidence(record, attachments)
    if "adjudication" in evidence:
        proof = _validate_scoped_receipt(evidence)
        item = view.findings.get(evidence["finding_id"])
        _require(item is not None, "v2 receipt for an unknown finding")
        assert item is not None
        source = item.ingested["provenance"]
        _require(
            source["provider"] == "github-review"
            and source["pull_request_number"] == proof["source_pr"]
            and source["comment_id"] == proof["opening_comment_id"]
            and source["path"] == proof["affected_path"]
            and source["reviewed_base_sha"] == proof["reviewed_base_sha"]
            and source["source_event_head_sha"] == proof["source_event_head_sha"],
            "v2 owner adjudication does not bind authenticated finding provenance",
        )
    _fold(view, kind, evidence)
    if kind in {"knowledge_receipt", "knowledge_receipt_superseded"}:
        view.findings[evidence["finding_id"]].receipt_v2_transport_only = (
            record["schema_version"] == _RECEIPT_RECORD_V2 and "adjudication" not in evidence
        )
    digest = sha256_hex(canonical_json(evidence))
    view.keys[(kind, record["key"])] = digest
    if kind in {"knowledge_receipt", "knowledge_receipt_promoted", "knowledge_receipt_superseded"}:
        view.findings[evidence["finding_id"]].receipt_digest = digest
    view.head_record_digest = record_digest(record)
    view.next_seq += 1


def _fold(view: KnowledgeView, kind: str, evidence: dict[str, Any]) -> None:
    if kind == "verified_e2e_outcome":
        _require(evidence["head_sha"] != evidence["base_sha"], "positive outcome cannot use the base as head")
        _require(evidence["lifecycle_run_attempt"] == 1, "rerun is not authoritative")
        view.verified_e2e_outcomes[record_key(kind, evidence)] = dict(evidence)
        return
    if kind == "finding_ingested":
        provenance = evidence["provenance"]
        if provenance["provider"] == "sonar":
            source_key = provenance.get("source_issue_key")
            _require(isinstance(source_key, str), "Sonar finding lacks source identity")
            derived = int(sha256_hex(canonical_json({"sonar_issue_key": source_key}))[:15], 16) + 10**18
            _require(provenance["comment_id"] == derived, "Sonar source identity mismatch")
        expected = finding_id(view.repository_id, provenance["pull_request_number"], provenance["comment_id"])
        _require(evidence["finding_id"] == expected, "finding id is not derived from its provenance")
        _require(evidence["fingerprint"] == fingerprint(provenance["path"], evidence["claim"]), "fingerprint")
        view.findings[expected] = Finding(dict(evidence))
        return
    if kind == "family_candidate":
        _require(
            evidence["candidate_id"] == candidate_id(evidence["invariant"], evidence["changed_paths"]),
            "candidate id is not derived from its invariant and paths",
        )
        for source in evidence["source_finding_ids"]:
            _require(source in view.findings, "family candidate names an unknown finding")
        view.candidates[evidence["candidate_id"]] = dict(evidence)
        return
    item = view.findings.get(evidence["finding_id"])
    _require(item is not None, f"{kind} for an unknown finding")
    assert item is not None
    if kind == "sonar_material_observed":
        source = item.ingested["provenance"]
        _require(source["provider"] == "sonar" and source["reviewer"] == "sonarqube-cloud", "not a Sonar finding")
        item.sonar_material = True
        return
    if kind == "historical_evidence_assessed":
        source = item.ingested["provenance"]
        _require(
            source["pull_request_number"] == evidence["pull_request_number"]
            and source["comment_id"] == evidence["comment_id"]
            and source["reviewed_head_sha"] == evidence.get("ingested_head_sha", evidence["reviewed_head_sha"]),
            "historical assessment does not bind the ingested review identity",
        )
        _require(evidence["regression_tests"], "historical assessment must name regression tests")
        item.historical_assessment = dict(evidence)
        return
    if kind == "finding_classified":
        outcome, basis = evidence["outcome"], evidence["basis"]
        # One classification per basis is the (finding_id, basis) key plus the insert-only rule above.
        _require((outcome == "matched") == (evidence["family_id"] is not None), "family id iff matched")
        _require(
            (outcome == "candidate-new-family") == (evidence["candidate_id"] is not None),
            "candidate id iff candidate-new-family",
        )
        if basis == "proven":
            _require(outcome in {"matched", "candidate-new-family"}, "only a mapping can be proven")
            _require(bool(evidence["regression_tests"]) and evidence["authorization_id"] is not None, "no proof")
            deterministic = item.classifications.get("deterministic")
            if deterministic is not None and deterministic["outcome"] == "matched":
                _require(evidence["family_id"] == deterministic["family_id"], "proof contradicts the mapping")
            if outcome == "candidate-new-family":
                _require(evidence["candidate_id"] in view.candidates, "proven candidate is not recorded")
        else:
            _require(not evidence["regression_tests"] and evidence["authorization_id"] is None, "not deterministic")
            _require(outcome in {"matched", "ambiguous"}, "a deterministic outcome is a match or ambiguous")
        item.classifications[basis] = dict(evidence)
        return
    if kind == "remediation_requested":
        _require(item.open and item.proven is None, "remediation of a closed finding")
        _require(evidence["attempt"] == len(item.remediations) + 1, "remediation attempt is not the next attempt")
        _require(evidence["attempt"] <= MAX_REMEDIATIONS_PER_FINDING, "per-finding remediation budget exhausted")
        _require(evidence["pull_request_number"] == item.pull_request_number, "remediation targets another PR")
        _require(view.remediations_for_pr(item.pull_request_number) < MAX_REMEDIATIONS_PER_PR, "PR budget exhausted")
        item.remediations.append(dict(evidence))
        return
    if kind == "finding_proven":
        proven = item.classifications.get("proven")
        _require(proven is not None, "a finding is proven only after a proven classification")
        assert proven is not None
        _require(proven["authorization_id"] == evidence["authorization_id"], "proof from another remediation")
        _require(set(evidence["regression_tests"]) == set(proven["regression_tests"]), "proof tests differ")
        item.proven = dict(evidence)
        return
    if kind == "thread_resolved":
        adoption = evidence.get("adoption_receipt_sha256")
        scoped = item.receipt.get("adjudication") if item.receipt is not None else None
        source = scoped.get("source") if isinstance(scoped, Mapping) else None
        if source is not None:
            _require(
                adoption is not None
                and isinstance(source, Mapping)
                and evidence.get("owner_reply_sha256") == source.get("reply_sha256")
                and evidence.get("reviewed_base_sha") == source.get("reviewed_base_sha")
                and evidence.get("reply_comment_id") == source.get("reply_comment_id"),
                "resolution does not bind the exact scoped owner reply and Base",
            )
        else:
            _require(
                "owner_reply_sha256" not in evidence and "reviewed_base_sha" not in evidence,
                "non-scoped resolution cannot claim scoped owner evidence",
            )
        if adoption is None:
            # ADR 0039 L7 governed path: an Issue Agent remediation proved this exact head.
            _require(item.proven is not None, "a thread is resolved only after exact-head proof")
            assert item.proven is not None
            _require(
                evidence["remediated_head_sha"] == item.proven["remediated_head_sha"], "resolution at another head"
            )
        else:
            # Manual-PR adoption: the authority is a signed receipt at this exact head, never an
            # invented finding_proven or PUBLISHED authorization. The digest must name that receipt.
            _require(item.proven is None, "a governed proof cannot also claim manual adoption")
            _require(
                verified_manual_adoption_at_head(
                    view,
                    evidence["finding_id"],
                    exact_head=evidence["remediated_head_sha"],
                    owner_adjudication=source,
                )
                == adoption,
                "resolution does not name the verified exact-head receipt",
            )
        item.resolved = dict(evidence)
        return
    if kind == "recurrence":
        classification = item.classification
        _require(
            item.proven is not None
            and classification is not None
            and classification.get("family_id") == evidence["family_id"],
            "recurrence of an unproven or differently mapped finding",
        )
        view.recurrences.add((evidence["family_id"], evidence["finding_id"]))
        return
    if kind == "knowledge_receipt_promoted":
        receipt = item.receipt
        _require(
            receipt is not None
            and receipt["outcome"] == "pending-adjudication"
            and item.open
            and item.proven is None
            and not item.receipt_v2_transport_only,
            "only an open pending receipt is eligible for promotion",
        )
        _require(
            item.receipt_digest == evidence["pending_receipt_sha256"]
            and view.keys.get(("knowledge_receipt", evidence["finding_id"])) == item.receipt_digest,
            "promotion does not bind the signed pending receipt",
        )
        assert receipt is not None
        item.receipt = {**receipt, "outcome": "matched-family", "family_id": evidence["family_id"]}
        return
    if kind == "knowledge_receipt_superseded":
        previous = item.receipt
        classification = item.classification
        _require(
            previous is not None and item.open and item.proven is None,
            "only an open manual receipt is eligible for supersession",
        )
        _require(
            item.receipt_digest == evidence["previous_receipt_sha256"], "supersession must bind the active receipt"
        )
        assert previous is not None
        _require(
            evidence["correction_commit"] != previous["correction_commit"], "supersession requires a different head"
        )
        _require(evidence["affected_paths"] == [item.path], "supersession must bind the authenticated finding path")
        _require(
            evidence["outcome"] == "matched-family"
            and (previous["family_id"] is None or evidence["family_id"] == previous["family_id"])
            and (
                classification is None
                or (classification["outcome"] == "matched" and classification["family_id"] == evidence["family_id"])
            ),
            "supersession requires a consistent matched family",
        )
        evidence = {
            key: evidence[key]
            for key in _RECEIPT_FIELDS | ({"adjudication": None} if "adjudication" in evidence else {})
        }
    if kind in {"knowledge_receipt", "knowledge_receipt_superseded"}:
        _require(evidence["fingerprint"] == item.ingested["fingerprint"], "receipt fingerprint mismatch")
        _require(bool(evidence["affected_paths"]), "receipt must name at least one affected path")
        _require(bool(evidence["regression_evidence"]), "receipt must name regression evidence")
        _require(
            (evidence["outcome"] == "matched-family") == (evidence["family_id"] is not None),
            "family id iff matched-family",
        )
        item.receipt = dict(evidence)
        return
    raise KnowledgeLedgerError(f"unknown kind {kind}")


def read(store: GitLedgerStore, *, trust: TrustRoots, provenance: ProvenanceCheck) -> tuple[str | None, KnowledgeView]:
    view = KnowledgeView(trust.repository_id)

    def consume(raw: bytes, load_attachments: Callable[[Mapping[str, int]], dict[str, bytes]]) -> None:
        record = _verify_record(view, _decode_record(raw), trust=trust, provenance=provenance)
        _apply_verified(view, record, load_attachments(_attachment_layout(record)))

    head = store.read_knowledge_files(consume)
    return head, view


@dataclass(frozen=True, slots=True)
class Write:
    kind: str
    evidence: Mapping[str, Any]


def append(
    store: GitLedgerStore,
    writes: Iterable[Write],
    *,
    trust: TrustRoots,
    provenance: ProvenanceCheck,
    signing_key: Ed25519PrivateKey,
    recorded_by: Mapping[str, Any],
    recorded_at: str,
    v2_registry: Path | None = None,
    repository: str | None = None,
    owner_login: str | None = None,
) -> tuple[str | None, KnowledgeView, int]:
    """Append each write once (insert-only, idempotent). Returns ``(head, view, records_written)``.

    A write whose ``(kind, key)`` already holds byte-identical evidence is the idempotent replay of an earlier
    (possibly unacknowledged) write and is skipped; different evidence under the same key is refused.
    """

    writes = tuple(writes)
    witness = None
    # Reject the entire unapproved v2 batch before any v1 prefix is appended.
    for write in writes:
        if "adjudication" in write.evidence:
            _require(write.kind in _V2_EVIDENCE, "v2 emitter only supports receipt kinds")
            _validate_scoped_receipt(
                write.evidence,
                registry=v2_registry,
                repository=repository,
                owner_login=owner_login,
                require_registry=True,
            )
    if any("adjudication" in write.evidence for write in writes):
        assert v2_registry is not None
        witness = _registry_witness(v2_registry, str(recorded_by.get("head_sha")))
    head, view = read(store, trust=trust, provenance=provenance)
    written = 0
    for write in writes:
        key = record_key(write.kind, write.evidence)
        digest = sha256_hex(canonical_json(dict(write.evidence)))
        existing = view.keys.get((write.kind, key))
        if existing is not None:
            if existing != digest:
                raise KnowledgeLedgerError(f"{write.kind} {key[:12]} is already recorded with different evidence")
            continue
        wire = dict(write.evidence)
        attachments: dict[str, bytes] = {}
        version = RECORD_SCHEMA_VERSION
        if "adjudication" in wire:
            version = _RECEIPT_RECORD_V2
            wire["invariant"], chunks = _pack_manifest("invariant", wire["invariant"].encode("utf-8"))
            attachments.update(chunks)
            wire["adjudication"], chunks = _pack_manifest("adjudication", canonical_json(wire["adjudication"]))
            attachments.update(chunks)
            assert witness is not None
            wire["registry_witness"], chunks = _pack_manifest("registry", canonical_json(witness))
            attachments.update(chunks)
        record = sign_record(
            {
                "schema_version": version,
                "kind": write.kind,
                "key": key,
                "record_seq": view.next_seq,
                "prev_record_sha256": view.head_record_digest,
                "recorded_at": recorded_at,
                "recorded_by": dict(recorded_by),
                "repository_id": trust.repository_id,
                "evidence": wire,
            },
            signing_key,
            domain=KNOWLEDGE_LEDGER_DOMAIN,
        )
        apply(view, record, trust=trust, provenance=provenance, attachments=attachments)
        head = store.append_files(
            KNOWLEDGE_LEDGER_REF,
            head,
            {"record.json": canonical_json(record), **attachments},
            message=f"knowledge {record['record_seq']} {write.kind}",
            timestamp=recorded_at,
        )
        written += 1
    return head, view, written


# --- ingestion with deterministic classification (L1, L3.1) ------------------------------------------------


FamilyApplicability = Callable[[str, str], bool | None]
"""``(family_id, path) -> True`` (applicable), ``False`` (exists, not applicable), ``None`` (no such family)."""


def ingestion_writes(
    view: KnowledgeView,
    observations: Sequence[Mapping[str, Any]],
    *,
    repository_id: int,
    trusted_reviewers: frozenset[str],
    applicability: FamilyApplicability,
    exact_head: str | None = None,
    pull_request_number: int | None = None,
) -> tuple[list[Write], list[str]]:
    """The fast-path records for a batch of observations, plus the refusal reasons (never silently dropped)."""

    writes: list[Write] = []
    refusals: list[str] = []
    pending: dict[str, str] = {}  # fingerprint -> family, within this batch
    queued: set[str] = set()
    material: set[str] = set()
    for observation in observations:
        if not str(observation.get("event_id", "")).startswith(("review-comment-", "sonar-issue-")):
            continue  # top-level reviews and clean/unavailable sensors are not findings
        try:
            evidence = finding_from_observation(
                observation, repository_id=repository_id, trusted_reviewers=trusted_reviewers
            )
            tag = family_tag(str(observation.get("message", "")))
        except FindingRefused as error:
            refusals.append(f"{observation.get('event_id')}: {error}")
            continue
        identity = evidence["finding_id"]
        if (
            exact_head is not None
            and pull_request_number is not None
            and _sonar_snapshot_row(observation, pull_request_number, exact_head)
            and _sonar_material(observation)
            and (identity not in view.findings or not view.findings[identity].sonar_material)
        ):
            material.add(identity)
        if identity in view.findings or identity in queued:
            continue  # first observation wins; later heads re-observe the same thread (idempotent fast path)
        queued.add(identity)
        writes.append(Write("finding_ingested", evidence))
        # Every author is learned, but an untrusted author's text must never
        # supply deterministic DPM family authority (#586, Codex PR #624).
        if str(evidence["provenance"]["reviewer"]).lower().removesuffix("[bot]") not in {
            name.lower().removesuffix("[bot]") for name in trusted_reviewers
        }:
            continue
        family: str | None = None
        outcome: str | None = None
        if tag is not None:
            applies = applicability(tag, evidence["provenance"]["path"])
            outcome, family = ("matched", tag) if applies else ("ambiguous", None)
        else:
            family = view.matched_family_for(evidence["fingerprint"]) or pending.get(evidence["fingerprint"])
            outcome = "matched" if family is not None else None
        if outcome is None:
            continue
        if family is not None:
            pending[evidence["fingerprint"]] = family
        writes.append(
            Write(
                "finding_classified",
                {
                    "finding_id": identity,
                    "outcome": outcome,
                    "family_id": family,
                    "candidate_id": None,
                    "basis": "deterministic",
                    "regression_tests": [],
                    "authorization_id": None,
                },
            )
        )
    writes.extend(
        Write("sonar_material_observed", {"finding_id": identity, "observed_head_sha": exact_head})
        for identity in sorted(material)
    )
    return writes, refusals


def proven_receipt_writes(view: KnowledgeView, finding_id: str, *, exact_head: str) -> list[Write]:
    """Issue #765: mint knowledge only from already-verified signed Issue Agent proof.

    This does not interpret bot replies as owner dispositions. The trusted ledger's
    finding_proven record is the authority; a missing/mismatched proof fails closed.
    The caller must append this before attempting GitHub thread resolution.
    """
    item = view.findings.get(finding_id)
    if item is None or item.receipt is not None or item.proven is None:
        return []
    proof = item.proven
    classification = item.classifications.get("proven")
    if (
        classification is None
        or proof.get("remediated_head_sha") != exact_head
        or proof.get("authorization_id") != classification.get("authorization_id")
        or set(proof.get("regression_tests", [])) != set(classification.get("regression_tests", []))
    ):
        return []
    tests = sorted(set(str(t) for t in proof["regression_tests"]))
    invariant = f"Exact-head governed remediation of finding {finding_id}"
    path = item.path
    if receipt_schema_problems(
        correction_commit=exact_head,
        invariant=invariant,
        affected_path=path,
        regression_evidence=tests,
    ):
        return []
    family = classification.get("family_id") if classification.get("outcome") == "matched" else None
    return [
        Write(
            "knowledge_receipt",
            {
                "finding_id": finding_id,
                "fingerprint": item.ingested["fingerprint"],
                "invariant": invariant,
                "affected_paths": [path],
                "correction_commit": exact_head,
                "regression_evidence": tests,
                "outcome": "matched-family" if family else "pending-adjudication",
                "family_id": family,
            },
        )
    ]


def verified_receipt_at_head(view: KnowledgeView, finding_id: str, *, exact_head: str) -> bool:
    """Fail-closed resolution barrier: read back the persisted canonical receipt.

    A proposed write, a resolved GitHub thread or a green preflight alone is not
    a receipt. Reusing the signed exact-head proof never dispatches CI again.
    """
    item = view.findings.get(finding_id)
    if item is None or item.receipt is None or item.proven is None or item.receipt_v2_transport_only:
        return False
    receipt = item.receipt
    proof = item.proven
    return (
        proof.get("remediated_head_sha") == exact_head
        and receipt.get("correction_commit") == exact_head
        and receipt.get("finding_id") == finding_id
        and receipt.get("fingerprint") == item.ingested.get("fingerprint")
        and bool(proof.get("regression_tests"))
        and set(receipt.get("regression_evidence", [])) == set(proof.get("regression_tests", []))
    )


def verified_manual_adoption_at_head(
    view: KnowledgeView, finding_id: str, *, exact_head: str, owner_adjudication: Mapping[str, Any] | None = None
) -> str | None:
    """The signed receipt digest that admits a manually created PR to L7 resolution, or ``None``.

    This is the fail-closed counterpart of :func:`verified_receipt_at_head`: governed remediations carry
    ``finding_proven`` and an authorization; manual PRs have neither. The only admissible authority is a
    signed, matched-family ``knowledge_receipt`` whose correction commit is exactly this head, whose
    fingerprint matches the authenticated finding and whose regression evidence is non-empty. It never
    grants proof to a pending, stale, foreign or unclassified finding.
    """

    item = view.findings.get(finding_id)
    if (
        item is None
        or item.proven is not None
        or item.resolved is not None
        or item.receipt is None
        or item.receipt_v2_transport_only
    ):
        return None
    receipt = item.receipt
    scoped = receipt.get("adjudication")
    if scoped is not None and (owner_adjudication is None or scoped.get("source") != owner_adjudication):
        return None
    if (
        receipt.get("correction_commit") != exact_head
        or receipt.get("outcome") != "matched-family"
        or not receipt.get("family_id")
        or not receipt.get("regression_evidence")
        or receipt.get("fingerprint") != item.ingested.get("fingerprint")
    ):
        return None
    return item.receipt_digest


def proven_receipts_for_head(view: KnowledgeView, exact_head: str, *, planned: Sequence[Write] = ()) -> list[Write]:
    """Ingest already-signed Issue Agent proof via the existing knowledge writer.

    Never promote an ordinary resolved review thread into proof. The exact-head
    and signed classification checks remain inside proven_receipt_writes().
    """
    queued = {write.evidence["finding_id"] for write in planned if write.kind == "knowledge_receipt"}
    receipts: list[Write] = []
    for finding_id, finding in view.findings.items():
        if finding_id in queued or finding.receipt is not None or finding.proven is None:
            continue
        if finding.proven.get("remediated_head_sha") != exact_head:
            continue
        for receipt in proven_receipt_writes(view, finding_id, exact_head=exact_head):
            receipts.append(receipt)
            queued.add(finding_id)
    return receipts


# --- fast-path Knowledge Receipt (ADR 0039 L11, Issue #527) ----------------------------------------------


def receipt_writes(
    view: KnowledgeView,
    observations: Sequence[Mapping[str, Any]],
    *,
    repository_id: int,
    trusted_reviewers: frozenset[str],
    applicability: FamilyApplicability,
    exact_head: str | None = None,
    scoped_registry: Path | None = None,
    policy_registry: Path | None = None,
    repository: str | None = None,
    owner_login: str | None = None,
) -> tuple[list[Write], list[str]]:
    """The fast-path Knowledge Receipt for a batch of observations.

    Independent of ``ingestion_writes``: the mandatory lifecycle writes a receipt *before* a
    thread is resolved, so a finding already ingested on an earlier pass (before the owner's
    disposition reply existed) must still become receipt-eligible on a later pass. Deterministic,
    bounded and repository-local: every field comes from the observation an authenticated owner
    reply already carried, never from an external provider or a history scan.
    """

    # The two pure planners share an input view before append. Consult the real
    # ingestion plan rather than guessing from a literal family tag: ingestion
    # also inherits fingerprint matches, while tags from non-authority reviewers
    # are captured without being allowed to classify a finding.
    ingestion_plan, _ = ingestion_writes(
        view,
        observations,
        repository_id=repository_id,
        trusted_reviewers=trusted_reviewers,
        applicability=applicability,
    )
    try:
        protected = policy_registry or scoped_registry
        scoped_families = (
            KnowledgeExtractionAuthority(protected).scoped_families() if protected is not None else frozenset()
        )
    except KnowledgeExtractionError as error:
        raise KnowledgeLedgerError(f"receipt registry policy unavailable: {error}") from error
    planned_classifications = {
        item.evidence["finding_id"]: item.evidence for item in ingestion_plan if item.kind == "finding_classified"
    }
    writes: list[Write] = []
    refusals: list[str] = []
    queued: set[str] = set()
    for observation in observations:
        if not observation.get("receipt_eligible"):
            continue
        if not str(observation.get("event_id", "")).startswith(("review-comment-", "sonar-issue-")):
            continue
        try:
            evidence = finding_from_observation(
                observation, repository_id=repository_id, trusted_reviewers=trusted_reviewers
            )
        except FindingRefused as error:
            refusals.append(f"{observation.get('event_id')}: {error}")
            continue
        identity = evidence["finding_id"]
        existing = view.findings.get(identity)
        if existing is not None and evidence["fingerprint"] != existing.ingested["fingerprint"]:
            refusals.append(f"{observation.get('event_id')}: receipt fingerprint does not match the ingested finding")
            continue
        if identity in queued:
            continue
        if observation.get("receipt_family_id") in scoped_families and "owner_adjudication" not in observation:
            refusals.append(
                f"{observation.get('event_id')}: scoped family requires authenticated v2 owner adjudication"
            )
            continue
        adjudication = None
        if "owner_adjudication" in observation:
            if scoped_registry is None or repository is None or owner_login is None:
                refusals.append(f"{observation.get('event_id')}: v2 scoped registry and owner context required")
                continue
            try:
                proof = validate_owner_adjudication(
                    observation["owner_adjudication"], repository=repository, owner_login=owner_login
                )
                binding = KnowledgeExtractionAuthority(scoped_registry).bind_owner_clause(
                    proof, repository=repository, owner_login=owner_login
                )
                _require(
                    binding is not None
                    and observation["event_id"] == f"review-comment-{proof['opening_comment_id']}"
                    and observation["source_pr"] == proof["source_pr"]
                    and observation["reviewed_head_sha"] == proof["reviewed_head_sha"] == exact_head
                    and observation["reviewed_base_sha"] == proof["reviewed_base_sha"]
                    and observation["source_event_head_sha"] == proof["source_event_head_sha"]
                    and observation["receipt_invariant"] == proof["invariant"]
                    and observation["receipt_fix_reference"] == proof["correction_commit"]
                    and observation["receipt_affected_path"] == proof["affected_path"] == evidence["provenance"]["path"]
                    and observation["receipt_regression_evidence"] == proof["regression_evidence"]
                    and observation["receipt_family_id"] == proof["family_id"],
                    "scoped receipt evidence or exact protected clause mismatch",
                )
                adjudication = {"source": proof, "scoped_clause": binding}
            except (KnowledgeExtractionError, KnowledgeLedgerError) as error:
                refusals.append(f"{observation.get('event_id')}: {error}")
                continue
        # Last line of defense (ADR 0039 L11, Issue #527): re-validate against the exact schema a
        # write must satisfy before building one. The collector's own eligibility gate already
        # applies this same check, so this is normally a no-op; it exists so a malformed-but-marked-
        # eligible observation from any caller can never reach append() already known to be
        # schema-invalid and abort the rest of this batch's otherwise-valid ingestion.
        schema_problems = receipt_schema_problems(
            correction_commit=str(observation["receipt_fix_reference"]),
            invariant=str(observation["receipt_invariant"]),
            affected_path=str(observation["receipt_affected_path"]),
            regression_evidence=[str(item) for item in observation["receipt_regression_evidence"]],
            v2=adjudication is not None,
        )
        if schema_problems:
            refusals.append(
                f"{observation.get('event_id')}: receipt evidence fails schema: {', '.join(schema_problems)}"
            )
            continue
        queued.add(identity)
        family = observation.get("receipt_family_id")
        applies = applicability(family, evidence["provenance"]["path"]) if family else None
        outcome, family_id = (
            ("matched-family", family)
            if (family is not None and applies)
            else (
                "pending-adjudication",
                None,
            )
        )
        receipt = {
            "finding_id": identity,
            "fingerprint": evidence["fingerprint"],
            "invariant": observation["receipt_invariant"],
            "affected_paths": [observation["receipt_affected_path"]],
            "correction_commit": observation["receipt_fix_reference"],
            "regression_evidence": list(observation["receipt_regression_evidence"]),
            "outcome": outcome,
            "family_id": family_id,
        }
        if adjudication is not None:
            if outcome != "matched-family":
                refusals.append(f"{observation.get('event_id')}: scoped family does not apply")
                continue
            receipt["adjudication"] = adjudication
        if existing is not None and existing.receipt is not None:
            previous_digest = existing.receipt_digest
            classification = existing.classification or planned_classifications.get(identity)
            if (
                outcome != "matched-family"
                or receipt["correction_commit"] != exact_head
                or receipt["affected_paths"] != [existing.ingested["provenance"]["path"]]
                or (
                    classification is not None
                    and (classification["outcome"] != "matched" or classification["family_id"] != family_id)
                )
                or not existing.open
                or existing.proven is not None
                or not previous_digest
                or (existing.receipt["family_id"] is not None and existing.receipt["family_id"] != family_id)
            ):
                continue
            if existing.receipt["correction_commit"] != exact_head:
                writes.append(
                    Write("knowledge_receipt_superseded", {**receipt, "previous_receipt_sha256": previous_digest})
                )
            elif existing.receipt == {**receipt, "outcome": "pending-adjudication", "family_id": None}:
                writes.append(
                    Write(
                        "knowledge_receipt_promoted",
                        {"finding_id": identity, "pending_receipt_sha256": previous_digest, "family_id": family_id},
                    )
                )
            else:
                continue
        else:
            writes.append(Write("knowledge_receipt", receipt))
        # Issue #586 (requirement 3: "feed prevention into canonical DPM/SPM agent context"):
        # a family link an owner names only in the disposition reply -- the realistic case, since
        # the reviewer bot's own comment rarely knows the family -- was previously invisible to
        # classification/DPM-overlay family enrichment entirely; ingestion_writes only ever reads
        # a tag from the *original* finding comment. Mint the same finding_classified record the
        # tag-in-message path already would, so the matched family reaches DPM/SPM the same way.
        # Existing and planned deterministic classifications have precedence. Merely
        # seeing a tag is insufficient: only the ingestion planner knows whether
        # that source has classification authority or inherits another fingerprint.
        if (
            outcome == "matched-family"
            and family_id is not None
            and (existing is None or existing.classifications.get("deterministic") is None)
            and identity not in planned_classifications
        ):
            writes.append(
                Write(
                    "finding_classified",
                    {
                        "finding_id": identity,
                        "outcome": "matched",
                        "family_id": family_id,
                        "candidate_id": None,
                        "basis": "deterministic",
                        "regression_tests": [],
                        "authorization_id": None,
                    },
                )
            )
    return writes, refusals


def receipt_obligations(
    observations: Sequence[Mapping[str, Any]],
    *,
    repository_id: int,
    trusted_reviewers: frozenset[str],
) -> tuple[list[str], int]:
    """The finding ids that entered the receipt-required lifecycle (ADR 0039 L11, Issue #527).

    A resolved thread plus a confirmed owner disposition creates the obligation, independent of
    whether a receipt yet exists for it -- this is the fact a Knowledge Receipt status verdict is
    computed from, never an independent judgment of its own.

    Returns ``(resolvable finding ids, unresolvable count)``. An observation the collector already
    marked as an obligation can still be refused by ``finding_from_observation`` (malformed path or
    provenance); that refusal must never be read as "no obligation here" -- a confirmed, resolved
    finding whose identity cannot even be derived is, if anything, *more* suspect than one that
    resolves cleanly, so it is counted separately and the caller must treat it as permanently
    unsatisfiable, never as an absence.
    """

    identities: list[str] = []
    unresolvable = 0
    for observation in observations:
        if not observation.get("obligation"):
            continue
        if not str(observation.get("event_id", "")).startswith(("review-comment-", "sonar-issue-")):
            continue
        try:
            evidence = finding_from_observation(
                observation, repository_id=repository_id, trusted_reviewers=trusted_reviewers
            )
        except FindingRefused:
            unresolvable += 1
            continue
        identities.append(evidence["finding_id"])
    return identities, unresolvable


SONAR_MATERIAL_BLOCK_PREFIX = "Sonar material findings unresolved:"


# Distinct from legacy count-only checks, which cannot identify past findings.
SIGNED_SONAR_BLOCK_PREFIX = "Signed Sonar material findings unresolved:"


def _sonar_snapshot_row(observation: Mapping[str, Any], pr: int | None, head: str | None) -> bool:
    return (
        observation.get("source") == observation.get("provider") == "sonar"
        and observation.get("reviewer") == "sonarqube-cloud"
        and observation.get("availability") == "available"
        and (pr is None or observation.get("source_pr") == pr)
        and (head is None or observation.get("reviewed_head_sha") == head)
    )


def _sonar_material(observation: Mapping[str, Any]) -> bool:
    categories = observation.get("sonar_material_categories")
    return isinstance(categories, list) and any(value in ("security", "correctness") for value in categories)


def receipt_verdict(
    view: KnowledgeView,
    observations: Sequence[Mapping[str, Any]],
    *,
    repository_id: int,
    trusted_reviewers: frozenset[str],
    exact_head: str | None = None,
    pull_request_number: int | None = None,
) -> tuple[str, str]:
    """The Knowledge Receipt transport verdict for one PR's observations (ADR 0039 L11, Issue #527).

    A commit status built from this verdict is only a transport of this canonical result, never an
    independent proof authority: every finding id is read back from the signed, already-applied
    ledger view, never invented. Legacy PRs and PRs with no verified applicable obligation are
    ``success`` by construction -- there is nothing to retroactively block.
    """

    obligated, unresolvable = receipt_obligations(
        observations, repository_id=repository_id, trusted_reviewers=trusted_reviewers
    )
    missing = [
        fid
        for fid in obligated
        if (item := view.findings.get(fid)) is None or item.receipt is None or item.receipt_v2_transport_only
    ]
    seen_scoped: set[str] = set()
    for observation in observations:
        if not observation.get("obligation"):
            continue
        try:
            found = finding_from_observation(
                observation, repository_id=repository_id, trusted_reviewers=trusted_reviewers
            )
            identity = found["finding_id"]
            item = view.findings.get(identity)
            receipt = item.receipt if item is not None else None
            scoped = receipt.get("adjudication") if receipt is not None else None
            if ("owner_adjudication" in observation or scoped is not None) and (
                observation.get("owner_adjudication") is None
                or scoped is None
                or scoped.get("source") != observation.get("owner_adjudication")
                or (exact_head is not None and receipt is not None and receipt.get("correction_commit") != exact_head)
            ):
                if identity not in missing:
                    missing.append(identity)
            elif scoped is not None:
                seen_scoped.add(identity)
        except FindingRefused:
            if "owner_adjudication" in observation:
                return "failure", "scoped owner obligation identity unavailable"
    for identity, item in view.findings.items():
        if (
            item.receipt is not None
            and item.receipt.get("adjudication") is not None
            and (pull_request_number is None or item.pull_request_number == pull_request_number)
            and identity not in seen_scoped
            and identity not in missing
        ):
            missing.append(identity)
    incomplete = sum(
        1
        for observation in observations
        if observation.get("source") == "github-review"
        and str(observation.get("event_id", "")).startswith("review-comment-")
        and observation.get("adoption_input_incomplete") is True
    )
    if incomplete:
        return "failure", f"{incomplete} owner disposition(s) incomplete for exact-head receipt"
    if unresolvable:
        return (
            "failure",
            f"{unresolvable} confirmed obligation(s) could not be identified from malformed evidence",
        )
    # Project obligations from the authenticated ledger, not the latest list.
    known = {
        identity
        for identity, item in view.findings.items()
        if getattr(item, "sonar_material", False)
        and (pull_request_number is None or item.pull_request_number == pull_request_number)
    }
    relevant = set(known)
    snapshot: dict[str, list[tuple[str, str]]] = {}
    incomplete_sonar = any(
        observation.get("source") == "sonar" and observation.get("availability") != "available"
        for observation in observations
    )
    for observation in observations:
        if not _sonar_snapshot_row(observation, pull_request_number, exact_head):
            continue
        if not str(observation.get("event_id", "")).startswith("sonar-issue-"):
            continue
        try:
            observed = finding_from_observation(
                observation, repository_id=repository_id, trusted_reviewers=trusted_reviewers
            )
        except FindingRefused:
            if _sonar_material(observation):
                return "failure", f"{SONAR_MATERIAL_BLOCK_PREFIX} identity unavailable"
            incomplete_sonar = True
            continue
        finding = observed["finding_id"]
        if _sonar_material(observation):
            relevant.add(finding)
        snapshot.setdefault(finding, []).append(
            (str(observation.get("sonar_provider_status")), observed["provenance"]["reviewed_head_sha"])
        )
    sonar_pending = set()
    for finding in relevant:
        rows = snapshot.get(finding, [])
        if (
            incomplete_sonar
            or len(rows) != 1
            or rows[0][0] != "FIXED"
            or not verified_receipt_at_head(view, finding, exact_head=rows[0][1])
        ):
            sonar_pending.add(finding)
    if sonar_pending:
        prefix = SIGNED_SONAR_BLOCK_PREFIX if sonar_pending <= known else SONAR_MATERIAL_BLOCK_PREFIX
        return "failure", f"{prefix} {len(sonar_pending)}"
    if not missing:
        detail = (
            "no verified applicable receipt obligation" if not obligated else f"{len(obligated)} receipt(s) verified"
        )
        return "success", detail
    return "failure", f"{len(missing)} of {len(obligated)} confirmed finding(s) missing a Knowledge Receipt"


def review_thread_fingerprint(thread_resolutions: Mapping[int, bool]) -> str:
    """A short, deterministic fingerprint of exactly which review threads are resolved right now
    (ADR 0039 L11 hardening, Copilot F1/F3, PR #737; Issue #586).

    Bound into the published Knowledge Receipt verdict so a consumer that independently re-reads
    this same live, authenticated fact -- never comment content, never a classification -- can
    detect that the review-thread landscape has moved since the verdict was derived, without
    becoming a second obligation authority itself: this hashes only the ``(opening comment id,
    isResolved)`` pairs both the collector and the consumer already read for their own existing
    purposes, nothing the status or the ledger invents.
    """

    canon = {str(comment_id): bool(resolved) for comment_id, resolved in thread_resolutions.items()}
    return sha256_hex(canonical_json(canon))[:16]


# --- DPM overlay (L2) -------------------------------------------------------------------------------------


def overlay_families(view: KnowledgeView) -> list[dict[str, Any]]:
    """Registry-shaped prevention entries for DPM: proven family candidates and every open finding."""

    entries: list[dict[str, Any]] = []
    for identity, candidate in sorted(view.candidates.items()):
        entries.append(
            {
                "id": f"KC-{identity[:12]}",
                "title": candidate["title"],
                "invariant": candidate["invariant"],
                "lifecycle": "recorded",
                "applicability": {"changed_paths": list(candidate["changed_paths"])},
                "prevention": {"boundary": "review"},
            }
        )
    for identity, item in sorted(view.findings.items()):
        classification = item.classification
        mapped = classification.get("family_id") if classification else None
        # Closed findings are not discarded from prevention: only an exact-head
        # proven, resolved and classified fix can become durable guidance.
        durable = (
            item.resolved is not None
            and item.proven is not None
            and (classification is not None and classification.get("basis") == "proven")
        )
        if not item.open and not durable:
            continue
        entries.append(
            {
                "id": f"KF-{identity[:12]}",
                "title": f"{'verified-prevention' if durable else 'open-reviewer-finding'}-pr-{item.pull_request_number}",
                "invariant": f"{'Verified regression prevention' if durable else 'Unresolved reviewer finding'} on {item.path}"
                + (f" (family {mapped})" if mapped else "")
                + f": {item.ingested['claim']}",
                "lifecycle": "recorded",
                "applicability": {"changed_paths": [item.path]},
                "prevention": {"boundary": "review"},
            }
        )
    return entries


__all__ = [
    "KNOWLEDGE_LEDGER_DOMAIN",
    "KNOWLEDGE_LEDGER_REF",
    "MAX_REMEDIATIONS_PER_FINDING",
    "MAX_REMEDIATIONS_PER_PR",
    "Finding",
    "FindingRefused",
    "KnowledgeLedgerError",
    "KnowledgeView",
    "Write",
    "append",
    "candidate_id",
    "family_tag",
    "finding_from_observation",
    "finding_id",
    "fingerprint",
    "ingestion_writes",
    "normalized_claim",
    "overlay_families",
    "read",
    "receipt_obligations",
    "receipt_schema_problems",
    "receipt_verdict",
    "receipt_writes",
    "record_key",
    "review_thread_fingerprint",
]
