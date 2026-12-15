"""ADR 0010 persistence adapter exercised only against existing SQL schema in Shadow test."""

import hashlib
import json
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import datetime

from hunter.intelligence.engines.contracts import Finding, FindingBatch, finding_identity
from hunter.intelligence.evidence import Evidence
from hunter.persistence.models import AnalyticalReplaySpec, AuthorizedAnalyticalWrite
from hunter.persistence.records import AnalyticalRecord
from hunter.persistence.repositories import AnalyticalRecordRepository

SEMANTIC_TYPE = "developer-intelligence-finding"


@dataclass(frozen=True)
class VerifiedDeveloperInput:
    candidate_id: str
    registry_row_digest: str
    capture_sha256: str
    methodology_fingerprint: str
    evidence: tuple[Evidence, ...]
    source_versions: tuple[tuple[str, str], ...]


class DeveloperShadowPersistence:
    """Transport for service-validated findings; no engine or acceptance authority."""

    def __init__(
        self, repository: AnalyticalRecordRepository, inputs: VerifiedDeveloperInput, clock: Callable[[], datetime]
    ):
        self.repository = repository
        self.inputs = inputs
        self.clock = clock
        self.record_ids: tuple[str, ...] = ()

    def load_engine_evidence(self, candidate_id: str) -> tuple[Evidence, ...]:
        if candidate_id != self.inputs.candidate_id:
            raise ValueError("candidate not bound to verified evidence")
        return self.inputs.evidence

    def persist_authorized_findings(self, batch: FindingBatch) -> None:
        i = self.inputs
        if batch.candidate_id != i.candidate_id or batch.engine_id != "developer-intelligence-foundation":
            raise ValueError("unbound Developer output")
        evidence_known = {e.id: e.collected_at for e in i.evidence}
        versions = dict(i.source_versions)
        if set(versions) != set(evidence_known) or len(versions) != len(i.source_versions):
            raise ValueError("incomplete or conflicting source versions")
        known = self.clock()  # now, after service evaluated and validated, not historical cutoff
        if not batch.as_of <= batch.evaluated_at <= known:
            raise ValueError("unqualified finding chronology")
        if len({item.finding_id for item in batch.findings}) != len(batch.findings) or len(
            {item.finding_type for item in batch.findings}
        ) != len(batch.findings):
            raise ValueError("duplicate finding identity in Developer batch")
        planned = []
        for finding in batch.findings:
            ids = finding.supporting_evidence_ids
            if not ids or any(item not in evidence_known or evidence_known[item] > batch.as_of for item in ids):
                raise ValueError("finding evidence unavailable at cutoff")
            ident = finding.finding_id
            base = {
                **asdict(finding),
                "as_of": finding.as_of.isoformat(),
                "evaluated_at": finding.evaluated_at.isoformat(),
                "supporting_evidence_ids": list(ids),
                "evidence_lineage": list(finding.evidence_lineage),
                "missing_evidence": list(finding.missing_evidence),
                "conflicts": list(finding.conflicts),
            }
            payload = {
                "finding": base,
                "registry_row_digest": i.registry_row_digest,
                "capture_sha256": i.capture_sha256,
            }
            identity = _logical_identity(finding)
            recorded = self.clock()
            existing = self.repository.load(ident)
            if existing is not None:
                if (
                    existing.payload != payload
                    or existing.methodology_fingerprint != i.methodology_fingerprint
                    or existing.source_versions != tuple(versions[item] for item in ids)
                ):
                    raise ValueError("immutable finding collision")
                planned.append((ident, None))
                continue
            if self.repository.lineage(identity):
                raise ValueError("explicit service-authorized supersession required")
            envelope = AnalyticalRecord(
                id=ident,
                schema_version=finding.schema_version,
                created_at=recorded,
                effective_at=batch.as_of,
                logical_identity=identity,
                semantic_type=SEMANTIC_TYPE,
                known_at=known,
                known_time_limitation=None,
                model_version=batch.engine_version,
                methodology_fingerprint=i.methodology_fingerprint,
                source_record_ids=ids,
                source_versions=tuple(versions[item] for item in ids),
                evidence_references=finding.evidence_lineage,
                confidence=finding.deterministic_confidence,
                missing_evidence=finding.missing_evidence,
                supersedes_id=None,
                correction_reason=None,
                payload=payload,
            )
            planned.append((ident, AuthorizedAnalyticalWrite(envelope, "create")))
        # Existing UnitOfWork commits the entire service-authorized batch or rolls it back.
        for _, plan in planned:
            if plan is not None:
                self.repository.persist(plan)
        self.record_ids = tuple(ident for ident, _ in planned)


def _logical_identity(finding: Finding) -> str:
    values = (finding.candidate_id, finding.engine_id, finding.finding_type, finding.as_of.isoformat())
    return "developer-finding:" + hashlib.sha256(json.dumps(values, separators=(",", ":")).encode()).hexdigest()


def replay_developer_finding(
    repository: AnalyticalRecordRepository,
    spec: AnalyticalReplaySpec,
    *,
    candidate_id: str,
    registry_row_digest: str,
    capture_sha256: str,
) -> Finding | None:
    """Replay from the existing authorized store, under the caller's verified input binding."""
    record = repository.strict_known(spec)
    if record is None:
        return None
    if (
        record.semantic_type != SEMANTIC_TYPE
        or record.payload.get("registry_row_digest") != registry_row_digest
        or record.payload.get("capture_sha256") != capture_sha256
    ):
        raise ValueError("stored Developer input binding mismatch")
    fields = dict(record.payload["finding"])
    for key in ("as_of", "evaluated_at"):
        fields[key] = datetime.fromisoformat(fields[key])
    finding = Finding(**fields)
    if finding.candidate_id != candidate_id:
        raise ValueError("stored Developer candidate binding mismatch")
    values = asdict(finding)
    values.pop("finding_id")
    if (
        finding.engine_id != "developer-intelligence-foundation"
        or finding.finding_id != finding_identity(**values)
        or finding.finding_id != record.id
        or _logical_identity(finding) != spec.logical_identity
        or finding.as_of != record.effective_at
        or record.known_at is None
        or finding.evaluated_at > record.known_at
        or finding.engine_version != record.model_version
        or finding.schema_version != record.schema_version
        or finding.supporting_evidence_ids != record.source_record_ids
        or finding.evidence_lineage != record.evidence_references
        or len(record.source_versions) != len(record.source_record_ids)
        or any(not version for version in record.source_versions)
    ):
        raise ValueError("stored Developer finding does not match canonical evidence envelope")
    return finding
