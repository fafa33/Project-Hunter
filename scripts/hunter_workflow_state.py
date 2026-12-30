"""Agent workflow-state enforcement.

An agent reports where it believes a contribution stands. This module decides
where it *actually* stands, from current GitHub state, and demotes any claim the
evidence does not support.

    GITHUB STATE > AGENT CLAIMS

The workflow states are:

```text
IMPLEMENTED -> TESTED -> PREFLIGHT_PASSED -> PR_OPEN ->
    REVIEWED -> ZERO_OPEN_FINDINGS -> ALL_CHECKS_GREEN -> MERGE_READY
```

Scope boundary
--------------

This module defines **no** merge-readiness policy. `MERGE_READY` is exactly
`scripts/hunter_merge_readiness_v2.evaluate()` returning `success`, and the
check/governance signals are read through that same module's constants and
helpers. `docs/DEVELOPMENT_GOVERNANCE.md` remains the owner of merge-readiness
semantics; this module only reports which lifecycle stage current evidence
supports.

A `TaskScopeContract` may be supplied alongside the evidence. It is the assigned
starting scope, and work that does not match it never reaches IMPLEMENTED, so no
later state is reachable either -- see `docs/AGENT_WORKFLOW_STATE_ENFORCEMENT.md`.

It publishes no commit status and adds no required check. It is an evaluator an
agent runs against itself, not a new merge gate.
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import json
import re
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from enum import IntEnum
from fnmatch import fnmatch
from pathlib import Path
from typing import Any

import hunter_merge_readiness_v2 as readiness

# Repository hooks may run from a worktree while the venv has another editable
# checkout installed. Put this checkout first so canonical scope code comes from
# the exact candidate being evaluated.
_REPOSITORY_SRC = str(Path(__file__).resolve().parents[1] / "src")
if _REPOSITORY_SRC not in sys.path:
    sys.path.insert(0, _REPOSITORY_SRC)
from hunter.task_scope import TaskScopeContract, path_matches_scope_entry  # type: ignore[import-untyped]  # noqa: E402

# The exact-head check that runs the canonical preflight in normal mode
# (`.github/workflows/ci.yml` runs `scripts/hunter_pr_preflight.py --mode normal`).
#
# `Hunter Pre-PR Preflight` deliberately is NOT an authority here even though it
# runs the same script: on a branch head carrying `.hunter-preflight-mode`, that
# workflow passes in tests-first-red mode with a genuinely failing test suite, so
# accepting it would let a red suite establish TESTED.
CANONICAL_PREFLIGHT_CHECK = "Quality Gates"

GITHUB = "github"
LOCAL = "local"
DECLARED = "declared"
NONE = "none"
SCOPE = "scope-contract"

SCOPE_MISMATCH = "SCOPE_MISMATCH"

#: Issue #575 preventive obligations are read from the canonical defect registry.
#: An obligation is registry data (finding identity, applicable paths, and an
#: executable selector), never a judgement assertion or a prompt digest.
PREVENTIVE_OBLIGATION_SCHEMA = "hunter.preventive-obligations.v1"
REGISTRY_RELATIVE_PATH = Path("docs") / "DEFECT_REGISTRY.json"


def _safe_selector(selector: object) -> bool:
    if not isinstance(selector, str) or not selector.strip() or selector.startswith("/"):
        return False
    path = selector.partition("::")[0]
    return ".." not in Path(path).parts


def load_preventive_obligations(root: Path | None = None) -> tuple[tuple[dict[str, Any], ...], str]:
    """Load registry-derived preventive obligations, failing closed on drift."""
    path = (root or Path(__file__).resolve().parents[1]) / REGISTRY_RELATIVE_PATH
    try:
        registry = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return (), f"{REGISTRY_RELATIVE_PATH} is missing"
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        return (), f"{REGISTRY_RELATIVE_PATH} is unreadable ({type(exc).__name__}: {exc})"
    return _validate_preventive_obligations(registry)


def _validate_preventive_obligations(registry: Any) -> tuple[tuple[dict[str, Any], ...], str]:
    if not isinstance(registry, dict):
        return (), f"{REGISTRY_RELATIVE_PATH} must be an object"
    families = registry.get("families")
    if not isinstance(families, list):
        return (), f"{REGISTRY_RELATIVE_PATH} families must be a list"
    family_by_id: dict[str, dict[str, Any]] = {}
    for family in families:
        if not isinstance(family, dict):
            return (), "each registry family must be an object"
        family_id = family.get("id")
        if not isinstance(family_id, str) or not family_id.strip() or family_id in family_by_id:
            return (), "each registry family needs a unique non-empty id"
        family_by_id[family_id] = family
    entries = registry.get("preventive_obligations")
    if not isinstance(entries, list):
        return (), f"{REGISTRY_RELATIVE_PATH} preventive_obligations must be a list"
    obligations: list[dict[str, Any]] = []
    seen: set[str] = set()
    for entry in entries:
        if not isinstance(entry, dict):
            return (), "each preventive obligation must be an object"
        ident, changed, selectors = entry.get("id"), entry.get("changed_paths"), entry.get("selectors")
        finding_ids, family_ids = entry.get("finding_ids"), entry.get("families")
        consumers = entry.get("consumer_selectors", [])
        if not isinstance(ident, str) or not ident.strip() or ident in seen:
            return (), "each preventive obligation needs a unique non-empty id"
        seen.add(ident)
        for label, value in (
            ("finding_ids", finding_ids),
            ("families", family_ids),
            ("changed_paths", changed),
            ("selectors", selectors),
            ("consumer_selectors", consumers),
        ):
            if not isinstance(value, list) or not all(isinstance(item, str) and item.strip() for item in value):
                return (), f"preventive obligation {ident} has malformed {label}"
        if not family_ids or not changed or not selectors:
            return (), f"preventive obligation {ident} must name families, changed paths and selectors"
        if not all(_safe_selector(item) for item in [*selectors, *consumers]):
            return (), f"preventive obligation {ident} has an unsafe selector"
        if any(".." in Path(item).parts or item.startswith("/") for item in changed):
            return (), f"preventive obligation {ident} has an unsafe changed path"
        if len(set(family_ids)) != len(family_ids):
            return (), f"preventive obligation {ident} repeats a family"
        unknown = [family_id for family_id in family_ids if family_id not in family_by_id]
        if unknown:
            return (), f"preventive obligation {ident} names unknown family {unknown[0]}"
        evidence: set[str] = set()
        scopes: list[str] = []
        for family_id in family_ids:
            family = family_by_id[family_id]
            regression = family.get("regression_evidence", [])
            if isinstance(regression, list):
                evidence.update(item for item in regression if isinstance(item, str))
            applicability = family.get("applicability", {})
            family_scopes = applicability.get("changed_paths", []) if isinstance(applicability, dict) else []
            if isinstance(family_scopes, list):
                scopes.extend(item for item in family_scopes if isinstance(item, str))
        if not set([*selectors, *consumers]) <= evidence:
            return (), f"preventive obligation {ident} selectors are not committed family regression evidence"
        if not any(path_matches_scope_entry(path, entry) for path in changed for entry in scopes):
            return (), f"preventive obligation {ident} changed paths do not match its families' applicability"
        obligations.append(
            {
                "id": ident,
                "finding_ids": tuple(finding_ids),
                "families": tuple(family_ids),
                "selectors": tuple(selectors),
                "consumer_selectors": tuple(consumers),
                "changed_paths": tuple(dict.fromkeys(changed)),
            }
        )
    return tuple(obligations), ""


# Derived obligations supplement authored coverage; neither can mask the other.
DERIVED_OBLIGATION_PREFIX = "PO-DERIVED-"


def _executable_selector(value: object) -> bool:
    if not isinstance(value, str) or not _safe_selector(value):
        return False
    path, *symbols = value.split("::")
    return (
        path.startswith("tests/")
        and path.endswith(".py")
        and not any(c.isspace() for c in path)
        and bool(symbols)
        and all(part.isidentifier() for part in symbols)
    )


def load_preventive_obligations_with_derived(
    root: Path | None = None,
) -> tuple[tuple[dict[str, Any], ...], str]:
    """Supplement explicit obligations across the declared family applicability."""
    try:
        registry = json.loads(
            ((root or Path(__file__).resolve().parents[1]) / REGISTRY_RELATIVE_PATH).read_text(encoding="utf-8")
        )
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        return (), f"cannot read derived obligations: {exc}"
    return _registry_obligations_with_derived(registry)


def _registry_obligations_with_derived(registry: Any) -> tuple[tuple[dict[str, Any], ...], str]:
    explicit, error = _validate_preventive_obligations(registry)
    if error:
        return (), error
    consumer_selectors = {selector for item in explicit for selector in item["consumer_selectors"]}
    derived: list[dict[str, Any]] = []
    for family in registry["families"]:
        ident = family["id"]
        if family.get("lifecycle") != "regression-tested":
            continue
        prevention = family.get("prevention", {})
        guard = prevention.get("guard_reference") if isinstance(prevention, dict) else None
        if not isinstance(guard, str) or "::" not in guard:
            continue  # Non-symbol legacy references are not auto-derived.
        guarded_file, *symbols = guard.split("::")
        entries = family.get("applicability", {}).get("changed_paths", [])
        if (
            not guarded_file.endswith(".py")
            or not _safe_selector(guarded_file)
            or not all(part.isidentifier() for part in symbols)
        ):
            return (), f"{ident}: malformed guard reference"
        if (
            not isinstance(entries, list)
            or not entries
            or not all(isinstance(entry, str) and entry.strip() and _safe_selector(entry) for entry in entries)
        ):
            return (), f"{ident}: malformed applicability"
        if not any(path_matches_scope_entry(guarded_file, entry) for entry in entries):
            continue  # Guard outside declared scope requires authored mapping.
        evidence = family.get("regression_evidence", [])
        if not isinstance(evidence, list) or not evidence or not all(_executable_selector(item) for item in evidence):
            return (), f"{ident}: malformed regression selector"
        selectors = tuple(sorted(set(evidence)))
        missing = tuple(
            entry
            for entry in entries
            if not any(
                ident in item["families"]
                and set(selectors) <= set((*item["selectors"], *item["consumer_selectors"]))
                and any(path_matches_scope_entry(entry, scope) for scope in item["changed_paths"])
                for item in explicit
            )
        )
        if not missing:
            continue
        derived_id = DERIVED_OBLIGATION_PREFIX + ident
        if any(item["id"] == derived_id for item in explicit):
            return (), f"{ident}: derived obligation id collision"
        derived.append(
            {
                "id": derived_id,
                "finding_ids": (f"derived:{ident}",),
                "families": (ident,),
                "selectors": tuple(selector for selector in selectors if selector not in consumer_selectors),
                "consumer_selectors": tuple(selector for selector in selectors if selector in consumer_selectors),
                "changed_paths": missing,
            }
        )
    return explicit + tuple(derived), ""


def verified_selector_transitions(
    previous: dict[str, Any],
    current: dict[str, Any],
    *,
    read_previous: Callable[[str], bytes | None],
    read_current: Callable[[str], bytes | None],
) -> dict[str, tuple[str, ...]]:
    """Resolve existing registry contract migrations against immutable test source.

    A history entry is not authority to delete a current obligation. Only a
    prior registered, actually absent selector with exact old source and
    executable, currently registered successors in every affected family
    and obligation can migrate. Changed assertions are a supersession, not
    a claim that the old body ran. The existing independent exact-head review
    still owns semantic equivalence; local evidence only covers the actual
    successor execution. No entry means the old requirement remains due.
    """
    before, error = _registry_obligations_with_derived(previous)
    if error:
        raise ValueError(error)
    after, error = _registry_obligations_with_derived(current)
    if error:
        raise ValueError(error)
    old_families = {item["id"]: item for item in previous["families"]}
    new_families = {item["id"]: item for item in current["families"]}
    new_obligations = {item["id"]: item for item in after}
    old_registered = {s for f in old_families.values() for s in f.get("regression_evidence", ())}
    new_registered = {s for f in new_families.values() for s in f.get("regression_evidence", ())}
    entries = current.get("selector_transitions", [])
    if not isinstance(entries, list):
        raise ValueError("invalid registry selector transitions")
    seen: set[str] = set()
    result: dict[str, tuple[str, ...]] = {}
    trees: dict[tuple[int, str], ast.Module | None] = {}

    def source_digest(reader: Callable[[str], bytes | None], selector: str) -> str | None:
        path, *parts = selector.split("::")
        key = (id(reader), path)
        if key not in trees:
            data = reader(path)
            trees[key] = None if data is None else ast.parse(data, filename=path)
        tree = trees[key]
        if tree is None:
            return None
        body = tree.body
        node: ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef
        for name in parts:
            matches = [
                candidate
                for candidate in body
                if isinstance(candidate, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
                and candidate.name == name
            ]
            if not matches:
                return None
            if len(matches) != 1:
                raise ValueError("ambiguous selector source")
            node = matches[0]
            body = node.body
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            raise ValueError("selector does not name an executable test body")
        return hashlib.sha256(ast.dump(node, include_attributes=False).encode()).hexdigest()

    def digest(value: object) -> bool:
        return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None

    for row in entries:
        if not isinstance(row, dict) or set(row) != {"source", "source_sha256", "kind", "successors", "reason"}:
            raise ValueError("malformed registry selector transition")
        source, hashes, kind, successors, reason = (
            row["source"],
            row["source_sha256"],
            row["kind"],
            row["successors"],
            row["reason"],
        )
        if (
            not _executable_selector(source)
            or source in seen
            or not isinstance(hashes, list)
            or not hashes
            or not all(digest(value) for value in hashes)
            or len(set(hashes)) != len(hashes)
            or kind not in {"relocation", "supersession"}
            or not isinstance(reason, str)
            or not reason.strip()
            or not isinstance(successors, dict)
            or not successors
            or source in successors
            or not all(_executable_selector(value) and digest(sha) for value, sha in successors.items())
        ):
            raise ValueError("invalid registry selector transition")
        seen.add(source)
        # Retain historical transitions across later generations, without
        # requiring already retired test bodies to reappear or freezing the
        # future evolution of their successors.
        if source not in old_registered:
            continue
        if source in new_registered or source_digest(read_current, source) is not None:
            raise ValueError(f"selector transition would hide an active selector: {source}")
        old_digest = source_digest(read_previous, source)
        if old_digest is None or old_digest not in hashes:
            raise ValueError(f"selector transition source evidence mismatch: {source}")
        targets = set(successors)
        if not targets <= new_registered:
            raise ValueError(f"selector transition has unregistered successor: {source}")
        if any(source_digest(read_current, target) != sha for target, sha in successors.items()):
            raise ValueError(f"selector transition successor source mismatch: {source}")
        if kind == "relocation" and (len(successors) != 1 or next(iter(successors.values())) != old_digest):
            raise ValueError(f"selector relocation changed its executable body: {source}")
        for ident, family in old_families.items():
            if source not in family.get("regression_evidence", ()):
                continue
            successor_family = new_families.get(ident)
            if successor_family is None or not targets <= set(successor_family.get("regression_evidence", ())):
                raise ValueError(f"selector transition loses family coverage: {source} ({ident})")
        for obligation in before:
            if source not in (*obligation["selectors"], *obligation["consumer_selectors"]):
                continue
            successor_obligation = new_obligations.get(obligation["id"])
            if (
                successor_obligation is None
                or not set(obligation["families"]) <= set(successor_obligation["families"])
                or not set(obligation["finding_ids"]) <= set(successor_obligation["finding_ids"])
                or not targets <= set((*successor_obligation["selectors"], *successor_obligation["consumer_selectors"]))
            ):
                raise ValueError(f"selector transition loses obligation coverage: {source} ({obligation['id']})")
        result[source] = tuple(sorted(targets))
    return result


def _transitioned_selectors(selectors: set[str], transitions: Mapping[str, tuple[str, ...]]) -> set[str]:
    return {target for selector in selectors for target in transitions.get(selector, (selector,))}


def coverage_requirement_inventory(
    previous: dict[str, Any],
    current: dict[str, Any],
    changed_paths: tuple[str, ...],
    affected_paths: tuple[str, ...],
    *,
    read_previous: Callable[[str], bytes | None] | None = None,
    read_current: Callable[[str], bytes | None] | None = None,
) -> dict[str, Any]:
    """Inventory applicable registry contracts independently of test selection.

    Both revisions matter: a changed or removed contract cannot remove itself
    from the denominator. The inventory includes recorded families and missing
    mappings, not merely those the executor already knows how to select.
    """
    transitions = (
        verified_selector_transitions(previous, current, read_previous=read_previous, read_current=read_current)
        if read_previous is not None and read_current is not None
        else {}
    )
    paths = set(changed_paths) | set(affected_paths)
    families: list[dict[str, Any]] = []
    obligations: list[dict[str, Any]] = []
    for doc in (previous, current):
        by_family: dict[str, Any] = {}
        by_obligation: dict[str, Any] = {}
        for collection, by_id in (("families", by_family), ("preventive_obligations", by_obligation)):
            entries = doc.get(collection)
            if not isinstance(entries, list):
                raise ValueError(f"invalid coverage {collection} inventory")
            for item in entries:
                if not isinstance(item, dict):
                    raise ValueError(f"invalid coverage {collection} entry")
                ident = item.get("id")
                if not isinstance(ident, str) or not ident or ident in by_id:
                    raise ValueError(f"invalid or duplicate coverage {collection} identity")
                by_id[ident] = item
        loaded, error = _registry_obligations_with_derived(doc)
        if error:
            raise ValueError(error)
        # Reuse the canonical mapping definition, but do not use selected
        # obligations or executed selectors to decide family applicability.
        # Keep the authored inventory plus derived relations in each revision.
        for item in loaded:
            by_obligation[item["id"]] = {
                key: list(value) if isinstance(value, tuple) else value for key, value in item.items()
            }
        families.append(by_family)
        obligations.append(by_obligation)

    def strings(values: Any) -> set[str]:
        if not isinstance(values, list) or not all(isinstance(v, str) and v for v in values):
            raise ValueError("invalid coverage contract list")
        return set(values)

    def matches(entries: set[str]) -> bool:
        return any(path_matches_scope_entry(path, entry) for path in paths for entry in entries)

    def family_contract(record: dict[str, Any]) -> dict[str, Any]:
        return {
            key: record.get(key)
            for key in ("invariant", "lifecycle", "prevention", "applicability", "regression_evidence")
        }

    result: dict[str, Any] = {}
    applicable_obligations: dict[str, Any] = {}
    for ident in sorted(obligations[0].keys() | obligations[1].keys()):
        before, after = (version.get(ident) for version in obligations)
        entries = [item for item in (before, after) if item is not None]
        if before == after and not any(matches(strings(item.get("changed_paths"))) for item in entries):
            continue
        members: set[str] = set()
        selectors: set[str] = set()
        for item in entries:
            members.update(strings(item.get("families")))
            selectors.update(strings(item.get("selectors")))
            selectors.update(strings(item.get("consumer_selectors", [])))
        if not members or not selectors or not members <= (families[0].keys() | families[1].keys()):
            raise ValueError("invalid coverage obligation relation")
        selectors = _transitioned_selectors(selectors, transitions)
        current_members = strings(after["families"]) if after is not None else set()
        current_selectors = (
            strings(after["selectors"]) | strings(after.get("consumer_selectors", [])) if after is not None else set()
        )
        applicable_obligations[ident] = {
            "families": sorted(members),
            "required_selectors": sorted(selectors),
            "current_families": sorted(current_members),
            "current_selectors": sorted(current_selectors),
            "removed": after is None or not members <= current_members or not selectors <= current_selectors,
        }
    obligation_members = {member for item in applicable_obligations.values() for member in item["families"]}
    for ident in sorted(families[0].keys() | families[1].keys()):
        before, after = (version.get(ident) for version in families)
        entries = [item for item in (before, after) if item is not None]
        relevant = before is None or after is None or family_contract(before) != family_contract(after)
        for item in entries:
            applicability = item.get("applicability")
            if not isinstance(applicability, dict):
                raise ValueError("invalid coverage family applicability")
            relevant = relevant or matches(strings(applicability.get("changed_paths")))
        if not relevant and ident not in obligation_members:
            continue
        required = _transitioned_selectors(
            set().union(*(strings(item.get("regression_evidence", [])) for item in entries)), transitions
        )
        mapped: set[str] = set()
        links = []
        removed_mapping = False
        for oid, obligation in applicable_obligations.items():
            if ident in obligation["families"]:
                links.append(oid)
                if ident in obligation["current_families"]:
                    mapped.update(obligation["current_selectors"])
                removed_mapping = removed_mapping or obligation["removed"]
        after_selectors = strings(after.get("regression_evidence", [])) if after is not None else set()
        before_selectors = _transitioned_selectors(
            strings(before.get("regression_evidence", [])) if before is not None else set(), transitions
        )
        result[ident] = {
            "required_selectors": sorted(required),
            "mapped_selectors": sorted(mapped & required),
            "obligations": links,
            "removed": after is None or not before_selectors <= after_selectors or removed_mapping,
            "lifecycle": after.get("lifecycle") if after is not None else None,
        }
    inventory = {"families": result, "obligations": applicable_obligations}
    if transitions:
        inventory["selector_transition_witness"] = {
            "count": len(transitions),
            "sha256": hashlib.sha256(
                json.dumps(transitions, sort_keys=True, separators=(",", ":")).encode()
            ).hexdigest(),
        }
    return inventory


def preventive_selector_requirements(
    family_ids: tuple[str, ...], root: Path | None = None
) -> tuple[dict[str, tuple[str, ...]], str]:
    """Return registry-committed selectors required by each named family, or fail closed."""
    obligations, error = load_preventive_obligations_with_derived(root)
    if error:
        return {}, error
    required: dict[str, set[str]] = {}
    for obligation in obligations:
        families = set(obligation["families"])
        for family_id in set(family_ids) & families:
            required.setdefault(family_id, set()).update(obligation["selectors"])
    return {family_id: tuple(sorted(selectors)) for family_id, selectors in required.items()}, ""


def required_preventive_selectors(family_ids: tuple[str, ...], root: Path | None = None) -> dict[str, tuple[str, ...]]:
    """Compatibility wrapper; callers that must fail closed use `preventive_selector_requirements`."""
    requirements, _error = preventive_selector_requirements(family_ids, root)
    return requirements


class WorkflowState(IntEnum):
    """Lifecycle stages, ordered. A stage is reached only if all earlier ones are."""

    UNVERIFIED = 0
    IMPLEMENTED = 1
    TESTED = 2
    PREFLIGHT_PASSED = 3
    PR_OPEN = 4
    REVIEWED = 5
    ZERO_OPEN_FINDINGS = 6
    ALL_CHECKS_GREEN = 7
    MERGE_READY = 8


ENFORCED_STATES: tuple[WorkflowState, ...] = tuple(
    state for state in WorkflowState if state is not WorkflowState.UNVERIFIED
)


class Verdict:
    CONFIRMED = "CONFIRMED"
    ADVANCED = "ADVANCED"
    DEMOTED = "DEMOTED"
    UNCLAIMED = "UNCLAIMED"


@dataclass(frozen=True)
class LocalEvidence:
    """Off-GitHub evidence an agent reports about its own working tree.

    This is itself an agent claim, so it is admissible only while GitHub has
    nothing to say -- that is, before an open PR exists. Once a PR is open, every
    state is decided from current GitHub state and these values are ignored
    entirely; otherwise a claim could be laundered into evidence.
    """

    changed_files: int = 0
    pytest_passed: bool = False
    preflight_passed: bool = False


@dataclass(frozen=True)
class Review:
    author: str
    state: str


@dataclass(frozen=True)
class PullRequestObservation:
    """Current GitHub state for the contribution under evaluation."""

    number: int
    is_open: bool
    head_sha: str
    author: str
    head_ref: str = ""
    base_ref: str = "main"
    base_sha: str = ""
    changed_files: int = 0
    changed_paths: tuple[str, ...] = ()
    # Whether `changed_paths` is the whole listing. `observe_pull_request()`
    # derives it by comparing GitHub's file entries against the PR's own
    # changed-file count; a caller supplying its own evidence asserts it.
    changed_paths_complete: bool = True
    draft: bool = False
    mergeable: bool | None = None
    reviews: tuple[Review, ...] = ()
    unresolved_review_threads: tuple[str, ...] = ()
    changes_requested: tuple[str, ...] = ()
    check_runs: tuple[dict[str, Any], ...] = ()
    governance_status: dict[str, Any] | None = None
    shared_open_prs: tuple[int, ...] = ()
    # Copilot F6 (PR #737): StaticReadinessObservation no longer defaults this to success, so every
    # caller must supply it explicitly. Fetched once in observe_pull_request() (like
    # governance_status) through the same trusted, authenticated, PR-bound, freshness-bounded reader
    # the live merge-readiness controller uses, so both observation builders below reuse one read.
    knowledge_receipt: tuple[str, str] = ("pending", "no Knowledge Receipt evidence supplied")

    def readiness_observation(self) -> readiness.StaticReadinessObservation:
        return readiness.StaticReadinessObservation(
            draft=self.draft,
            mergeable=self.mergeable,
            unresolved_review_threads=self.unresolved_review_threads,
            changes_requested=self.changes_requested,
            check_runs=self.check_runs,
            governance_status=self.governance_status,
            shared_open_prs=self.shared_open_prs,
            knowledge_receipt=self.knowledge_receipt,
        )

    def checks_only_observation(self) -> readiness.StaticReadinessObservation:
        """The same observation with every non-check blocker neutralised.

        Evaluating this through the canonical decision is what makes
        ALL_CHECKS_GREEN mean exactly what merge readiness means by it --
        including, since Issue #417, that a governance status of pending is a
        real dependency wait and not a green check -- without restating it.
        Knowledge Receipt evidence (Issue #527) is a real merge-blocking check, not a non-check
        blocker, so it is deliberately passed through here too, like governance_status, never
        neutralised to success.
        """

        return readiness.StaticReadinessObservation(
            draft=False,
            mergeable=True,
            unresolved_review_threads=(),
            changes_requested=(),
            check_runs=self.check_runs,
            governance_status=self.governance_status,
            shared_open_prs=(),
            knowledge_receipt=self.knowledge_receipt,
        )


def evaluate_task_scope(
    contract: TaskScopeContract | None,
    observation: PullRequestObservation | None,
    *,
    declared_task_id: str = "",
) -> StateFinding | None:
    """Compare assigned scope with the evidence, or None when nothing is assigned.

    Returning None means no contract was supplied and the gate is not engaged;
    IMPLEMENTED is then decided on its own evidence exactly as before.
    """

    state = WorkflowState.IMPLEMENTED
    if contract is None:
        return None

    def mismatch(reason: str) -> StateFinding:
        return StateFinding(state, False, SCOPE, f"{SCOPE_MISMATCH}: {reason}")

    incomplete = contract.incompleteness()
    if incomplete:
        return mismatch(incomplete)

    # An agent may state which task it is working on. That statement is checked
    # against the assignment; it never becomes the assignment.
    if declared_task_id and declared_task_id != contract.task_id:
        return mismatch(f"agent is working task {declared_task_id!r}, but the assigned task is {contract.task_id!r}")

    if observation is None or not observation.is_open:
        return mismatch(f"no open pull request to check against task {contract.task_id!r}")
    if not observation.head_ref:
        return mismatch("pull request evidence carries no head branch")
    if not observation.changed_paths:
        return mismatch("pull request evidence carries no changed paths to check against allowed scope")
    if not observation.changed_paths_complete:
        # A truncated listing is not evidence that the omitted files were in
        # scope, and the omitted one is exactly where a prohibited path would
        # hide.
        return mismatch(
            f"pull request file listing is incomplete ({len(observation.changed_paths)} path(s) for "
            f"{observation.changed_files} changed file(s)); scope cannot be established"
        )

    if not fnmatch(observation.head_ref, contract.branch_pattern):
        return mismatch(
            f"branch {observation.head_ref!r} does not match the assigned pattern {contract.branch_pattern!r}"
        )

    if observation.base_ref != contract.base_ref:
        return mismatch(f"base branch {observation.base_ref!r} is not the assigned base {contract.base_ref!r}")

    if contract.base_sha:
        if observation.base_sha != contract.base_sha:
            return mismatch(
                f"base commit {observation.base_sha[:10] or '(none)'} is not the assigned base "
                f"{contract.base_sha[:10]}"
            )
        base_detail = f"base pinned to {contract.base_sha[:10]}"
    elif not observation.base_sha:
        # The assignment pins the base branch rather than a commit, which is a
        # deliberate choice (see below). It still requires the evidence to exist:
        # an absent base commit is missing evidence, like an absent head branch.
        return mismatch("pull request evidence carries no base commit")
    else:
        base_detail = f"base branch {contract.base_ref} (assignment pins no commit)"

    prohibited = tuple(
        path
        for path in observation.changed_paths
        if any(path_matches_scope_entry(path, entry) for entry in contract.prohibited_paths)
    )
    if prohibited:
        return mismatch("prohibited path(s) changed: " + ", ".join(sorted(prohibited)))

    outside = tuple(
        path
        for path in observation.changed_paths
        if not any(path_matches_scope_entry(path, entry) for entry in contract.allowed_paths)
    )
    if outside:
        return mismatch("path(s) outside the assigned scope changed: " + ", ".join(sorted(outside)))

    return StateFinding(
        state,
        True,
        SCOPE,
        f"in scope for task {contract.task_id!r}: branch {observation.head_ref}, {base_detail}, "
        f"{len(observation.changed_paths)} changed path(s) within the assigned scope",
    )


@dataclass(frozen=True)
class StateFinding:
    state: WorkflowState
    established: bool
    authority: str
    detail: str

    @property
    def name(self) -> str:
        return self.state.name


@dataclass(frozen=True)
class WorkflowStateReport:
    derived: WorkflowState
    claimed: WorkflowState | None
    verdict: str
    findings: tuple[StateFinding, ...] = field(default_factory=tuple)

    @property
    def blocker(self) -> StateFinding | None:
        """The first stage the evidence does not support."""

        for finding in self.findings:
            if not finding.established:
                return finding
        return None

    @property
    def claim_upheld(self) -> bool:
        return self.verdict != Verdict.DEMOTED

    def as_dict(self) -> dict[str, Any]:
        blocker = self.blocker
        return {
            "derived_state": self.derived.name,
            "claimed_state": None if self.claimed is None else self.claimed.name,
            "verdict": self.verdict,
            "blocked_at": None if blocker is None else blocker.name,
            "blocked_because": None if blocker is None else blocker.detail,
            "states": [
                {
                    "state": finding.name,
                    "established": finding.established,
                    "authority": finding.authority,
                    "detail": finding.detail,
                }
                for finding in self.findings
            ],
        }

    def render(self) -> str:
        lines = [f"Derived workflow state: {self.derived.name}"]
        for finding in self.findings:
            mark = "PASS" if finding.established else "STOP"
            lines.append(f"  [{mark}] {finding.name} ({finding.authority}) — {finding.detail}")
        if self.claimed is not None:
            lines.append(f"Agent claim: {self.claimed.name} — {self.verdict}")
            if self.verdict == Verdict.DEMOTED:
                blocker = self.blocker
                because = "no supporting evidence" if blocker is None else f"{blocker.name}: {blocker.detail}"
                lines.append(f"  Claim rejected — current state is {self.derived.name}. Blocked at {because}")
        return "\n".join(lines)


def _check_conclusion(observation: PullRequestObservation, name: str) -> tuple[bool, str]:
    """Report whether one exact-head check succeeded, and why not when it did not.

    Anything other than a completed success -- missing, still running, failed,
    cancelled -- leaves the state unestablished.
    """

    head = observation.head_sha[:10]
    run = readiness.latest_check(list(observation.check_runs), name)
    if run is None:
        return False, f"{name} has not reported on head {head}"
    if run.get("status") != "completed":
        return False, f"{name} is still running on head {head}"
    conclusion = str(run.get("conclusion") or "")
    if conclusion == "success":
        return True, f"{name} succeeded on head {head}"
    return False, f"{name}={conclusion or 'no conclusion'} on head {head}"


def _implemented(
    observation: PullRequestObservation | None,
    local: LocalEvidence,
    scope: StateFinding | None,
) -> StateFinding:
    state = WorkflowState.IMPLEMENTED
    if scope is not None:
        # A scope contract was assigned. Whatever else the evidence shows, work
        # that does not match the assignment does not become IMPLEMENTED, and the
        # ordered derivation therefore stops before every later state.
        if not scope.established:
            return scope
        if observation is not None and observation.is_open and observation.changed_files <= 0:
            return StateFinding(state, False, GITHUB, f"PR #{observation.number} contains no changed files")
        return scope
    if observation is not None and observation.is_open:
        if observation.changed_files > 0:
            return StateFinding(
                state, True, GITHUB, f"PR #{observation.number} changes {observation.changed_files} file(s)"
            )
        return StateFinding(state, False, GITHUB, f"PR #{observation.number} contains no changed files")
    if local.changed_files > 0:
        return StateFinding(state, True, LOCAL, f"{local.changed_files} locally changed file(s), no PR open yet")
    return StateFinding(state, False, NONE, "no changed files reported and no open PR to read")


def _from_canonical_preflight(observation: PullRequestObservation, state: WorkflowState, subject: str) -> StateFinding:
    succeeded, detail = _check_conclusion(observation, CANONICAL_PREFLIGHT_CHECK)
    return StateFinding(state, succeeded, GITHUB, f"{subject}: {detail}" if succeeded else detail)


def _tested(observation: PullRequestObservation | None, local: LocalEvidence) -> StateFinding:
    state = WorkflowState.TESTED
    if observation is not None and observation.is_open:
        # The canonical preflight contains the Pytest gate, so a green exact-head
        # run is itself the test evidence.
        return _from_canonical_preflight(observation, state, "test gate ran inside the canonical preflight")
    if local.pytest_passed:
        return StateFinding(state, True, LOCAL, "local test run reported passing, no PR open yet")
    return StateFinding(state, False, NONE, "no passing test run reported and no open PR to read")


def _preflight_passed(observation: PullRequestObservation | None, local: LocalEvidence) -> StateFinding:
    state = WorkflowState.PREFLIGHT_PASSED
    if observation is not None and observation.is_open:
        return _from_canonical_preflight(observation, state, "canonical preflight")
    if local.preflight_passed:
        return StateFinding(state, True, LOCAL, "local canonical preflight reported passing, no PR open yet")
    return StateFinding(state, False, NONE, "no passing canonical preflight reported and no open PR to read")


def _pr_open(observation: PullRequestObservation | None) -> StateFinding:
    state = WorkflowState.PR_OPEN
    if observation is None:
        return StateFinding(state, False, NONE, "no pull request exists")
    if not observation.is_open:
        return StateFinding(state, False, GITHUB, f"PR #{observation.number} is not open")
    if observation.base_ref != "main":
        return StateFinding(
            state, False, GITHUB, f"PR #{observation.number} targets {observation.base_ref!r}, not 'main'"
        )
    draft_note = " (Draft)" if observation.draft else ""
    return StateFinding(state, True, GITHUB, f"PR #{observation.number} is open against main{draft_note}")


def _reviewed(observation: PullRequestObservation | None, review_required: bool) -> StateFinding:
    state = WorkflowState.REVIEWED
    if observation is None or not observation.is_open:
        return StateFinding(state, False, NONE, "no open pull request to carry a review")

    independent = tuple(
        review
        for review in observation.reviews
        if review.author and review.author != observation.author and review.state.upper() != "PENDING"
    )
    if independent:
        # Real review evidence always decides, whatever was declared about the
        # requirement: a waiver may excuse a missing review, never hide one.
        reviewers = ", ".join(sorted({review.author for review in independent}))
        return StateFinding(state, True, GITHUB, f"submitted review(s) by {reviewers}")

    if not review_required:
        return StateFinding(
            state,
            True,
            DECLARED,
            "no independent review; caller declared this change does not require one under the "
            "proportional-review rule in docs/DEVELOPMENT_GOVERNANCE.md",
        )

    return StateFinding(state, False, GITHUB, "no submitted review by anyone other than the PR author")


def _zero_open_findings(observation: PullRequestObservation | None) -> StateFinding:
    state = WorkflowState.ZERO_OPEN_FINDINGS
    if observation is None or not observation.is_open:
        return StateFinding(state, False, NONE, "no open pull request to carry review findings")
    if observation.unresolved_review_threads:
        count = len(observation.unresolved_review_threads)
        return StateFinding(state, False, GITHUB, f"{count} unresolved review thread(s) remain")
    if observation.changes_requested:
        who = ", ".join(observation.changes_requested)
        return StateFinding(state, False, GITHUB, f"current CHANGES_REQUESTED from: {who}")
    return StateFinding(state, True, GITHUB, "no unresolved review threads and no current CHANGES_REQUESTED")


def _all_checks_green(observation: PullRequestObservation | None) -> StateFinding:
    state = WorkflowState.ALL_CHECKS_GREEN
    if observation is None or not observation.is_open:
        return StateFinding(state, False, NONE, "no open pull request whose head can carry checks")
    decision = readiness.evaluate(observation.checks_only_observation())
    if decision.state == "success":
        required = ", ".join(readiness.REQUIRED_CHECKS)
        return StateFinding(state, True, GITHUB, f"green on head {observation.head_sha[:10]}: {required}")
    return StateFinding(state, False, GITHUB, decision.description)


def _merge_ready(observation: PullRequestObservation | None) -> StateFinding:
    state = WorkflowState.MERGE_READY
    if observation is None or not observation.is_open:
        return StateFinding(state, False, NONE, "no open pull request to evaluate for merge readiness")
    decision = readiness.evaluate(observation.readiness_observation())
    return StateFinding(state, decision.state == "success", GITHUB, decision.description)


def evaluate_workflow_state(
    *,
    observation: PullRequestObservation | None = None,
    local_evidence: LocalEvidence | None = None,
    claimed: WorkflowState | None = None,
    review_required: bool = True,
    scope_contract: TaskScopeContract | None = None,
    declared_task_id: str = "",
) -> WorkflowStateReport:
    """Derive the workflow state current evidence supports, and judge the claim.

    The claim is never an input to the derivation. It is compared with the
    derived state afterwards, so an agent cannot advance itself by asserting a
    state it has not reached.

    `review_required` is the one judgement this evaluator does not derive.
    `docs/DEVELOPMENT_GOVERNANCE.md` requires independent review for substantive
    changes and forbids forcing a small cleanup through the same review volume,
    and that is a judgement about changed behaviour rather than anything GitHub
    reports. It defaults to required, so the fail-closed direction is the
    default, and it can only ever excuse a *missing* review: it cannot suppress
    a real one, and it reaches no other state -- unresolved threads and current
    `CHANGES_REQUESTED` still block at ZERO_OPEN_FINDINGS.

    `scope_contract` is the assigned starting scope. When one is supplied, work
    that does not match it never reaches IMPLEMENTED, so no later state is
    reachable either. When none is supplied the gate is not engaged and
    IMPLEMENTED is decided on its own evidence, unchanged.
    """

    local = local_evidence or LocalEvidence()
    scope = evaluate_task_scope(scope_contract, observation, declared_task_id=declared_task_id)
    findings = (
        _implemented(observation, local, scope),
        _tested(observation, local),
        _preflight_passed(observation, local),
        _pr_open(observation),
        _reviewed(observation, review_required),
        _zero_open_findings(observation),
        _all_checks_green(observation),
        _merge_ready(observation),
    )

    derived = WorkflowState.UNVERIFIED
    for finding in findings:
        if not finding.established:
            break
        derived = finding.state

    if claimed is None:
        verdict = Verdict.UNCLAIMED
    elif claimed > derived:
        verdict = Verdict.DEMOTED
    elif claimed < derived:
        verdict = Verdict.ADVANCED
    else:
        verdict = Verdict.CONFIRMED

    return WorkflowStateReport(derived=derived, claimed=claimed, verdict=verdict, findings=findings)


def parse_state(value: str) -> WorkflowState:
    try:
        return WorkflowState[value.strip().upper()]
    except KeyError:
        names = ", ".join(state.name for state in ENFORCED_STATES)
        raise argparse.ArgumentTypeError(f"unknown workflow state {value!r}; expected one of: {names}") from None


def submitted_reviews(pr_number: int) -> tuple[Review, ...]:
    reviews: list[Review] = []
    for review in readiness.paged(f"pulls/{pr_number}/reviews"):
        if not isinstance(review, dict):
            continue
        author = str((review.get("user") or {}).get("login") or "").strip()
        state = str(review.get("state") or "").upper()
        if not author or not state:
            continue
        reviews.append(Review(author=author, state=state))
    return tuple(reviews)


def changed_paths(pr_number: int) -> tuple[tuple[str, ...], int]:
    """Every path this PR touches, plus the number of file entries GitHub returned.

    A rename reports the destination in `filename` and the source in
    `previous_filename`. Both are paths the PR modifies, so a rename out of a
    prohibited directory into an allowed one must not read as an allowed change.

    The entry count is returned so the caller can tell a complete listing from a
    truncated one: GitHub caps this endpoint, and a partial listing is not
    evidence that the omitted files were in scope.
    """

    paths: list[str] = []
    entries = 0
    for item in readiness.paged(f"pulls/{pr_number}/files"):
        if not isinstance(item, dict):
            continue
        entries += 1
        for key in ("filename", "previous_filename"):
            value = str(item.get(key) or "").strip()
            if value and value not in paths:
                paths.append(value)
    return tuple(paths), entries


def observe_pull_request(pr_number: int) -> PullRequestObservation | None:
    """Read the current GitHub state for one PR."""

    pr = readiness.request_json("GET", f"pulls/{pr_number}")
    if not isinstance(pr, dict) or not pr.get("number"):
        return None

    head_sha = str((pr.get("head") or {}).get("sha") or "").strip()
    is_open = str(pr.get("state") or "") == "open"
    if not is_open or not head_sha:
        return PullRequestObservation(
            number=int(pr["number"]),
            is_open=False,
            head_sha=head_sha,
            author=str((pr.get("user") or {}).get("login") or ""),
            head_ref=str((pr.get("head") or {}).get("ref") or ""),
            base_ref=str((pr.get("base") or {}).get("ref") or ""),
            base_sha=str((pr.get("base") or {}).get("sha") or ""),
        )

    observed_paths, path_entries = changed_paths(pr_number)
    changed_file_count = int(pr.get("changed_files") or 0)

    return PullRequestObservation(
        number=int(pr["number"]),
        is_open=True,
        head_sha=head_sha,
        author=str((pr.get("user") or {}).get("login") or ""),
        head_ref=str((pr.get("head") or {}).get("ref") or ""),
        base_ref=str((pr.get("base") or {}).get("ref") or ""),
        base_sha=str((pr.get("base") or {}).get("sha") or ""),
        changed_files=changed_file_count,
        changed_paths=observed_paths,
        changed_paths_complete=path_entries >= changed_file_count,
        draft=bool(pr.get("draft")),
        mergeable=pr.get("mergeable"),
        reviews=submitted_reviews(pr_number),
        unresolved_review_threads=readiness.unresolved_review_threads(pr_number),
        changes_requested=readiness.changes_requested_reviewers(pr_number),
        check_runs=tuple(readiness.all_check_runs(head_sha)),
        governance_status=readiness.latest_status(head_sha, readiness.GOVERNANCE_CONTEXT),
        shared_open_prs=tuple(number for number in readiness.open_prs_for_head(head_sha) if number != int(pr_number)),
        knowledge_receipt=readiness.knowledge_receipt_check_state(head_sha, int(pr_number)),
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="hunter_workflow_state",
        description="Derive an agent's workflow state from current GitHub state and judge its claim.",
    )
    parser.add_argument(
        "--pr",
        type=int,
        default=None,
        help="pull request number to evaluate; omit before the PR exists to evaluate local evidence only",
    )
    parser.add_argument(
        "--claim",
        type=parse_state,
        default=None,
        help="workflow state the agent claims to have reached",
    )
    parser.add_argument(
        "--changed-files",
        type=int,
        default=0,
        help="locally changed file count (used only when no open PR exists)",
    )
    parser.add_argument(
        "--local-tests-passed",
        action="store_true",
        help="agent reports a passing local test run (used only when no open PR exists)",
    )
    parser.add_argument(
        "--local-preflight-passed",
        action="store_true",
        help="agent reports a passing local canonical preflight (used only when no open PR exists)",
    )
    parser.add_argument(
        "--review-not-required",
        action="store_true",
        help=(
            "declare that this change does not require independent review under the proportional-review "
            "rule; excuses a missing review only, and never suppresses one that exists"
        ),
    )
    parser.add_argument(
        "--scope-contract",
        type=Path,
        default=None,
        help=(
            "path to the assigned TaskScopeContract as JSON; when supplied, work that does not match "
            "the assignment never reaches IMPLEMENTED"
        ),
    )
    parser.add_argument(
        "--task",
        default="",
        help="task/issue identifier the agent states it is working on; checked against the contract",
    )
    parser.add_argument("--json", action="store_true", help="emit the report as JSON")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    # Everything that can fail belongs inside this guard. Exit 1 already means
    # "claim demoted", so letting an evaluation or rendering error reach the
    # interpreter would make a crash indistinguishable from a rejected claim.
    try:
        scope_contract = None
        if args.scope_contract is not None:
            scope_contract = TaskScopeContract.from_dict(json.loads(args.scope_contract.read_text(encoding="utf-8")))

        observation = None
        if args.pr is not None:
            # Without --pr there is nothing to read: that is the pre-PR case,
            # where no PR number exists to supply and GitHub has nothing to say.
            observation = observe_pull_request(args.pr)

        report = evaluate_workflow_state(
            observation=observation,
            local_evidence=LocalEvidence(
                changed_files=args.changed_files,
                pytest_passed=args.local_tests_passed,
                preflight_passed=args.local_preflight_passed,
            ),
            claimed=args.claim,
            review_required=not args.review_not_required,
            scope_contract=scope_contract,
            declared_task_id=args.task,
        )
        rendered = json.dumps(report.as_dict(), indent=2) if args.json else report.render()
    except readiness.transport.GitHubUnavailable as exc:
        print(f"Workflow-state infrastructure unavailable: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:
        print(f"Workflow-state evaluation failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2

    print(rendered)
    return 0 if report.claim_upheld else 1


if __name__ == "__main__":
    raise SystemExit(main())
