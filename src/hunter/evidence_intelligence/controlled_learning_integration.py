"""Controlled, replay-bound integration of an exact-head learning ledger."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any

from hunter.automation import issue_agent_knowledge as knowledge
from hunter.evidence_intelligence.canonical_knowledge_integration import (
    CanonicalIntegrationAuthority,
    scoped_receipt_binding,
)
from hunter.evidence_intelligence.incremental_knowledge_learning import LEDGER_SCHEMA, build_learning_ledger
from hunter.evidence_intelligence.knowledge_extraction_authority import (
    SCHEMA_VERSION,
    KnowledgeExtractionAuthority,
    KnowledgeExtractionProposal,
    finding_from_dict,
)

_ALLOWED_STATES = {"existing-family", "candidate-new-family", "excluded", "ambiguous", "insufficient-evidence"}


REPO_ROOT = Path(__file__).resolve().parents[3]
CANONICAL_DEFECT_REGISTRY = REPO_ROOT / "docs" / "DEFECT_REGISTRY.json"
CANONICAL_LEARNING_LEDGER = REPO_ROOT / "hunter-learning-ledger.json"


class ControlledLearningIntegrationError(ValueError):
    """Raised when a learning artifact cannot safely produce a registry candidate."""


@dataclass(frozen=True)
class ControlledLearningIntegrationResult:
    registry_bytes: bytes
    changed: bool
    integrated_proposal_ids: tuple[str, ...]
    skipped_items: int
    pending_adjudication: int = 0


def _digest(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
    ).hexdigest()


def _verify_ledger(ledger: Any) -> dict[str, Any]:
    if not isinstance(ledger, dict) or ledger.get("schema_version") != LEDGER_SCHEMA:
        raise ControlledLearningIntegrationError("learning ledger schema is unsupported")
    supplied = ledger.get("ledger_digest")
    body = dict(ledger)
    body.pop("ledger_digest", None)
    if type(supplied) is not str or _digest(body) != supplied:
        raise ControlledLearningIntegrationError("learning ledger digest does not match payload")
    if type(ledger.get("source_pr")) is not int or ledger["source_pr"] <= 0:
        raise ControlledLearningIntegrationError("learning ledger PR is invalid")
    for field in ("reviewed_head_sha", "reviewed_base_sha"):
        value = ledger.get(field)
        if type(value) is not str or len(value) != 40 or any(c not in "0123456789abcdef" for c in value):
            raise ControlledLearningIntegrationError(f"learning ledger {field} is invalid")
    if not isinstance(ledger.get("items"), list):
        raise ControlledLearningIntegrationError("learning ledger items must be a list")
    return ledger


def _proposal_from_dict(raw: Any) -> KnowledgeExtractionProposal:
    if not isinstance(raw, dict):
        raise ControlledLearningIntegrationError("existing-family ledger item requires a proposal")
    expected = {
        "schema_version",
        "proposal_id",
        "outcome",
        "finding_id",
        "source_pr",
        "reviewed_head_sha",
        "registry_digest",
        "finding",
        "canonical_family_id",
        "canonical_write_authorized",
        "rationale",
    }
    if not expected <= set(raw) <= expected | {"scoped_clause"} or not isinstance(raw.get("finding"), dict):
        raise ControlledLearningIntegrationError("proposal fields are not canonical")
    finding_payload = dict(raw["finding"])
    for field in ("affected_paths", "regression_evidence"):
        if isinstance(finding_payload.get(field), tuple):
            finding_payload[field] = list(finding_payload[field])
    finding = finding_from_dict({"schema_version": SCHEMA_VERSION, **finding_payload})
    return KnowledgeExtractionProposal(
        schema_version=raw["schema_version"],
        proposal_id=raw["proposal_id"],
        outcome=raw["outcome"],
        finding_id=raw["finding_id"],
        source_pr=raw["source_pr"],
        reviewed_head_sha=raw["reviewed_head_sha"],
        registry_digest=raw["registry_digest"],
        finding=finding,
        canonical_family_id=raw["canonical_family_id"],
        canonical_write_authorized=raw["canonical_write_authorized"],
        rationale=raw["rationale"],
        scoped_clause=raw.get("scoped_clause"),
    )


def integrate_learning_ledger(
    ledger: Any, registry_bytes: bytes, *, verified_knowledge: knowledge.KnowledgeView | None = None
) -> ControlledLearningIntegrationResult:
    ledger = _verify_ledger(ledger)
    initial = bytes(registry_bytes)
    proposals = []
    skipped = 0
    pending = 0
    with NamedTemporaryFile(prefix="hunter-registry-", suffix=".json") as registry_file:
        registry_file.write(initial)
        registry_file.flush()
        registry_path = Path(registry_file.name)
        authority = KnowledgeExtractionAuthority(registry_path)
        for item in ledger["items"]:
            if not isinstance(item, dict) or set(item) != {"observation_id", "state", "observation", "proposal"}:
                raise ControlledLearningIntegrationError("learning ledger item is malformed")
            state = item.get("state")
            if state not in _ALLOWED_STATES:
                raise ControlledLearningIntegrationError("learning ledger item state is unsupported")
            if state != "existing-family":
                if isinstance(item.get("observation"), dict) and "owner_adjudication" in item["observation"]:
                    pending += 1
                skipped += 1
                continue
            supplied = _proposal_from_dict(item.get("proposal"))
            finding = supplied.finding
            if (
                supplied.outcome != "existing-family"
                or supplied.source_pr != ledger["source_pr"]
                or supplied.reviewed_head_sha != ledger["reviewed_head_sha"]
                or finding.reviewed_base_sha != ledger["reviewed_base_sha"]
            ):
                raise ControlledLearningIntegrationError("proposal is not bound to the exact ledger identity")
            integration = CanonicalIntegrationAuthority()
            if "owner_adjudication" in item["observation"] or finding.owner_adjudication is not None:
                # The signed receipt and the actual observation must identify the
                # same scoped proposal. A locally recomputed ledger digest alone
                # is never authority to replace owner provenance.
                try:
                    fresh_item = build_learning_ledger(
                        ledger["source_pr"],
                        ledger["reviewed_head_sha"],
                        ledger["reviewed_base_sha"],
                        [item["observation"]],
                        registry_path,
                    )["items"][0]
                    if (
                        fresh_item["state"] != "existing-family"
                        or fresh_item["observation_id"] != item["observation_id"]
                    ):
                        raise ValueError("scoped proposal is not reproduced by observation")
                    fresh = _proposal_from_dict(fresh_item["proposal"])
                    if fresh.finding != finding or supplied.scoped_clause is None or fresh.scoped_clause is None:
                        raise ValueError("scoped proposal differs from observation")
                    if supplied.scoped_clause.get(
                        "registry_digest"
                    ) != supplied.registry_digest or supplied.proposal_id != authority._proposal_id(
                        finding,
                        supplied.registry_digest,
                        supplied.outcome,
                        supplied.canonical_family_id,
                        supplied.rationale,
                        supplied.scoped_clause,
                    ):
                        raise ValueError("scoped proposal identity invalid")
                    binding = scoped_receipt_binding(fresh, verified_knowledge)
                    if binding is None:
                        pending += 1
                        skipped += 1
                        continue
                    if integration.already_integrated(fresh, initial):
                        if supplied != fresh and supplied.scoped_clause != binding:
                            raise ValueError("stale scoped replay is not the signed binding")
                        continue
                    if supplied != fresh or binding != fresh.scoped_clause:
                        raise ValueError("scoped receipt registry snapshot is stale")
                except (ValueError, KeyError, TypeError) as error:
                    raise ControlledLearningIntegrationError(
                        "scoped ledger proposal does not replay against canonical registry"
                    ) from error
            else:
                try:
                    if integration.already_integrated(supplied, initial):
                        continue
                except ValueError as error:
                    raise ControlledLearningIntegrationError(
                        "ledger proposal does not replay against canonical registry"
                    ) from error
                if authority.extract(finding) != supplied:
                    raise ControlledLearningIntegrationError(
                        "ledger proposal does not replay against canonical registry"
                    )
            proposals.append(supplied)
        current = initial
        integrated = []
        for supplied in proposals:
            registry_file.seek(0)
            registry_file.truncate()
            registry_file.write(current)
            registry_file.flush()
            fresh = KnowledgeExtractionAuthority(registry_path).extract(supplied.finding)
            if fresh.outcome != "existing-family":
                raise ControlledLearningIntegrationError("proposal no longer maps to an existing canonical family")
            result = CanonicalIntegrationAuthority().integrate(fresh, current, verified_knowledge=verified_knowledge)
            current = result.registry_bytes
            integrated.append(fresh.proposal_id)
    return ControlledLearningIntegrationResult(current, current != initial, tuple(integrated), skipped, pending)


def materialize_learning_ledger(
    *, dry_run: bool = False, verified_knowledge: knowledge.KnowledgeView | None = None
) -> ControlledLearningIntegrationResult:
    """Materialize one verified ledger into a governed registry candidate.

    This function has repository-content authority only.  It never commits,
    pushes, opens/marks Ready, merges, deploys, or contacts a provider.  The
    normal PR + owner-merge path remains the sole route to canonical ``main``.
    The write is atomic and happens only after the complete ledger has replayed
    successfully against the exact current registry bytes.
    """
    try:
        ledger = json.loads(CANONICAL_LEARNING_LEDGER.read_text(encoding="utf-8"))
        registry_bytes = CANONICAL_DEFECT_REGISTRY.read_bytes()
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise ControlledLearningIntegrationError("learning promotion inputs are unavailable or malformed") from error

    result = integrate_learning_ledger(ledger, registry_bytes, verified_knowledge=verified_knowledge)
    if dry_run or not result.changed:
        return result

    target = CANONICAL_DEFECT_REGISTRY
    temporary: Path | None = None
    try:
        with NamedTemporaryFile(
            mode="wb", prefix=f".{target.name}.", suffix=".tmp", dir=target.parent, delete=False
        ) as handle:
            handle.write(result.registry_bytes)
            handle.flush()
            temporary = Path(handle.name)
        # Atomic rename prevents torn writes; this compare prevents a lost update.
        # If another materializer changed the registry after our snapshot, this
        # candidate is stale and must be rebuilt rather than overwrite it.
        if target.read_bytes() != registry_bytes:
            raise ControlledLearningIntegrationError(
                "registry changed during learning promotion; retry from current truth"
            )
        temporary.replace(target)
    except OSError as error:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
        raise ControlledLearningIntegrationError(
            "learning promotion could not materialize registry candidate"
        ) from error
    return result
