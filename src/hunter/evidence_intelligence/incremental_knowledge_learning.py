"""Deterministic exact-head learning ledger for engineering finding observations."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import replace
from pathlib import Path
from typing import Any

from hunter.automation.issue_agent_knowledge import receipt_schema_problems
from hunter.evidence_intelligence.knowledge_event_ingestion import EVENT_SCHEMA_VERSION, SOURCE_MAP, ingest_event
from hunter.evidence_intelligence.knowledge_extraction_authority import (
    KnowledgeExtractionAuthority,
    KnowledgeExtractionError,
    proposal_payload,
    validate_owner_adjudication,
)

LEDGER_SCHEMA = "hunter-learning-ledger-v1"
_ALLOWED = {
    "source",
    "provider",
    "event_id",
    "source_pr",
    "reviewed_head_sha",
    "reviewed_base_sha",
    "source_event_head_sha",
    "reviewer",
    "path",
    "line",
    "message",
    "availability",
    "classification",
    "invariant",
    "affected_paths",
    "fix_reference",
    "regression_evidence",
    "claimed_family_id",
}

# Current inline GitHub review observations carry the receipt transport metadata.
# The historical/top-level/Sonar form has none. A partial profile is not a
# version conversion and must never be treated as a legacy observation.
_RECEIPT_METADATA = {
    "obligation",
    "receipt_eligible",
    "adoption_input_incomplete",
    "receipt_invariant",
    "receipt_fix_reference",
    "receipt_affected_path",
    "receipt_regression_evidence",
    "receipt_family_id",
}


class LearningLedgerError(ValueError):
    """Raised when observations cannot be bound safely to the requested exact head."""


def _digest(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    ).hexdigest()


def _validate_observation(raw: Any, pr: int, head: str, base: str) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise LearningLedgerError("learning observation must be an object")
    unknown = sorted(set(raw) - _ALLOWED - _RECEIPT_METADATA - {"owner_adjudication"})
    if unknown:
        raise LearningLedgerError(f"learning observation has unknown fields: {', '.join(unknown)}")
    source = raw.get("source")
    if source not in SOURCE_MAP or raw.get("provider") != source:
        raise LearningLedgerError("learning observation source/provider is unsupported")
    if raw.get("source_pr") != pr:
        raise LearningLedgerError("learning observation PR does not match ledger PR")
    if raw.get("reviewed_head_sha") != head:
        raise LearningLedgerError("learning observation does not match exact head")
    if raw.get("reviewed_base_sha") != base:
        raise LearningLedgerError("learning observation does not match exact base")
    source_event_head = raw.get("source_event_head_sha")
    if source_event_head is not None and (
        type(source_event_head) is not str or re.fullmatch(r"[0-9a-f]{40}", source_event_head) is None
    ):
        raise LearningLedgerError("learning observation source_event_head_sha is invalid")
    if raw.get("availability") not in {"available", "unavailable"}:
        raise LearningLedgerError("learning observation availability is invalid")
    for field in ("event_id", "reviewer", "message"):
        if type(raw.get(field)) is not str or not raw[field].strip():
            raise LearningLedgerError(f"learning observation {field} is required")
    line = raw.get("line")
    if line is not None and (type(line) is not int or line <= 0):
        raise LearningLedgerError("learning observation line must be a positive integer")
    present = set(raw) & _RECEIPT_METADATA
    if present:
        if (
            present != _RECEIPT_METADATA
            or source != "github-review"
            or not raw["event_id"].startswith("review-comment-")
        ):
            raise LearningLedgerError("learning observation receipt profile is incomplete or unsupported")
        _validate_receipt_metadata(raw)
    if "owner_adjudication" in raw:
        if raw["owner_adjudication"] is None:
            if (
                present != _RECEIPT_METADATA
                or raw["receipt_eligible"]
                or raw.get("classification") is not None
                or not (raw["obligation"] or raw["adoption_input_incomplete"])
            ):
                raise LearningLedgerError("incomplete scoped adjudication cannot satisfy receipt eligibility")
            return dict(raw)
        try:
            proof = validate_owner_adjudication(raw["owner_adjudication"])
            if (
                present != _RECEIPT_METADATA
                or not raw["receipt_eligible"]
                or raw["event_id"] != f"review-comment-{proof['opening_comment_id']}"
                or raw["source_pr"] != proof["source_pr"]
                or raw["reviewed_head_sha"] != proof["reviewed_head_sha"]
                or raw["reviewed_base_sha"] != proof["reviewed_base_sha"]
                or raw["source_event_head_sha"] != proof["source_event_head_sha"]
                or raw["receipt_invariant"] != proof["invariant"]
                or raw["receipt_fix_reference"] != proof["correction_commit"]
                or raw["receipt_affected_path"] != proof["affected_path"]
                or raw["receipt_family_id"] != proof["family_id"]
                or raw["receipt_regression_evidence"] != proof["regression_evidence"]
            ):
                raise KnowledgeExtractionError("owner adjudication contradicts observation identity")
        except KnowledgeExtractionError as error:
            raise LearningLedgerError(str(error)) from error
    return dict(raw)


def _validate_receipt_metadata(raw: dict[str, Any]) -> None:
    """Validate transport metadata, never use it to create a learning event."""
    if any(type(raw[k]) is not bool for k in ("obligation", "receipt_eligible", "adoption_input_incomplete")):
        raise LearningLedgerError("learning observation receipt flags must be booleans")
    if raw["availability"] != "available" or (raw.get("classification") == "confirmed" and not raw["obligation"]):
        raise LearningLedgerError("learning observation receipt lifecycle contradicts its disposition")
    if raw["obligation"] and raw["adoption_input_incomplete"]:
        raise LearningLedgerError("learning observation receipt lifecycle flags conflict")
    string_fields = ("receipt_invariant", "receipt_fix_reference", "receipt_affected_path", "receipt_family_id")
    if any(raw[k] is not None and type(raw[k]) is not str for k in string_fields):
        raise LearningLedgerError("learning observation receipt metadata has invalid types")
    evidence = raw["receipt_regression_evidence"]
    if not isinstance(evidence, list) or any(type(item) is not str for item in evidence):
        raise LearningLedgerError("learning observation receipt regression evidence is invalid")
    if not raw["receipt_eligible"]:
        if any(raw[k] is not None for k in string_fields) or evidence:
            raise LearningLedgerError("ineligible learning observation carries receipt evidence")
        return
    family = raw["receipt_family_id"]
    if family is not None and re.fullmatch(r"DFF-[0-9]+", family) is None:
        raise LearningLedgerError("learning observation receipt family is invalid")
    if (
        any(raw[k] is None for k in string_fields[:-1])
        or raw["receipt_affected_path"] != raw.get("path")
        or (
            receipt_schema_problems(
                correction_commit=raw["receipt_fix_reference"],
                invariant=raw["receipt_invariant"],
                affected_path=raw["receipt_affected_path"],
                regression_evidence=evidence,
                v2="owner_adjudication" in raw,
            )
        )
    ):
        raise LearningLedgerError("learning observation receipt metadata fails schema")
    # Stale/unfinished owner dispositions can be emitted as diagnostics. They
    # remain only raw evidence, never authority to classify or mint a receipt.
    if raw.get("classification") == "confirmed" and (
        not raw["obligation"]
        or raw.get("invariant") != raw["receipt_invariant"]
        or raw.get("fix_reference") != raw["receipt_fix_reference"]
        or raw.get("claimed_family_id") != family
        or raw.get("regression_evidence") != evidence
        or raw.get("affected_paths") != [raw["receipt_affected_path"]]
    ):
        raise LearningLedgerError("learning observation receipt contradicts confirmed disposition")


def _event_from_observation(raw: dict[str, Any]) -> dict[str, Any] | None:
    classification = raw.get("classification")
    if classification is None:
        return None
    supported = {"confirmed", "false-positive", "style", "obsolete", "infrastructure", "provider-unavailable"}
    if classification not in supported:
        raise LearningLedgerError("learning observation classification is invalid")
    if raw["availability"] == "unavailable":
        classification = "provider-unavailable"
    affected = raw.get("affected_paths") or ([raw["path"]] if raw.get("path") else [])
    return {
        "schema_version": EVENT_SCHEMA_VERSION,
        "provider": raw["provider"],
        "event_id": raw["event_id"],
        "source_pr": raw["source_pr"],
        "reviewed_head_sha": raw["reviewed_head_sha"],
        "reviewed_base_sha": raw["reviewed_base_sha"],
        "reviewer": raw["reviewer"],
        "classification": classification,
        "invariant": raw.get("invariant") or "",
        "affected_paths": affected,
        "fix_reference": raw.get("fix_reference") or "",
        "regression_evidence": raw.get("regression_evidence") or [],
        "claimed_family_id": raw.get("claimed_family_id"),
    }


def build_learning_ledger(
    pr: int, head: str, base: str, observations: list[dict[str, Any]], registry: Path
) -> dict[str, Any]:
    if type(pr) is not int or pr <= 0:
        raise LearningLedgerError("ledger PR must be positive")
    if re.fullmatch(r"[0-9a-f]{40}", head) is None or re.fullmatch(r"[0-9a-f]{40}", base) is None:
        raise LearningLedgerError("ledger head/base must be exact lowercase hexadecimal SHA")
    normalized = [_validate_observation(item, pr, head, base) for item in observations]
    identities: dict[tuple[str, str], str] = {}
    unique = {}
    for item in normalized:
        digest = _digest(item)
        identity = (str(item["provider"]), str(item["event_id"]))
        previous = identities.get(identity)
        if previous is not None and previous != digest:
            raise LearningLedgerError("provider event identity is bound to conflicting evidence")
        identities[identity] = digest
        unique[digest] = item
    items: list[dict[str, Any]] = []
    availability: dict[str, str] = {}
    authority = KnowledgeExtractionAuthority(registry)
    for digest, raw in sorted(unique.items()):
        source = str(raw["source"])
        state = "insufficient-evidence"
        proposal_dict = None
        availability[source] = (
            "available"
            if raw["availability"] == "available" or availability.get(source) == "available"
            else "unavailable"
        )
        event = _event_from_observation(raw)
        if event is not None:
            try:
                finding = ingest_event(source, event)
                if "owner_adjudication" in raw:
                    proof = raw["owner_adjudication"]
                    identity = (
                        finding.finding_id.split("@", 1)[0]
                        + "@"
                        + _digest({"legacy_finding_id": finding.finding_id, "owner_adjudication": proof})
                    )
                    finding = replace(finding, finding_id=identity, owner_adjudication=proof)
                proposal = authority.extract(finding)
            except (ValueError, TypeError):
                state = "insufficient-evidence"
            else:
                state = proposal.outcome
                proposal_dict = proposal_payload(proposal)
        items.append({"observation_id": digest, "state": state, "observation": raw, "proposal": proposal_dict})
    body = {
        "schema_version": LEDGER_SCHEMA,
        "source_pr": pr,
        "reviewed_head_sha": head,
        "reviewed_base_sha": base,
        "source_availability": dict(sorted(availability.items())),
        "items": items,
    }
    body["ledger_digest"] = _digest(body)
    return body


HISTORICAL_BACKFILL_PATH = Path("docs/HISTORICAL_DEFECT_BACKFILL.json")


def historical_events(head: str, base: str) -> list[dict[str, Any]]:
    raw = json.loads(HISTORICAL_BACKFILL_PATH.read_text(encoding="utf-8"))
    records = raw.get("records")
    if not isinstance(records, list):
        raise LearningLedgerError("historical backfill records must be a list")
    events: list[dict[str, Any]] = []
    for record in records:
        if not isinstance(record, dict):
            raise LearningLedgerError("historical record must be an object")
        confirmed = record.get("classification") == "confirmed"
        dff = record.get("dff_id")
        events.append(
            {
                "source": "github-review",
                "provider": "github-review",
                "event_id": str(record.get("id")),
                "source_pr": record.get("source_pr"),
                "reviewed_head_sha": head,
                "reviewed_base_sha": base,
                "reviewer": str(record.get("reviewer") or "historical-review"),
                "path": None,
                "line": None,
                "message": str(record.get("original_defect") or record.get("source_reference") or "historical finding"),
                "availability": "available",
                "classification": "confirmed" if confirmed else "false-positive",
                "invariant": _historical_invariant(dff) if confirmed else "",
                "affected_paths": _historical_paths(dff) if confirmed else [],
                "fix_reference": str(record.get("fix_reference") or ""),
                "regression_evidence": (
                    [record["regression_test_reference"]]
                    if confirmed and record.get("regression_test_reference")
                    else []
                ),
                "claimed_family_id": dff if confirmed and isinstance(dff, str) and dff.startswith("DFF-") else None,
            }
        )
    return events


def _registry_family(dff: Any) -> dict[str, Any] | None:
    if not isinstance(dff, str):
        return None
    registry = json.loads(Path("docs/DEFECT_REGISTRY.json").read_text(encoding="utf-8"))
    return next((f for f in registry["families"] if f["id"] == dff), None)


def _historical_invariant(dff: Any) -> str:
    family = _registry_family(dff)
    return str(family["invariant"]) if family else ""


def _historical_paths(dff: Any) -> list[str]:
    family = _registry_family(dff)
    if not family:
        return []
    paths = []
    for selector in family["applicability"]["changed_paths"]:
        # KnowledgeFinding requires a canonical repository-relative path, while
        # registry applicability may intentionally use a directory selector.
        paths.append(selector.rstrip("/") + "/__historical_evidence__" if selector.endswith("/") else selector)
    return paths
