"""Deterministic, proposal-only knowledge extraction for recurring engineering defects."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Literal

from hunter.evidence_intelligence.engineering_context_authority import (
    CANONICAL_DEFECT_LIFECYCLES,
    CANONICAL_PREVENTION_BOUNDARIES,
)

SCHEMA_VERSION = "hunter-knowledge-extraction-v1"
SHA_PATTERN = re.compile(r"^[0-9a-f]{40}$")
DFF_PATTERN = re.compile(r"^DFF-[0-9]{3}$")
SOURCE_KINDS = frozenset({"independent-review", "ci", "governance", "deterministic-gate"})
CONFIRMED_CLASSIFICATIONS = frozenset({"confirmed"})
EXCLUDED_CLASSIFICATIONS = frozenset({"false-positive", "style", "obsolete", "infrastructure", "provider-unavailable"})


class KnowledgeExtractionError(ValueError):
    """Raised when finding or registry evidence cannot be trusted."""


@dataclass(frozen=True)
class KnowledgeFinding:
    source_kind: str
    finding_id: str
    source_pr: int
    reviewed_head_sha: str
    reviewed_base_sha: str
    reviewer: str
    classification: str
    invariant: str
    affected_paths: tuple[str, ...]
    fix_reference: str
    regression_evidence: tuple[str, ...]
    claimed_family_id: str | None = None
    owner_adjudication: dict[str, Any] | None = None


@dataclass(frozen=True)
class KnowledgeExtractionProposal:
    schema_version: str
    proposal_id: str
    outcome: Literal["existing-family", "candidate-new-family", "excluded", "ambiguous"]
    finding_id: str
    source_pr: int
    reviewed_head_sha: str
    registry_digest: str
    finding: KnowledgeFinding
    canonical_family_id: str | None
    canonical_write_authorized: bool
    rationale: str
    scoped_clause: dict[str, str] | None = None


def _tuple_of_strings(value: Any, field: str) -> tuple[str, ...]:
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        raise KnowledgeExtractionError(f"{field} must be a list of strings")
    return tuple(value)


def _exact_scalar(raw: dict[str, Any], field: str, expected: type, *, optional: bool = False) -> Any:
    if optional and raw.get(field) is None:
        return None
    if field not in raw:
        raise KnowledgeExtractionError(f"finding input missing required field: {field}")
    value = raw[field]
    if type(value) is not expected:
        raise KnowledgeExtractionError(f"{field} has invalid type")
    return value


def finding_from_dict(raw: Any) -> KnowledgeFinding:
    """Parse the versioned external finding contract without granting extra fields authority."""
    if not isinstance(raw, dict):
        raise KnowledgeExtractionError("finding input must be an object")
    if raw.get("schema_version") != SCHEMA_VERSION:
        raise KnowledgeExtractionError("finding schema_version must be canonical")
    allowed = {
        "schema_version",
        "source_kind",
        "finding_id",
        "source_pr",
        "reviewed_head_sha",
        "reviewed_base_sha",
        "reviewer",
        "classification",
        "invariant",
        "affected_paths",
        "fix_reference",
        "regression_evidence",
        "claimed_family_id",
        "owner_adjudication",
    }
    unknown = sorted(set(raw) - allowed)
    if unknown:
        raise KnowledgeExtractionError(f"finding input has unknown fields: {', '.join(unknown)}")
    return KnowledgeFinding(
        source_kind=_exact_scalar(raw, "source_kind", str),
        finding_id=_exact_scalar(raw, "finding_id", str),
        source_pr=_exact_scalar(raw, "source_pr", int),
        reviewed_head_sha=_exact_scalar(raw, "reviewed_head_sha", str),
        reviewed_base_sha=_exact_scalar(raw, "reviewed_base_sha", str),
        reviewer=_exact_scalar(raw, "reviewer", str),
        classification=_exact_scalar(raw, "classification", str),
        invariant=_exact_scalar(raw, "invariant", str),
        affected_paths=_tuple_of_strings(raw.get("affected_paths"), "affected_paths"),
        fix_reference=_exact_scalar(raw, "fix_reference", str),
        regression_evidence=_tuple_of_strings(raw.get("regression_evidence"), "regression_evidence"),
        claimed_family_id=_exact_scalar(raw, "claimed_family_id", str, optional=True),
        owner_adjudication=_exact_scalar(raw, "owner_adjudication", dict, optional=True),
    )


_OWNER_FIELDS = frozenset(
    {
        "schema_version",
        "repository",
        "source_pr",
        "opening_comment_id",
        "reply_comment_id",
        "owner_login",
        "owner_id",
        "reply_body",
        "reply_sha256",
        "reviewed_head_sha",
        "reviewed_base_sha",
        "source_event_head_sha",
        "affected_path",
        "correction_commit",
        "regression_evidence",
        "family_id",
        "invariant",
    }
)
_FAMILY_TAG = re.compile(r"\[family:(DFF-[0-9]{3})\]", re.I)
# Shared bounded selector parser: one source for collection, replay and owner
# control. These limits are evidence contracts, not tuning knobs.
OWNER_TEST_PREFIX = "[test:"
MAX_OWNER_TEST_SELECTOR_CHARS = 512
MAX_OWNER_TEST_TAGS = 64


def _owner_test_tags(body: str) -> list[tuple[int, int, str]]:
    """Scan once; preserve exact accepted selector bytes and removal spans."""
    tags: list[tuple[int, int, str]] = []
    position = 0
    while len(tags) <= MAX_OWNER_TEST_TAGS:
        bracket = body.find("[", position)
        if bracket < 0:
            break
        if body[bracket : bracket + len(OWNER_TEST_PREFIX)].lower() != OWNER_TEST_PREFIX:
            position = bracket + 1
            continue
        content_start = bracket + len(OWNER_TEST_PREFIX)
        close = body.find("]", content_start)
        if close < 0:
            break
        position = close + 1
        if close - content_start > MAX_OWNER_TEST_SELECTOR_CHARS:
            continue
        content = body[content_start:close]
        separator = content.rfind("::")
        if separator <= 0 or separator + 2 >= len(content):
            continue
        tags.append((bracket, position, content))
    return tags


def owner_test_selectors(body: str) -> tuple[str, ...]:
    """Bounded, case-preserving exact selectors in encounter order."""
    return tuple(value for _, _, value in _owner_test_tags(body)[:MAX_OWNER_TEST_TAGS])


def structured_owner_disposition(body: str) -> tuple[str, str, str, str | None, list[str]] | None:
    """The existing owner disposition parser, centralized for collection and replay."""
    from hunter.evidence_intelligence.historical_evidence_adjudication import split_owner_disposition

    classification, substance, fix_reference = split_owner_disposition(body)
    if classification is None:
        return None
    family_match = _FAMILY_TAG.search(substance)
    tags = _owner_test_tags(substance)
    if len(tags) > MAX_OWNER_TEST_TAGS:
        return None
    tests = [value for _, _, value in tags]
    family = family_match.group(1).upper() if family_match else None
    parts: list[str] = []
    cursor = 0
    for start, end, _ in tags:
        parts.append(substance[cursor:start])
        cursor = end
    parts.append(substance[cursor:])
    clean = " ".join(_FAMILY_TAG.sub(" ", " ".join(parts)).split())
    return classification, clean, fix_reference, family, tests


def validate_owner_adjudication(
    raw: Any, *, repository: str | None = None, owner_login: str | None = None
) -> dict[str, Any]:
    """Validate exact captured bytes and their parsed scope; not authentication of a caller.

    The caller must obtain this object from the existing authenticated collector. A trusted
    Writer binds it to its configured repository/owner before signing. Raw evidence alone
    grants neither a receipt nor registry-write authority.
    """
    if not isinstance(raw, dict) or set(raw) != _OWNER_FIELDS:
        raise KnowledgeExtractionError("owner adjudication fields differ from closed schema")
    if raw["schema_version"] != "hunter-owner-adjudication-v1":
        raise KnowledgeExtractionError("owner adjudication schema is unsupported")
    if any(
        type(raw[k]) is not int or raw[k] <= 0
        for k in ("source_pr", "opening_comment_id", "reply_comment_id", "owner_id")
    ):
        raise KnowledgeExtractionError("owner adjudication identities must be positive integers")
    if raw["opening_comment_id"] == raw["reply_comment_id"]:
        raise KnowledgeExtractionError("owner reply must bind a distinct opening comment")
    repo, owner = raw["repository"], raw["owner_login"]
    if (
        not isinstance(repo, str)
        or re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo) is None
        or not isinstance(owner, str)
        or owner != repo.split("/", 1)[0]
        or (repository is not None and repo != repository)
        or (owner_login is not None and owner != owner_login)
    ):
        raise KnowledgeExtractionError("owner adjudication repository or owner mismatch")
    if (
        any(
            type(raw[k]) is not str or SHA_PATTERN.fullmatch(raw[k]) is None
            for k in ("reviewed_head_sha", "reviewed_base_sha", "source_event_head_sha", "correction_commit")
        )
        or raw["correction_commit"] != raw["reviewed_head_sha"]
    ):
        raise KnowledgeExtractionError("owner adjudication requires exact correction HEAD/Base/source")
    body = raw["reply_body"]
    if not isinstance(body, str) or "\x00" in body:
        raise KnowledgeExtractionError("owner reply must be complete UTF-8 text")
    try:
        body_digest = hashlib.sha256(body.encode("utf-8")).hexdigest()
    except UnicodeError:
        raise KnowledgeExtractionError("owner reply is not valid UTF-8") from None
    if raw["reply_sha256"] != body_digest:
        raise KnowledgeExtractionError("owner reply digest mismatch")
    # Reject conflicting/duplicate tags instead of letting the first tag win.
    tags = [value for _, _, value in _owner_test_tags(body)]
    if len(_FAMILY_TAG.findall(body)) != 1 or len(tags) > MAX_OWNER_TEST_TAGS or len(tags) != len(set(tags)):
        raise KnowledgeExtractionError("owner reply has ambiguous family or regression tags")
    parsed = structured_owner_disposition(body)
    if parsed != (
        "confirmed",
        raw["invariant"],
        raw["correction_commit"],
        raw["family_id"],
        raw["regression_evidence"],
    ):
        raise KnowledgeExtractionError("owner reply does not reproduce claimed adjudication")
    if (
        not isinstance(raw["invariant"], str)
        or not raw["invariant"].strip()
        or not isinstance(raw["family_id"], str)
        or DFF_PATTERN.fullmatch(raw["family_id"]) is None
        or not isinstance(raw["affected_path"], str)
        or not KnowledgeExtractionAuthority._is_canonical_repo_path(raw["affected_path"])
        or not raw["regression_evidence"]
        or any(not isinstance(x, str) or "::" not in x for x in raw["regression_evidence"])
    ):
        raise KnowledgeExtractionError("owner adjudication scope is incomplete")
    return dict(raw)


def learning_clause_id(family_id: str, canonical_clause: str) -> str:
    return hashlib.sha256((family_id + "\x00" + canonical_clause).encode("utf-8")).hexdigest()


def validate_learning_clauses(family: Mapping[str, Any]) -> list[dict[str, Any]]:
    """One explicit, exact clause mapping in the existing protected defect registry."""
    clauses = family.get("learning_clauses", [])
    if not isinstance(clauses, list):
        raise KnowledgeExtractionError("learning clauses must be a list")
    seen: set[tuple[str, str]] = set()
    for entry in clauses:
        if not isinstance(entry, dict) or set(entry) != {
            "clause_id",
            "canonical_clause",
            "source_clause",
            "affected_path",
            "regression_evidence",
        }:
            raise KnowledgeExtractionError("learning clause fields differ from closed schema")
        canonical, source, path = entry["canonical_clause"], entry["source_clause"], entry["affected_path"]
        if not all(isinstance(v, str) and v.strip() for v in (canonical, source, path)):
            raise KnowledgeExtractionError("learning clause text/path is incomplete")
        # A complete exact sentence, not an arbitrary matching substring or paraphrase.
        if canonical not in re.split(r"(?<=\.)\s+", str(family["invariant"])):
            raise KnowledgeExtractionError("learning clause is not an exact canonical invariant sentence")
        if entry["clause_id"] != learning_clause_id(str(family["id"]), canonical):
            raise KnowledgeExtractionError("learning clause identity mismatch")
        if not any(
            KnowledgeExtractionAuthority._path_intersects(path, s) for s in family["applicability"]["changed_paths"]
        ):
            raise KnowledgeExtractionError("learning clause path is not applicable")
        tests = entry["regression_evidence"]
        if (
            not isinstance(tests, list)
            or not tests
            or any(not isinstance(t, str) or t not in family["regression_evidence"] for t in tests)
            or len(tests) != len(set(tests))
        ):
            raise KnowledgeExtractionError("learning clause regression is not registered")
        if (source, path) in seen:
            raise KnowledgeExtractionError("ambiguous learning clause mapping")
        seen.add((source, path))
    return list(clauses)


def scoped_clause_binding(
    adjudication: Mapping[str, Any], family: Mapping[str, Any], registry_digest: str
) -> dict[str, str] | None:
    """Exact protected registry mapping, separate from the owner-authored source bytes."""
    if family["id"] != adjudication["family_id"]:
        return None
    matches = [
        c
        for c in validate_learning_clauses(family)
        if c["source_clause"] == adjudication["invariant"]
        and c["affected_path"] == adjudication["affected_path"]
        and c["regression_evidence"] == adjudication["regression_evidence"]
    ]
    if len(matches) != 1:
        return None
    return {
        "clause_id": matches[0]["clause_id"],
        "canonical_clause": matches[0]["canonical_clause"],
        "registry_digest": registry_digest,
    }


def finding_payload(finding: KnowledgeFinding) -> dict[str, Any]:
    result = asdict(finding)
    if finding.owner_adjudication is None:
        result.pop("owner_adjudication")
    return result


def proposal_payload(proposal: KnowledgeExtractionProposal) -> dict[str, Any]:
    result = asdict(proposal)
    result["finding"] = finding_payload(proposal.finding)
    if proposal.scoped_clause is None:
        result.pop("scoped_clause")
    return result


class KnowledgeExtractionAuthority:
    """Validate one finding and produce a replayable, non-authorizing proposal."""

    def __init__(self, registry_path: Path) -> None:
        self._registry_path = registry_path

    def scoped_families(self) -> frozenset[str]:
        families, _ = self._load_families()
        return frozenset(key for key, family in families.items() if family.get("learning_clauses"))

    def bind_owner_clause(self, adjudication: Any, *, repository: str, owner_login: str) -> dict[str, str] | None:
        try:
            raw = self._registry_path.read_bytes()
        except OSError as error:
            raise KnowledgeExtractionError("canonical registry is unreadable") from error
        return self.bind_owner_clause_bytes(adjudication, raw, repository=repository, owner_login=owner_login)

    @classmethod
    def bind_owner_clause_bytes(
        cls, adjudication: Any, raw: bytes, *, repository: str, owner_login: str
    ) -> dict[str, str] | None:
        proof = validate_owner_adjudication(adjudication, repository=repository, owner_login=owner_login)
        families, digest = cls._parse_families(raw)
        family = families.get(proof["family_id"])
        return scoped_clause_binding(proof, family, digest) if family is not None else None

    def extract(self, finding: KnowledgeFinding) -> KnowledgeExtractionProposal:
        self._validate_finding(finding)
        families, registry_digest = self._load_families()

        if finding.classification in EXCLUDED_CLASSIFICATIONS:
            return self._proposal(
                finding,
                registry_digest,
                "excluded",
                None,
                "classification is explicitly excluded from canonical defect learning",
            )

        if finding.claimed_family_id is None:
            return self._proposal(
                finding,
                registry_digest,
                "candidate-new-family",
                None,
                "confirmed finding has no deterministically asserted existing-family mapping",
            )

        family = families.get(finding.claimed_family_id)
        if family is None:
            return self._proposal(
                finding,
                registry_digest,
                "ambiguous",
                None,
                "claimed family does not exist in the canonical registry",
            )

        if finding.owner_adjudication is not None:
            scoped = scoped_clause_binding(finding.owner_adjudication, family, registry_digest)
            if scoped is None:
                return self._proposal(
                    finding, registry_digest, "ambiguous", None, "owner clause has no exact protected mapping"
                )
            return self._proposal(
                finding,
                registry_digest,
                "existing-family",
                finding.claimed_family_id,
                "exact scoped owner clause and registered regression match",
                scoped_clause=scoped,
            )

        if not self._matches(finding, family):
            return self._proposal(
                finding,
                registry_digest,
                "ambiguous",
                None,
                "claimed family conflicts with canonical invariant or applicability",
            )

        return self._proposal(
            finding,
            registry_digest,
            "existing-family",
            finding.claimed_family_id,
            "canonical invariant and applicability deterministically match the claimed family",
        )

    def _validate_finding(self, finding: KnowledgeFinding) -> None:
        scalar_types = {
            "source_kind": (finding.source_kind, str),
            "finding_id": (finding.finding_id, str),
            "source_pr": (finding.source_pr, int),
            "reviewed_head_sha": (finding.reviewed_head_sha, str),
            "reviewed_base_sha": (finding.reviewed_base_sha, str),
            "reviewer": (finding.reviewer, str),
            "classification": (finding.classification, str),
            "invariant": (finding.invariant, str),
            "fix_reference": (finding.fix_reference, str),
        }
        for field, (value, expected) in scalar_types.items():
            if type(value) is not expected:
                raise KnowledgeExtractionError(f"{field} has invalid type")
        if finding.claimed_family_id is not None and type(finding.claimed_family_id) is not str:
            raise KnowledgeExtractionError("claimed_family_id has invalid type")
        if finding.source_kind not in SOURCE_KINDS:
            raise KnowledgeExtractionError("source_kind must be canonical")
        if not finding.finding_id.strip():
            raise KnowledgeExtractionError("finding_id is required")
        if finding.source_pr <= 0:
            raise KnowledgeExtractionError("source_pr must be positive")
        for label, sha in (
            ("reviewed_head_sha", finding.reviewed_head_sha),
            ("reviewed_base_sha", finding.reviewed_base_sha),
        ):
            if not SHA_PATTERN.fullmatch(sha):
                raise KnowledgeExtractionError(f"{label} must be an exact 40-character lowercase SHA")
        if not finding.reviewer.strip():
            raise KnowledgeExtractionError("reviewer is required")
        if finding.classification not in CONFIRMED_CLASSIFICATIONS | EXCLUDED_CLASSIFICATIONS:
            raise KnowledgeExtractionError("classification must be canonical")
        if finding.claimed_family_id is not None and not DFF_PATTERN.fullmatch(finding.claimed_family_id):
            raise KnowledgeExtractionError("claimed_family_id must be canonical DFF identity")

        if finding.owner_adjudication is not None:
            proof = validate_owner_adjudication(finding.owner_adjudication)
            if (
                finding.source_kind != "independent-review"
                or finding.classification != "confirmed"
                or finding.source_pr != proof["source_pr"]
                or finding.reviewed_head_sha != proof["reviewed_head_sha"]
                or finding.reviewed_base_sha != proof["reviewed_base_sha"]
                or finding.invariant != proof["invariant"]
                or finding.fix_reference != proof["correction_commit"]
                or finding.affected_paths != (proof["affected_path"],)
                or finding.regression_evidence != tuple(proof["regression_evidence"])
                or finding.claimed_family_id != proof["family_id"]
                or not finding.finding_id.startswith(f"github-review:review-comment-{proof['opening_comment_id']}@")
            ):
                raise KnowledgeExtractionError("finding contradicts its owner adjudication")

        # Excluded evidence stays auditable but does not need fix/regression proof because
        # it is forbidden from becoming defect knowledge.
        if finding.classification in EXCLUDED_CLASSIFICATIONS:
            return

        if not finding.invariant.strip():
            raise KnowledgeExtractionError("confirmed finding invariant is required")
        if not finding.affected_paths or any(type(p) is not str or not p.strip() for p in finding.affected_paths):
            raise KnowledgeExtractionError("confirmed finding affected_paths are required")
        for path in finding.affected_paths:
            if not self._is_canonical_repo_path(path):
                raise KnowledgeExtractionError("affected_paths must be canonical repository-relative paths")
        if not finding.fix_reference.strip():
            raise KnowledgeExtractionError("confirmed finding fix_reference is required")
        if not finding.regression_evidence or any(not r.strip() for r in finding.regression_evidence):
            raise KnowledgeExtractionError("confirmed finding regression_evidence is required")

    def _load_families(self) -> tuple[dict[str, dict[str, Any]], str]:
        try:
            raw_bytes = self._registry_path.read_bytes()
        except OSError as exc:
            raise KnowledgeExtractionError("canonical registry is unreadable") from exc
        return self._parse_families(raw_bytes)

    @staticmethod
    def _parse_families(raw_bytes: bytes) -> tuple[dict[str, dict[str, Any]], str]:
        def unique_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
            result: dict[str, Any] = {}
            for key, value in pairs:
                if key in result:
                    raise ValueError("duplicate registry key")
                result[key] = value
            return result

        try:
            raw = json.loads(raw_bytes, object_pairs_hook=unique_pairs)
        except (UnicodeError, ValueError) as exc:
            raise KnowledgeExtractionError("canonical registry is unreadable") from exc
        families = raw.get("families") if isinstance(raw, dict) else None
        if not isinstance(families, list):
            raise KnowledgeExtractionError("canonical registry families must be a list")

        result: dict[str, dict[str, Any]] = {}
        for family in families:
            if not isinstance(family, dict):
                raise KnowledgeExtractionError("canonical family must be an object")
            family_id = family.get("id")
            invariant = family.get("invariant")
            lifecycle = family.get("lifecycle")
            applicability = family.get("applicability")
            prevention = family.get("prevention")
            if not isinstance(family_id, str) or not DFF_PATTERN.fullmatch(family_id):
                raise KnowledgeExtractionError("canonical family id is malformed")
            if family_id in result:
                raise KnowledgeExtractionError("canonical family ids must be unique")
            if not isinstance(invariant, str) or not invariant.strip():
                raise KnowledgeExtractionError(f"{family_id}: invariant is required")
            if lifecycle not in CANONICAL_DEFECT_LIFECYCLES:
                raise KnowledgeExtractionError(f"{family_id}: lifecycle must be canonical")
            if not isinstance(applicability, dict):
                raise KnowledgeExtractionError(f"{family_id}: applicability is required")
            changed_paths = applicability.get("changed_paths")
            if (
                not isinstance(changed_paths, list)
                or not changed_paths
                or any(not isinstance(p, str) or not p.strip() for p in changed_paths)
            ):
                raise KnowledgeExtractionError(f"{family_id}: changed_paths must be non-empty strings")
            if not isinstance(prevention, dict) or prevention.get("boundary") not in CANONICAL_PREVENTION_BOUNDARIES:
                raise KnowledgeExtractionError(f"{family_id}: prevention boundary must be canonical")
            validate_learning_clauses(family)
            result[family_id] = family
        registry_digest = hashlib.sha256(raw_bytes).hexdigest()
        return result, registry_digest

    @staticmethod
    def _normalize_invariant(value: str) -> str:
        return " ".join(value.split()).casefold()

    @classmethod
    def _matches(cls, finding: KnowledgeFinding, family: dict[str, Any]) -> bool:
        if cls._normalize_invariant(finding.invariant) != cls._normalize_invariant(str(family["invariant"])):
            return False
        selectors = family["applicability"]["changed_paths"]
        return any(cls._path_intersects(path, selector) for path in finding.affected_paths for selector in selectors)

    @staticmethod
    def _is_canonical_repo_path(path: str) -> bool:
        if not path or path != path.strip() or path.startswith(("/", "./", "../")):
            return False
        if "//" in path or "\\" in path:
            return False
        parts = path.split("/")
        return all(part not in {"", ".", ".."} for part in parts)

    @staticmethod
    def _path_intersects(path: str, selector: str) -> bool:
        if selector.endswith("/"):
            return path.startswith(selector)
        return path == selector or path.startswith(selector + "/")

    @staticmethod
    def _proposal_id(
        finding: KnowledgeFinding,
        registry_digest: str,
        outcome: str,
        family_id: str | None,
        rationale: str,
        scoped_clause: dict[str, str] | None = None,
    ) -> str:
        payload = json.dumps(
            {
                "schema_version": SCHEMA_VERSION,
                "finding": finding_payload(finding),
                **({"scoped_clause": scoped_clause} if scoped_clause is not None else {}),
                "registry_digest": registry_digest,
                "outcome": outcome,
                "canonical_family_id": family_id,
                "rationale": rationale,
            },
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
        ).encode("utf-8")
        return "KXP-" + hashlib.sha256(payload).hexdigest()

    @staticmethod
    def _proposal(
        finding: KnowledgeFinding,
        registry_digest: str,
        outcome: Literal["existing-family", "candidate-new-family", "excluded", "ambiguous"],
        family_id: str | None,
        rationale: str,
        scoped_clause: dict[str, str] | None = None,
    ) -> KnowledgeExtractionProposal:
        proposal_id = KnowledgeExtractionAuthority._proposal_id(
            finding, registry_digest, outcome, family_id, rationale, scoped_clause
        )
        return KnowledgeExtractionProposal(
            schema_version=SCHEMA_VERSION,
            proposal_id=proposal_id,
            outcome=outcome,
            finding_id=finding.finding_id,
            source_pr=finding.source_pr,
            reviewed_head_sha=finding.reviewed_head_sha,
            registry_digest=registry_digest,
            finding=finding,
            canonical_family_id=family_id,
            canonical_write_authorized=False,
            rationale=rationale,
            scoped_clause=scoped_clause,
        )
