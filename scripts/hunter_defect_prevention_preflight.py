from __future__ import annotations

import argparse
import ast
import configparser
import hashlib
import importlib.util
import inspect
import json
import os
import re
import shlex
import stat
import subprocess
import tomllib
from collections.abc import Mapping
from importlib import metadata
from pathlib import Path
from typing import Any, Literal

import hunter_connector_write_ingress as ingress
import hunter_pre_ready_review as pre_ready
import hunter_writer_provenance as provenance
from hunter_workflow_state import path_matches_scope_entry

ROOT = (
    Path(os.environ["HUNTER_TRUSTED_VALIDATION_ROOT"]).resolve()
    if "HUNTER_TRUSTED_VALIDATION_ROOT" in os.environ
    else Path(__file__).resolve().parents[1]
)
REQUIRED_PREFLIGHT_GATES = (
    "Architecture Index Guard",
    "Artifact Guard",
    "Defect Prevention Guard",
    "Ruff",
    "Black",
    "Mypy",
    "Pytest",
)
TRUSTED_CANDIDATE_QUALITY_GATES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("Architecture Index Guard", ("python", "scripts/hunter_architecture_index_preflight.py")),
    ("Artifact Guard", ("python", "scripts/hunter_artifact_preflight.py")),
    ("Defect Prevention Guard", ("python", "scripts/hunter_defect_prevention_preflight.py")),
    ("Ruff", ("ruff", "check", ".")),
    ("Black", ("black", "--check", "--diff", ".")),
    ("Mypy", ("mypy",)),
    ("Pytest", ("pytest",)),
)
#: Issue #419: how the trusted default-branch lane distributes the candidate
#: suite across worker processes. Distribution controls only -- they change how
#: the suite is spread, never which tests are selected -- so the parallel proof
#: and the serial proof cover exactly the same tests. The gate commands above are
#: unchanged by parallelism: the lane is declared by the trusted workflow as
#: PYTEST_ADDOPTS, so the executed command line stays byte-identical and proof
#: scope cannot drift with it.
TRUSTED_PARALLEL_LANE: tuple[str, ...] = ("-n", "auto", "--dist", "loadfile")
#: The distribution the trusted default branch installs to honour that lane, and
#: the plugin it registers. Both are checked: an importable module with no
#: resolvable distribution is not a provisioned dependency, and a resolvable
#: distribution that will not import cannot register the options either.
TRUSTED_PARALLEL_RUNNER_DISTRIBUTION = "pytest-xdist"
TRUSTED_PARALLEL_RUNNER_PLUGIN = "xdist"
#: Where pytest reads a project's own ``addopts`` from. All four are checked:
#: a rule that covered only ``pyproject.toml`` would be satisfied by moving the
#: declaration one file sideways.
CANDIDATE_PYTEST_CONFIG_SOURCES: tuple[str, ...] = ("pyproject.toml", "pytest.ini", "tox.ini", "setup.cfg")
#: Options a candidate may not put in its own ``addopts``, because the trusted
#: controller executes that configuration when it validates the candidate. The
#: worker options would demand a runner of an environment the candidate does not
#: provision (DFF-017); the selection options would quietly narrow the very suite
#: the trusted proof is supposed to be a proof of. Everything else -- reporting,
#: strictness, durations -- is the candidate's business and stays allowed.
FORBIDDEN_CANDIDATE_ADDOPTS: tuple[str, ...] = (
    "--collect-only",
    "--help",
    "--version",
    "--markers",
    "--fixtures",
    "--fixtures-per-test",
    "-h",
    "--co",
    "--deselect",
    "--dist",
    "--exitfirst",
    "--failed-first",
    "--ff",
    "--ignore",
    "--ignore-glob",
    "--last-failed",
    "--lf",
    "--maxfail",
    "--new-first",
    "--nf",
    "--numprocesses",
    "--stepwise",
    "--sw",
    "-k",
    "-m",
    "-n",
    "-x",
)
#: Short options whose value may be attached rather than separated (``-nauto``).
_ATTACHABLE_SHORT_ADDOPTS: tuple[str, ...] = ("-k", "-m", "-n")
REGISTRY_PATH = ROOT / "docs" / "DEFECT_REGISTRY.json"
LIFECYCLE_PATH = ROOT / "docs" / "DEFECT_PREVENTION_LIFECYCLE.json"
WRITE_POLICY_PATH = ROOT / "docs" / "CODE_WRITE_POLICY.json"
REVIEWER_DISPOSITIONS_PATH = ROOT / "docs" / "REVIEWER_FINDING_DISPOSITIONS.json"
BACKFILL_PATH = ROOT / "docs" / "HISTORICAL_DEFECT_BACKFILL.json"
BINDING_FIELD = provenance.BINDING_FIELD
# The properties that make owner recovery a recovery rather than a mixed-writer
# allowance. They are checked as an exact set so that deleting one, renaming one,
# or flipping one to false is a preflight failure rather than a subtle widening.
REQUIRED_BOUNDARY_PROPERTIES = frozenset(
    {
        "boundary_commit_authored_and_committed_by_owner",
        "boundary_signing_key_bound_to_owner",
        "departed_writer_already_authorization_bound",
        "recovery_writer_is_repository_owner",
        "previous_epoch_single_writer",
        "previous_epoch_not_reattributed",
        "recovery_epoch_single_writer",
        "boundary_pins_exact_parent_sha",
        "boundary_count_bounded_to_one",
        "unknown_signing_key_refused",
    }
)
REQUIRED_FORBIDDEN_RECOVERIES = frozenset(
    {
        "agent_to_agent",
        "unauthorized_writer",
        "unknown_key",
        "second_writer_after_takeover",
        "multiple_boundaries_in_range",
        "boundary_at_first_commit",
        "historical_reattribution",
        "undeclared_or_inferred_boundary",
    }
)
# Files that define or bind the connector write ingress itself. If the grant let a
# connector rewrite these, the ingress could widen its own boundary, so the grant
# is invalid unless its prohibited scope covers every one of them.
CONNECTOR_AUTHORIZATION_RECEIPT_PATH = ".hunter/connector-write-authorization.json"
MUST_BE_PROHIBITED_FROM_CONNECTOR_WRITES = (
    ".githooks/pre-push",
    ".github/workflows/ci.yml",
    ".github/workflows/hunter-trusted-preflight-upgrade.yml",
    "scripts/hunter_pr_preflight.py",
    "scripts/hunter_connector_write_ingress.py",
    "scripts/hunter_governance_review_v2.py",
    "docs/CODE_WRITE_POLICY.json",
)
EXPECTED_STAGES = (
    "recorded",
    "regression-tested",
    "locally-enforced",
    "hosted-enforced",
    "merge-enforced",
    "prevented",
)

VALIDATED_CLASSIFICATIONS = frozenset(
    {
        "new_systemic_defect",
        "recurrence",
        "duplicate",
        "isolated_non_automatable",
    }
)
VALIDATED_RESOLUTION_STATES = frozenset({"unresolved", "resolved"})
BACKFILL_CLASSIFICATIONS = frozenset(
    {
        "confirmed",
        "duplicate",
        "false-positive",
        "style-non-defect",
        "obsolete",
        "infra-transient",
        "unknown",
    }
)
BACKFILL_STATUSES = frozenset({"guarded", "needs-guard", "duplicate", "false-positive", "obsolete"})
BACKFILL_SEVERITIES = frozenset({"P0", "P1", "P2", "P3", "none"})
REQUIRED_ENFORCEMENT_FIELDS = ("local", "hosted", "merge", "recurrence")
ALLOWED_CODE_WRITE_PATHS = frozenset(
    {
        "local_git_push",
        "github_contents_api",
        "github_git_data_api",
        "api_only_agents",
        "issue_agent_publisher",
        "issue_agent_state_ledger",
    }
)
VALIDATION_STAGE_CONTRACT_PATH = ROOT / "docs" / "VALIDATION_STAGE_CONTRACT.json"
#: ADR 0037 D6 / Retirement Plan 2.4 (OD-3): the only operation the Issue-agent publisher may perform.
ISSUE_AGENT_PUBLISHER_OPERATION = {
    "create_only": True,
    # ADR 0039 L7 (RD-5): a finding-driven remediation of the publisher's own PR branch fast-forwards that
    # branch from the exact bound head under that head's exact `--force-with-lease`. Anything else -- a force,
    # a delete, a tag, a PR write, or a different `update` spelling -- is refused.
    "update": "fast-forward-from-bound-head",
    "force": False,
    "delete": False,
    "tag": False,
    "pull_request": False,
}
#: ADR 0037 D6: the one permission the publisher token may carry; `workflows` must stay absent.
ISSUE_AGENT_PUBLISHER_TOKEN = {"repository_scope": "this-repository", "contents": "write", "workflows": False}
#: ADR 0037 D1/D6: the one canonical actor allowed to publish (the lifecycle workflow's publish job).
ISSUE_AGENT_PUBLISHER_ACTOR = {
    "workflow_path": ".github/workflows/hunter-issue-agent-trigger.yml",
    "job": "publish",
    "environment": "hunter-issue-agent-publisher",
    "ref": "refs/heads/main",
    "run_attempt": 1,
}
#: Owner decision OD-2a: the canonical verified signer of Issue-agent candidates.
ISSUE_AGENT_PUBLISHER_WRITER = "fafa33"
#: ADR 0037 D6 / state machine spec section 2: issue-<n>-<first 16 hex of the authorization identity>.
ISSUE_AGENT_PUBLISHER_TARGET_REF = {
    "prefix": "refs/heads/issue-",
    "issue_binding": True,
    "authorization_digest_hex_length": 16,
}
#: ADR 0037 D2a: the ruleset-anchored, forward-only ledger namespace.
ISSUE_AGENT_STATE_LEDGER_PREFIX = "refs/heads/hunter-state/v1/"
ISSUE_AGENT_STATE_LEDGER_OPERATION = {"fast_forward_append_only": True, "force": False, "delete": False}
ISSUE_AGENT_STATE_LEDGER_ANCHOR_RULES = frozenset({"deletion", "non_fast_forward"})


def _load_object(path: Path) -> dict[str, Any]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"{path.name} must contain a JSON object")
    return data


def _is_non_empty_str(val: Any) -> bool:
    return isinstance(val, str) and bool(val.strip())


ReferenceRole = Literal["guard", "test"]
ReferenceSymbol = ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef


def _find_reference_symbol(tree: ast.Module, selector_parts: tuple[str, ...]) -> ReferenceSymbol | None:
    body = tree.body
    selected: ReferenceSymbol | None = None
    for index, name in enumerate(selector_parts):
        selected = next(
            (
                node
                for node in body
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node.name == name
            ),
            None,
        )
        if selected is None:
            return None
        if index < len(selector_parts) - 1:
            if not isinstance(selected, ast.ClassDef):
                return None
            body = selected.body
    return selected


def _validate_reference_target(ref_str: str, *, role: ReferenceRole) -> str | None:
    """Statically validate one repository-local guard or pytest target reference."""
    if "::" not in ref_str:
        return "reference must use '<repo-relative-python-path>::<explicit-selector>'"

    file_part, selector = ref_str.split("::", 1)
    file_part = file_part.strip()
    selector = selector.strip()
    if not file_part:
        return "reference path must be non-empty"
    if not selector:
        return "reference selector must be non-empty"

    selector_parts = tuple(part.strip() for part in selector.split("::"))
    if any(not part or not part.isidentifier() for part in selector_parts):
        return f"selector {selector!r} must contain non-empty Python identifiers separated by '::'"

    relative_path = Path(file_part)
    if relative_path.is_absolute():
        return f"path {file_part!r} must be repository-relative"
    if ".." in relative_path.parts:
        return f"path {file_part!r} must not contain '..' traversal"
    if relative_path.suffix != ".py":
        return f"file {file_part!r} must be a Python file"

    resolved_root = ROOT.resolve()
    try:
        target_path = (resolved_root / relative_path).resolve(strict=True)
    except FileNotFoundError:
        return f"file {file_part!r} does not exist"
    except (OSError, RuntimeError) as exc:
        return f"failed to resolve file {file_part!r}: {exc}"

    try:
        resolved_relative_path = target_path.relative_to(resolved_root)
    except ValueError:
        return f"file {file_part!r} resolves outside the repository root"

    if not target_path.is_file():
        return f"file {file_part!r} is not a regular file"

    lexical_is_test = bool(relative_path.parts) and relative_path.parts[0] == "tests"
    resolved_is_test = bool(resolved_relative_path.parts) and resolved_relative_path.parts[0] == "tests"
    if role == "guard" and (lexical_is_test or resolved_is_test):
        return f"guard reference {file_part!r} must not target the tests tree"
    if role == "test":
        if not lexical_is_test or not resolved_is_test:
            return f"test reference {file_part!r} must target the tests tree"
        if not (relative_path.name.startswith("test_") or relative_path.name.endswith("_test.py")):
            return f"test reference {file_part!r} must use a pytest-discoverable filename"

    try:
        tree = ast.parse(target_path.read_text(encoding="utf-8"), filename=file_part)
    except (OSError, UnicodeError, SyntaxError, ValueError) as exc:
        return f"failed to parse AST for {file_part!r}: {exc}"

    selected = _find_reference_symbol(tree, selector_parts)
    if selected is None:
        return f"symbol {selector!r} not found in {file_part!r}"

    if role == "test":
        if len(selector_parts) == 1:
            if not isinstance(selected, (ast.FunctionDef, ast.AsyncFunctionDef)) or not selected.name.startswith(
                "test_"
            ):
                return f"selector {selector!r} is not a pytest test function"
        elif len(selector_parts) == 2:
            class_name, method_name = selector_parts
            test_class = _find_reference_symbol(tree, (class_name,))
            if (
                not isinstance(test_class, ast.ClassDef)
                or not class_name.startswith("Test")
                or any(
                    isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == "__init__"
                    for node in test_class.body
                )
                or not isinstance(selected, (ast.FunctionDef, ast.AsyncFunctionDef))
                or not method_name.startswith("test_")
            ):
                return f"selector {selector!r} is not a pytest Test*::test_* target"
        else:
            return f"selector {selector!r} is not a supported pytest test target"

    return None


def _mapped_family_title_errors(
    finding_id: Any, mapped_id: str, finding: Mapping[str, Any], registry_families: Mapping[str, Any]
) -> list[str]:
    """ADR 0039 L6 (RD-3): a disposition mapped to a canonical family must name that family's own title.

    A promoted finding is written by trusted plumbing from the registry, so its class can be checked against
    the registry rather than trusted. That closes the one field a machine-written disposition could otherwise
    use to claim a different defect class than the one it was proven against.
    """

    family = registry_families.get(mapped_id)
    if family is None:
        return []
    title = family.get("title")
    if not _is_non_empty_str(title) or finding.get("mapped_defect_class") != title:
        return [f"{finding_id}: mapped family {mapped_id} requires mapped_defect_class to be its canonical title"]
    return []


def validate_reviewer_finding_dispositions() -> list[str]:
    errors: list[str] = []
    if not REVIEWER_DISPOSITIONS_PATH.is_file():
        return ["REVIEWER_FINDING_DISPOSITIONS.json is missing"]

    dispositions = _load_object(REVIEWER_DISPOSITIONS_PATH)
    if dispositions.get("version") != 1:
        errors.append("REVIEWER_FINDING_DISPOSITIONS version must be 1")

    findings = dispositions.get("findings")
    if not isinstance(findings, list):
        return errors + ["REVIEWER_FINDING_DISPOSITIONS findings must be a list"]

    registry = _load_object(REGISTRY_PATH)
    registry_defects = {
        defect["id"]: defect
        for defect in registry.get("defects", [])
        if isinstance(defect, dict) and isinstance(defect.get("id"), str)
    }
    # ADR 0039 L6 (RD-3): a proven remediation maps to a canonical *family* as readily as to a legacy defect.
    registry_families = {
        family["id"]: family
        for family in registry.get("families", [])
        if isinstance(family, dict) and isinstance(family.get("id"), str)
    }
    mapped_targets = {**registry_defects, **registry_families}

    lifecycle = _load_object(LIFECYCLE_PATH)
    explicit_enforcement = lifecycle.get("explicit_enforcement", {})

    finding_ids: set[str] = set()

    for index, finding in enumerate(findings):
        if not isinstance(finding, dict):
            errors.append(f"finding #{index} must be an object")
            continue

        finding_id = finding.get("id")
        if not _is_non_empty_str(finding_id):
            errors.append(f"finding #{index} has invalid id")
            continue
        if finding_id in finding_ids:
            errors.append(f"duplicate finding id: {finding_id}")
        finding_ids.add(finding_id)

        source = finding.get("source_provenance")
        if not isinstance(source, dict) or not _is_non_empty_str(source.get("reviewer")):
            errors.append(f"{finding_id}: source_provenance must be an object with a reviewer")

        val_state = finding.get("validation_state")
        if val_state not in {"validated", "unvalidated", "rejected"}:
            errors.append(f"{finding_id}: unknown validation_state {val_state!r}")
            continue

        if val_state != "validated":
            continue

        classification = finding.get("classification")
        if classification not in VALIDATED_CLASSIFICATIONS:
            errors.append(
                f"{finding_id}: validated finding requires classification in {sorted(VALIDATED_CLASSIFICATIONS)}"
            )

        res_state = finding.get("resolution_state")
        if res_state not in VALIDATED_RESOLUTION_STATES:
            errors.append(f"{finding_id}: resolution_state must be one of {sorted(VALIDATED_RESOLUTION_STATES)}")
            continue

        if res_state == "unresolved":
            errors.append(f"{finding_id}: validated substantive reviewer finding is unresolved")

        mapped_id = finding.get("mapped_defect_id")

        if classification == "duplicate":
            if not _is_non_empty_str(mapped_id):
                errors.append(f"{finding_id}: duplicate classification requires non-empty mapped_defect_id")
            elif mapped_id not in registry_defects:
                errors.append(f"{finding_id}: mapped_defect_id {mapped_id!r} not found in DEFECT_REGISTRY.json")

        elif classification == "recurrence":
            if not _is_non_empty_str(mapped_id):
                errors.append(f"{finding_id}: recurrence classification requires non-empty mapped_defect_id")
            elif mapped_id not in mapped_targets:
                errors.append(f"{finding_id}: mapped_defect_id {mapped_id!r} not found in DEFECT_REGISTRY.json")
            else:
                errors.extend(_mapped_family_title_errors(finding_id, mapped_id, finding, registry_families))
                enforcement_entry = explicit_enforcement.get(mapped_id, {})
                stage = enforcement_entry.get("state") if isinstance(enforcement_entry, dict) else None
                if stage in {"prevented", "merge-enforced"}:
                    evidence = finding.get("permanent_disposition_evidence")
                    guard_ref = finding.get("guard_reference")
                    test_ref = finding.get("test_reference")
                    if (
                        res_state != "resolved"
                        or not _is_non_empty_str(evidence)
                        or not _is_non_empty_str(guard_ref)
                        or not _is_non_empty_str(test_ref)
                    ):
                        errors.append(
                            f"{finding_id}: recurrence of {stage} defect {mapped_id} requires a resolved permanent disposition with non-empty string evidence, guard_reference, and test_reference"
                        )
                    else:
                        guard_err = _validate_reference_target(str(guard_ref), role="guard")
                        if guard_err:
                            errors.append(f"{finding_id}: invalid guard_reference {guard_ref!r}: {guard_err}")
                        test_err = _validate_reference_target(str(test_ref), role="test")
                        if test_err:
                            errors.append(f"{finding_id}: invalid test_reference {test_ref!r}: {test_err}")
        elif mapped_id is not None:
            # ADR 0039 L6: the promotion of a proven finding names its canonical family, so the mapped target
            # may be a family; the record must then carry that family's own title, never a restated claim.
            if not _is_non_empty_str(mapped_id) or mapped_id not in mapped_targets:
                errors.append(f"{finding_id}: mapped_defect_id {mapped_id!r} not found in DEFECT_REGISTRY.json")
            else:
                errors.extend(_mapped_family_title_errors(finding_id, mapped_id, finding, registry_families))

        if res_state == "resolved":
            if classification in {"new_systemic_defect", "duplicate", "recurrence"}:
                evidence = finding.get("permanent_disposition_evidence")
                if not _is_non_empty_str(evidence):
                    errors.append(
                        f"{finding_id}: resolved {classification} finding requires non-empty string permanent_disposition_evidence"
                    )

        if classification == "isolated_non_automatable":
            justification = finding.get("justification") or finding.get("permanent_disposition_evidence")
            bounded_control = finding.get("bounded_manual_control") or finding.get("permanent_disposition_evidence")
            if not _is_non_empty_str(justification):
                errors.append(f"{finding_id}: isolated_non_automatable finding requires explicit justification")
            if not _is_non_empty_str(bounded_control):
                errors.append(
                    f"{finding_id}: isolated_non_automatable finding requires bounded manual control statement"
                )
            if mapped_id and mapped_id in explicit_enforcement:
                stage = explicit_enforcement[mapped_id].get("state")
                if stage == "prevented":
                    errors.append(
                        f"{finding_id}: isolated_non_automatable finding cannot be falsely labeled prevented for defect {mapped_id}"
                    )

    return errors


# This digest is part of the trusted controller, independent of candidate records.
# Changing the accepted historical window requires review of this canonical pin.
TRUSTED_BACKFILL_MANIFEST_DIGEST = "891ca3fb246ecee536fb232d5fc69ae74dbd43a3554ff79a69aeff8e0d632b1c"


def historical_defect_digest(record: dict[str, Any]) -> str:
    fields = (
        "source_pr",
        "source_reference",
        "reviewer",
        "original_defect",
        "canonical_family",
        "dff_id",
        "classification",
        "severity",
        "status",
    )
    payload = {key: record.get(key) for key in fields}
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
    ).hexdigest()


def historical_manifest(records: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "version": 1,
        "expected_count": len(records),
        "record_ids": sorted(str(r.get("id")) for r in records),
        "confirmed_ids": sorted(str(r.get("id")) for r in records if r.get("classification") == "confirmed"),
        "family_ids": sorted({str(r.get("dff_id")) for r in records if r.get("classification") == "confirmed"}),
        "included_pull_requests": sorted({r.get("source_pr") for r in records}, key=str),
        "pins": {
            str(r.get("id")): {
                **{key: r.get(key) for key in ("source_pr", "dff_id", "classification", "severity", "status")},
                "defect_digest": historical_defect_digest(r),
            }
            for r in records
        },
    }


def _historical_manifest_errors(backfill: dict[str, Any]) -> list[str]:
    manifest = backfill.get("manifest")
    if not isinstance(manifest, dict):
        return ["historical backfill manifest is missing or malformed"]
    errors = []
    digest = hashlib.sha256(json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    if digest != TRUSTED_BACKFILL_MANIFEST_DIGEST:
        errors.append("historical manifest differs from the trusted canonical manifest digest")
    records = backfill.get("records", [])
    expected = historical_manifest([r for r in records if isinstance(r, dict)])
    for key, value in expected.items():
        if manifest.get(key) != value:
            errors.append(f"historical manifest {key} mismatch: expected {manifest.get(key)!r}, found {value!r}")
    return errors


def _family_has_machine_gate(family: dict[str, Any]) -> bool:
    prevention = family.get("prevention", {})
    applicability = family.get("applicability", {})
    if not isinstance(prevention, dict) or not isinstance(applicability, dict):
        return False
    if prevention.get("boundary") not in MACHINE_BOUNDARIES:
        return False
    if family.get("lifecycle") not in {"locally-enforced", "hosted-enforced", "prevented"}:
        return False
    scopes = applicability.get("changed_paths")
    if not isinstance(scopes, list) or not scopes or not all(isinstance(p, str) and p.strip() for p in scopes):
        return False
    reference = prevention.get("guard_reference")
    if not isinstance(reference, str) or _validate_reference_target(reference, role="guard"):
        return False
    # A resolvable function alone does not prove that a gate invokes it for this family.
    binding = (family.get("id"), prevention.get("boundary"), reference)
    caller = MACHINE_FAMILY_BINDINGS.get(binding)
    if not caller or _validate_reference_target(caller, role="guard"):
        return False
    path, selector = caller.split("::")
    tree = ast.parse((ROOT / path).read_text(encoding="utf-8"))
    function = next(
        (n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == selector), None
    )
    callee = reference.split("::")[-1]
    return function is not None and any(
        isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == callee for n in ast.walk(function)
    )


# Audited invocation boundaries. Unknown or merely declared boundaries count as gaps.
MACHINE_FAMILY_BINDINGS: dict[tuple[str, str, str], str] = {
    (
        "DFF-012",
        "local-pre-push",
        "scripts/hunter_pre_push.py::_validate_receipt_freshness",
    ): "scripts/hunter_pre_push.py::enforce_pre_push",
    (
        "DFF-013",
        "hosted-gate",
        "scripts/hunter_governance_review_v2.py::verify_pre_ready_hostile_review",
    ): "scripts/hunter_governance_review_v2.py::candidate_admission",
    (
        "DFF-015",
        "local-pre-push",
        "scripts/hunter_defect_prevention_preflight.py::validate_recurring_defect_families",
    ): "scripts/hunter_defect_prevention_preflight.py::validate_defect_prevention_lifecycle",
    (
        "DFF-024",
        "local-pre-push",
        "scripts/hunter_defect_prevention_preflight.py::validate_review_after_remediation_boundary",
    ): "scripts/hunter_defect_prevention_preflight.py::validate_defect_prevention_lifecycle",
    (
        "DFF-093",
        "local-pre-push",
        "scripts/hunter_ci_impact.py::execute_obligations",
    ): "scripts/hunter_ci_impact.py::enforce_preventive_obligations",
}


def historical_backfill_coverage(
    *, backfill: dict[str, Any] | None = None, registry: dict[str, Any] | None = None
) -> dict[str, int]:
    """Deterministic zero-recurrence coverage report over the curated backfill.

    Every confirmed historical defect must be guarded across all four layers --
    canonical family entry, regression coverage, applicability selector, and an
    enforcement gate -- and every duplicate must map to a family some confirmed
    record already guards. Records excluded from coverage (false positives,
    style findings, obsolete or transient dispositions) are reported separately
    so the audit trail cannot be mistaken for protection.
    """
    backfill = _load_object(BACKFILL_PATH) if backfill is None else backfill
    registry = _load_object(REGISTRY_PATH) if registry is None else registry

    records = backfill.get("records") if isinstance(backfill, dict) else []
    records = [record for record in records if isinstance(record, dict)]

    confirmed = [record for record in records if record.get("classification") == "confirmed"]
    duplicates = [record for record in records if record.get("classification") == "duplicate"]
    excluded_records = len(records) - len(confirmed) - len(duplicates)

    confirmed_families = sorted(
        {record.get("dff_id") for record in confirmed if _is_non_empty_str(record.get("dff_id"))}
    )
    families_by_id: dict[str, dict[str, Any]] = {}
    if isinstance(registry, dict):
        raw_families = registry.get("families")
        if isinstance(raw_families, list):
            families_by_id = {
                family["id"]: family
                for family in raw_families
                if isinstance(family, dict) and isinstance(family.get("id"), str)
            }

    def family(identifier: str) -> dict[str, Any]:
        return families_by_id.get(identifier, {})

    families_with_regression = sum(
        1 for identifier in confirmed_families if family(identifier).get("regression_evidence")
    )
    families_with_selector = sum(
        1 for identifier in confirmed_families if family(identifier).get("applicability", {}).get("changed_paths")
    )
    families_with_gate = sum(1 for identifier in confirmed_families if _family_has_machine_gate(family(identifier)))

    guarded_confirmed = sum(1 for record in confirmed if record.get("status") == "guarded")
    confirmed_family_set = set(confirmed_families)
    duplicates_mapped = sum(1 for record in duplicates if record.get("dff_id") in confirmed_family_set)

    return {
        "confirmed_records": len(confirmed),
        "guarded_records": guarded_confirmed,
        "needs_guard_records": len(confirmed) - guarded_confirmed,
        "confirmed_families": len(confirmed_families),
        "families_with_regression": families_with_regression,
        "families_without_regression": len(confirmed_families) - families_with_regression,
        "families_with_selector": families_with_selector,
        "families_without_selector": len(confirmed_families) - families_with_selector,
        "families_with_gate": families_with_gate,
        "families_without_gate": len(confirmed_families) - families_with_gate,
        "duplicates_mapped": duplicates_mapped,
        "duplicates_unmapped": len(duplicates) - duplicates_mapped,
        "excluded_records": excluded_records,
    }


def validate_historical_defect_backfill() -> list[str]:
    """Structurally validate the machine-readable historical defect backfill.

    The backfill is the classified record of the historical reviewer-finding
    window that established the recurring-defect families: every confirmed real
    defect carries its canonical family, its fix, its regression test, its
    applicability selector and its enforcement gate, and no confirmed defect may
    remain unguarded. A duplicate must map to the one family a confirmed record
    already guards, and records excluded from coverage (false positives, style
    findings, obsolete or transient dispositions) must not point at a family, so
    catalogue drift cannot silently unguard a confirmed historical defect.
    """
    errors: list[str] = []
    if not BACKFILL_PATH.is_file():
        return ["HISTORICAL_DEFECT_BACKFILL.json is missing"]

    backfill = _load_object(BACKFILL_PATH)
    if backfill.get("version") != 1:
        errors.append("HISTORICAL_DEFECT_BACKFILL version must be 1")

    window = backfill.get("window")
    window_prs: list[int] = []
    if not isinstance(window, dict):
        errors.append("HISTORICAL_DEFECT_BACKFILL must declare a window object")
    else:
        pull_requests = window.get("pull_requests")
        if not isinstance(pull_requests, list) or not all(
            isinstance(number, int) and number > 0 for number in pull_requests
        ):
            errors.append("HISTORICAL_DEFECT_BACKFILL window pull_requests must be a list of positive integers")
        else:
            window_prs = pull_requests

    records = backfill.get("records")
    if not isinstance(records, list):
        return errors + ["HISTORICAL_DEFECT_BACKFILL records must be a list"]

    errors.extend(_historical_manifest_errors(backfill))

    registry = _load_object(REGISTRY_PATH)
    families_by_id: dict[str, dict[str, Any]] = {}
    if isinstance(registry, dict) and isinstance(registry.get("families"), list):
        families_by_id = {
            family["id"]: family
            for family in registry["families"]
            if isinstance(family, dict) and isinstance(family.get("id"), str)
        }

    seen: set[str] = set()

    for index, record in enumerate(records):
        if not isinstance(record, dict):
            errors.append(f"backfill record #{index} must be an object")
            continue

        record_id = record.get("id")
        if not _is_non_empty_str(record_id):
            errors.append(f"backfill record #{index} has invalid id")
            continue
        if not BACKFILL_RECORD_ID_PATTERN.match(record_id):
            errors.append(f"backfill record #{index} id {record_id!r} must match HBF-NNN")
            continue
        if record_id in seen:
            errors.append(f"duplicate record id: {record_id}")
        seen.add(record_id)

        source_pr = record.get("source_pr")
        if not isinstance(source_pr, int) or source_pr <= 0:
            errors.append(f"{record_id}: source_pr must be a positive integer")
        elif window_prs and source_pr not in window_prs:
            errors.append(f"{record_id}: source_pr {source_pr} not declared in the window")

        for field in ("reviewer", "original_defect"):
            if not _is_non_empty_str(record.get(field)):
                errors.append(f"{record_id}: {field} must be a non-empty string")

        severity = record.get("severity")
        if severity not in BACKFILL_SEVERITIES:
            errors.append(f"{record_id}: unknown severity {severity!r}")
        classification = record.get("classification")
        if classification not in BACKFILL_CLASSIFICATIONS:
            errors.append(f"{record_id}: unknown classification {classification!r}")
        status = record.get("status")
        if status not in BACKFILL_STATUSES:
            errors.append(f"{record_id}: unknown status {status!r}")

        dff_id = record.get("dff_id")
        canonical_family = record.get("canonical_family")

        if classification == "confirmed":
            if status == "needs-guard":
                errors.append(f"{record_id}: confirmed real defect is not guarded (reported needs-guard)")
            if not _is_non_empty_str(dff_id) or dff_id not in families_by_id:
                errors.append(f"{record_id}: dff_id {dff_id!r} not found in DEFECT_REGISTRY families")
            if canonical_family != dff_id:
                errors.append(f"{record_id}: canonical_family must equal dff_id")
            if status == "guarded":
                if not _is_non_empty_str(record.get("fix_reference")):
                    errors.append(f"{record_id}: guarded confirmed defect requires a fix_reference")
                if not _is_non_empty_str(record.get("selector_reference")):
                    errors.append(f"{record_id}: guarded confirmed defect requires a selector_reference")
                regression_test = record.get("regression_test_reference")
                if not _is_non_empty_str(regression_test):
                    errors.append(f"{record_id}: guarded confirmed defect requires a regression_test_reference")
                else:
                    problem = _validate_reference_target(str(regression_test), role="test")
                    if problem:
                        errors.append(f"{record_id}: invalid regression_test_reference {regression_test!r}: {problem}")
                gate = record.get("gate_reference")
                if not _is_non_empty_str(gate):
                    errors.append(f"{record_id}: guarded confirmed defect requires a gate_reference")
                else:
                    problem = _validate_reference_target(str(gate), role="guard")
                    if problem:
                        errors.append(f"{record_id}: invalid gate_reference {gate!r}: {problem}")

        elif classification == "duplicate":
            if status != "duplicate":
                errors.append(f"{record_id}: duplicate classification requires status 'duplicate'")
            if canonical_family != dff_id:
                errors.append(f"{record_id}: canonical_family must equal dff_id")
            confirmed_families = {
                candidate.get("dff_id")
                for candidate in records
                if isinstance(candidate, dict)
                and candidate.get("classification") == "confirmed"
                and _is_non_empty_str(candidate.get("dff_id"))
            }
            if dff_id not in confirmed_families:
                errors.append(f"{record_id}: duplicate maps to {dff_id!r} which no confirmed record guards")

        else:
            if status != "obsolete":
                errors.append(f"{record_id}: {classification} record must carry status 'obsolete'")
            if dff_id != "none":
                errors.append(f"{record_id}: {classification} record must carry dff_id 'none', not {dff_id!r}")
            if canonical_family != "none":
                errors.append(f"{record_id}: {classification} record must carry canonical_family 'none'")

    coverage = historical_backfill_coverage(backfill=backfill, registry=registry)
    if coverage["needs_guard_records"]:
        errors.append("historical backfill leaves confirmed defects unguarded (needs_guard_records > 0)")
    if coverage["families_without_regression"]:
        errors.append(
            f"historical backfill has {coverage['families_without_regression']} confirmed family without regression coverage (families_without_regression > 0)"
        )
    if coverage["families_without_selector"]:
        errors.append(
            f"historical backfill has {coverage['families_without_selector']} confirmed family without an applicability selector (families_without_selector > 0)"
        )
    # Gate coverage is reported honestly; regression-only historical families remain
    # valid records and are not upgraded to machine enforcement by this backfill.
    if coverage["duplicates_unmapped"]:
        errors.append(
            f"historical backfill has {coverage['duplicates_unmapped']} duplicates not mapped to a confirmed family (duplicates_unmapped > 0)"
        )

    return errors


# Issue #532, owner comment 8192644183. The protected precursor itself
# leaves the installed policy byte-for-byte unchanged. That legacy baseline
# is not an alternate future contract: only its exact Ready/admission
# contracts may match the protected checkout. Independent policy sections
# continue through their existing semantic validators.
def _unchanged_protected_ready_baseline(policy: dict[str, Any]) -> bool:
    try:
        protected = _load_object(Path(__file__).resolve().parents[1] / "docs" / "CODE_WRITE_POLICY.json")
        return (
            policy["review_progression"] == protected["review_progression"]
            and policy["connector_write_ingress"]["hosted_admission"]
            == protected["connector_write_ingress"]["hosted_admission"]
            and protected["review_progression"]["auto_ready"] is False
            and "Pre-PR Preflight" in protected["review_progression"]["ready_requires"]
            and protected["connector_write_ingress"]["hosted_admission"]["auto_ready"] is False
        )
    except (OSError, ValueError, KeyError, TypeError):
        return False


def validate_code_write_policy() -> list[str]:
    errors: list[str] = []
    policy = _load_object(WRITE_POLICY_PATH)

    if policy.get("version") != 1:
        errors.append("CODE_WRITE_POLICY version must be 1")

    paths = policy.get("code_write_paths")
    if not isinstance(paths, dict):
        return errors + ["CODE_WRITE_POLICY code_write_paths must be an object"]

    unknown_paths = sorted(set(paths) - ALLOWED_CODE_WRITE_PATHS)
    if unknown_paths:
        errors.append("CODE_WRITE_POLICY contains unrecognized code-write paths: " + ", ".join(unknown_paths))

    missing_paths = sorted(ALLOWED_CODE_WRITE_PATHS - set(paths))
    if missing_paths:
        errors.append("CODE_WRITE_POLICY is missing required code-write paths: " + ", ".join(missing_paths))

    local = paths.get("local_git_push")
    if not isinstance(local, dict) or local.get("allowed") is not True:
        errors.append("local_git_push must be an allowed code-write path")
    elif local.get("required_boundary") != ".githooks/pre-push":
        errors.append("local_git_push must require the repository pre-push boundary")

    for path_name in ("github_contents_api", "github_git_data_api"):
        entry = paths.get(path_name)
        if not isinstance(entry, dict) or entry.get("allowed") is not False:
            errors.append(f"{path_name} must be forbidden for code-changing candidates")

    api_agents = paths.get("api_only_agents")
    if not isinstance(api_agents, dict):
        errors.append("api_only_agents policy must be an object")
    elif api_agents.get("allowed_role") != "read-review-metadata-only":
        errors.append("API-only agents must be limited to read/review/metadata work")

    progression = policy.get("review_progression")
    if not isinstance(progression, dict):
        return errors + ["CODE_WRITE_POLICY review_progression must be an object"]
    if progression.get("unadmitted_head_state") != "draft":
        errors.append("unadmitted PR heads must be returned to Draft")
    baseline = _unchanged_protected_ready_baseline(policy)
    if not baseline and progression.get("auto_ready") != "trusted-exact-code-admission-only":
        errors.append("Ready progression must be limited to protected exact-code admission; no automatic Merge")
    ready_requires = str(progression.get("ready_requires") or "")
    required_contract = (
        "exact-head Trusted Preflight Upgrade",
        "complete structured evidence",
        "no unresolved validated findings or review threads",
        "green required native code/security checks",
        "review eligibility is not final readiness or authority activation",
        "owner authorization alone permits Merge",
    )
    if not baseline and (
        "Pre-PR Preflight" in ready_requires or any(clause not in ready_requires for clause in required_contract)
    ):
        errors.append("Ready progression must require exact Trusted proof, native protection and no activation")
    if progression.get("requires_current_head_review_authority") is not False:
        errors.append("Ready progression must not require an external exact-head LLM review authority")
    if progression.get("external_llm_review_required_for_merge") is not False:
        errors.append("external LLM review must be optional defense-in-depth, not merge authority")
    if progression.get("requires_current_head_codex_review") is True:
        errors.append("Ready progression must not hard-code Codex when governed failover is enabled")
    authority = progression.get("review_authority")
    if not isinstance(authority, dict):
        errors.append("Ready progression must declare its review-authority model")
    else:
        if authority.get("primary") != "deterministic-governance":
            errors.append("deterministic governance must be the primary merge authority")
        if authority.get("fast_fallback") != "disabled-until-health-gated":
            errors.append("triage-only local review must remain disabled until trusted health admission exists")
        reviewer_pool = authority.get("reviewer_pool")
        agents = reviewer_pool.get("agents", []) if isinstance(reviewer_pool, dict) else []
        local = next((a for a in agents if isinstance(a, dict) and a.get("id") == "local-ollama"), None)
        if local is not None and (local.get("authority_eligible") is not False or local.get("enabled") is not False):
            errors.append("local-ollama must be triage-only and disabled until trusted health admission exists")
        reviewer_pool = authority.get("reviewer_pool")
        if authority.get("fallback") != "none-required":
            errors.append("external reviewer fallback must not be required for merge authority")
        if authority.get("fallback_requires_recorded_reason") is not True:
            errors.append(
                "fallback review authority must require a recorded reason and never skip the ordered reviewer pool silently"
            )
        gates = authority.get("fallback_requires_snapshot_gates")
        if not isinstance(gates, list) or not {
            "governance=success",
            "trusted_preflight=success",
            "unresolved_thread_count=0",
            "structured_evidence=complete",
        }.issubset({str(gate) for gate in gates}):
            errors.append("fallback review authority must require recorded green snapshot gates")
        # The ordered reviewer pool is the binding reviewer-ordering model: the
        # trusted local reviewer triages first, Codex is the primary review
        # authority, the remaining hosted reviewers follow it in priority order,
        # and the declared guard closes the pool as the last resort -- each with
        # a bounded, documented, machine-checkable acknowledgement and review
        # budget.
        # It is parsed by the same implementation the review verifier consumes,
        # so the guard and the verifier cannot drift into two readings of the
        # same pool.
        _pool, pool_error = pre_ready.load_reviewer_pool(policy)
        if pool_error:
            errors.append(pool_error)
        elif _pool is not None:
            # A reviewer may not be enabled in the ordered pool before the
            # collector can actually perform its declared trigger. Collection is
            # ordered and fail-closed: an unperformable trigger does not skip its
            # own reviewer, it aborts the whole walk, so every lower-priority
            # reviewer behind it is silently never attempted. The check imports
            # the collector's own dispatch registry rather than restating it, so
            # the guard and the implementation cannot drift apart.
            from hunter_reviewer_collector import unsupported_pool_triggers

            unsupported = unsupported_pool_triggers(_pool)
            if unsupported:
                errors.append(
                    "enabled reviewer(s) "
                    + ", ".join(unsupported)
                    + " declare a trigger method the trusted reviewer collector cannot perform"
                )
    finding_resolution = str(progression.get("finding_resolution") or "")
    if "structured evidence" not in finding_resolution or "regression test" not in finding_resolution:
        errors.append("finding resolution must require structured evidence and a committed regression test")

    errors.extend(validate_governance_recovery_contract(policy))
    errors.extend(validate_writer_identity_binding(policy))
    errors.extend(validate_connector_write_ingress(policy))
    errors.extend(validate_issue_agent_code_write_paths(policy))
    return errors


def validate_governance_recovery_contract(policy: dict[str, Any]) -> list[str]:
    """Check the permanent recovery constraints, never grant recovery authority.

    These are policy invariants only. Passing this guard is not evidence that
    an independent release path exists, that a publisher is authenticated, or
    that any specific live operation is authorized. Existing checks remain
    mandatory; a failed/absent component cannot be replaced by candidate code.
    """
    expected: dict[str, Any] = {
        "governing_issue": "532",
        "scope": "governance-maintenance-only",
        "authority": "existing-owner-and-protected-review",
        "authorizes_live_action": False,
        "candidate_can_authorize_itself": False,
        "requires_existing_authorization": True,
        "requires_independent_review": True,
        "requires_independent_recovery_when_component_unavailable": True,
        "requires_authorized_independent_release_path": True,
        "requires_verified_equivalent_protection_before_migration": True,
        "requires_native_controls_first": True,
        "hunter_specific_controls": {
            "requires_documented_uncovered_need": True,
            "requires_demonstrable_security_value": True,
            "requires_proportionate_operational_cost": True,
            "requires_independent_recovery_path": True,
        },
        "requires_operational_proof": True,
        "requires_all_mandatory_gates": True,
        "requires_owner_merge_approval": True,
        "requires_exact_head_and_base": True,
        "requires_publisher_provenance": True,
        "requires_bounded_api": True,
        "allows_unrelated_product_block": False,
    }
    if not _exactly(policy.get("governance_recovery"), expected):
        return ["governance_recovery must preserve the closed, non-authorizing independent-recovery contract"]
    return []


# Closed security obligations for a recovery rehearsal. A fixture is never
# authoritative live evidence, even if it satisfies all these checks.
RECOVERY_GATES = frozenset(
    {
        "owner_approval",
        "independent_review",
        "signed_candidate",
        "exact_head_and_base",
        "publisher_provenance",
        "github_mandatory_checks",
        "github_branch_protection",
    }
)
RECOVERY_COMPONENTS = frozenset({"readiness_publisher", "owner_merge_guard"})


def verify_governance_recovery_rehearsal(document: Any) -> list[str]:
    """Evaluate offline dependency and gate evidence; never authorize a release."""
    if (
        not isinstance(document, dict)
        or set(document) != {"kind", "component", "nodes"}
        or document["kind"] != "offline-recovery-rehearsal-v1"
        or not isinstance(document["component"], str)
        or document["component"] not in RECOVERY_COMPONENTS
        or not isinstance(document["nodes"], dict)
        or not 1 <= len(document["nodes"]) <= 32
    ):
        return ["unsupported recovery rehearsal input"]
    component = document["component"]
    roots = ("verify_independently", f"upgrade_{component}")
    nodes = document["nodes"]
    for name, node in nodes.items():
        if (
            not re.fullmatch(r"[a-z][a-z0-9_]{0,62}", name)
            or not isinstance(node, dict)
            or set(node) != {"requires", "gate_results"}
            or not isinstance(node["requires"], list)
            or len(node["requires"]) > 32
            or any(not isinstance(dep, str) or dep not in nodes for dep in node["requires"])
            or len(set(node["requires"])) != len(node["requires"])
            or not isinstance(node["gate_results"], dict)
            or any(gate not in RECOVERY_GATES or value is not True for gate, value in node["gate_results"].items())
        ):
            return ["invalid rehearsal node or failed/malformed gate evidence"]
    if any(root not in nodes for root in roots):
        return ["independent verifier or component upgrade entry point is absent"]

    visited: set[str] = set()
    active: set[str] = set()

    cache: dict[str, set[str]] = {}

    def walk(name: str) -> set[str]:
        if name in cache:
            return cache[name]
        if name in {component, "candidate_as_authority"}:
            raise ValueError(f"recovery requires unavailable or untrusted authority: {name}")
        if name in active:
            raise ValueError(f"recovery dependency cycle at: {name}")
        active.add(name)
        visited.add(name)
        node = nodes[name]
        gates = set(node["gate_results"])
        for dep in node["requires"]:
            gates.update(walk(dep))
        active.remove(name)
        cache[name] = gates
        return gates

    try:
        if walk(roots[0]) != RECOVERY_GATES:
            return ["independent verification did not preserve all required gates"]
        if roots[1] in visited:
            return ["independent verification requires upgrading first"]
        walk(roots[1])
    except ValueError as exc:
        return [str(exc)]
    if roots[0] not in nodes[roots[1]]["requires"]:
        return ["upgrade does not require the independent verified decision"]
    return []


def _read_governance_recovery_rehearsal(path: Path) -> Any:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,119}\.json", str(path)):
        raise ValueError("expected a local JSON fixture name")
    fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError("expected a regular fixture file")
        raw = stream.read(65537)
    if len(raw) > 65536:
        raise ValueError("recovery rehearsal exceeds its input bound")

    def unique_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate key in recovery rehearsal")
            result[key] = value
        return result

    return json.loads(raw, object_pairs_hook=unique_keys)


def _validation_stage_ids() -> set[str]:
    contract = _load_object(VALIDATION_STAGE_CONTRACT_PATH)
    return {str(stage.get("id")) for stage in contract.get("stages") or [] if isinstance(stage, dict)}


def _exactly(value: Any, expected: Any) -> bool:
    """Structural equality that refuses JSON type coercion (``1``/``true``, ``0``/``false``)."""

    if type(value) is not type(expected):
        return False
    if isinstance(expected, dict):
        return set(value) == set(expected) and all(_exactly(value[key], expected[key]) for key in expected)
    if isinstance(expected, list):
        return len(value) == len(expected) and all(_exactly(a, b) for a, b in zip(value, expected, strict=True))
    return bool(value == expected)


def validate_issue_agent_code_write_paths(policy: dict[str, Any]) -> list[str]:
    """Validate the ADR 0037 / OD-3 least-privilege Issue-agent publisher and state-ledger grants.

    Both grants are closed, structured contracts. The guard compares meaning (exact operation and
    permission sets, the bound signer, the owning validation stage, the ref namespaces), never prose, so
    an equivalent spelling of a description cannot fail it and a widened grant cannot pass it.
    """

    errors: list[str] = []
    paths = policy.get("code_write_paths") or {}
    publisher = paths.get("issue_agent_publisher")
    ledger = paths.get("issue_agent_state_ledger")
    if not isinstance(publisher, dict) or not isinstance(ledger, dict):
        return ["issue_agent_publisher and issue_agent_state_ledger must be objects"]

    if publisher.get("allowed") is not True:
        errors.append("issue_agent_publisher must be an explicitly allowed, narrowly scoped path")
    if not _exactly(publisher.get("actor"), ISSUE_AGENT_PUBLISHER_ACTOR):
        errors.append(
            "issue_agent_publisher actor must be exactly the lifecycle workflow publish job in the publisher "
            "environment on refs/heads/main at run attempt 1"
        )

    provenance_policy = policy.get("ingress_provenance") or {}
    signers = set(provenance_policy.get("authorized_signers") or [])
    bound = {
        str(identity.get("login"))
        for identity in (policy.get("writer_identity_binding") or {}).get("identities") or []
        if isinstance(identity, dict)
    }
    writer = publisher.get("writer_login")
    if writer not in signers or writer not in bound:
        errors.append("issue_agent_publisher writer must be an authorized signer with a bound writer identity")
    elif writer != ISSUE_AGENT_PUBLISHER_WRITER:
        errors.append("issue_agent_publisher writer must be the canonical OD-2a signer")
    signing = publisher.get("signing")
    if not _exactly(
        signing,
        {
            "format": "ssh",
            "algorithm": "ed25519",
            "key_kind": "signing-only",
            "required_github_verification": "verified",
        },
    ):
        errors.append("issue_agent_publisher must sign with a verified signing-only SSH Ed25519 key")

    if not _exactly(publisher.get("target_ref"), ISSUE_AGENT_PUBLISHER_TARGET_REF):
        errors.append(
            "issue_agent_publisher target ref must be exactly refs/heads/issue-<issue>-<16 hex of the authorization>"
        )
    if not _exactly(publisher.get("operation"), ISSUE_AGENT_PUBLISHER_OPERATION):
        errors.append(
            "issue_agent_publisher must be create-only, or a fast-forward update from the exact bound head, with "
            "no force, delete, tag or PR authority"
        )
    if not _exactly(publisher.get("token"), ISSUE_AGENT_PUBLISHER_TOKEN):
        errors.append("issue_agent_publisher token must be contents:write on this repository with workflows absent")
    shape = publisher.get("commit_shape")
    if not _exactly(
        shape,
        {
            "count": 1,
            "parent": "signed_base_sha",
            "tree": "validated_tree_sha",
            "non_signature_fields_equal": "unsigned_commit_sha",
            "model_prose_in_metadata": False,
        },
    ):
        errors.append("issue_agent_publisher must publish exactly one commit bound to the validated unsigned commit")
    if publisher.get("path_authority") != "task_scope":
        errors.append("issue_agent_publisher path authority must be the canonical TaskScope, never a second list")
    boundary = publisher.get("required_boundary")
    if not isinstance(boundary, dict) or boundary.get("stage") not in _validation_stage_ids():
        errors.append("issue_agent_publisher boundary must name a stage of the validation stage contract")
    elif not _exactly(
        boundary,
        {
            "stage": "pre-push-safety",
            "executor": "credential-free-validator",
            "bound_to": "unsigned_commit_sha",
            "code_identity": "control_sha",
        },
    ):
        errors.append("issue_agent_publisher pre-push-safety must run credential-free and bind unsigned_commit_sha")
    if publisher.get("candidate_code_with_credentials") is not False or publisher.get("hooks_executed") is not False:
        errors.append("issue_agent_publisher must never execute candidate code or hooks with credentials (DFF-028)")

    if ledger.get("allowed") is not True or ledger.get("classification") != "non-code-ledger":
        errors.append("issue_agent_state_ledger must be an allowed non-code ledger path")
    if ledger.get("admissible_as_candidate") is not False or ledger.get("source_paths") is not False:
        errors.append("issue_agent_state_ledger must never carry source paths or be admissible as a candidate")
    if not _exactly(ledger.get("target_ref_prefix"), ISSUE_AGENT_STATE_LEDGER_PREFIX):
        errors.append("issue_agent_state_ledger must own exactly the anchored refs/heads/hunter-state/v1/ namespace")
    if not _exactly(ledger.get("operation"), ISSUE_AGENT_STATE_LEDGER_OPERATION):
        errors.append("issue_agent_state_ledger must be fast-forward append-only with no force or delete")
    anchor = ledger.get("anchor")
    if (
        not isinstance(anchor, dict)
        or not isinstance(anchor.get("ruleset_rules"), list)
        or len(anchor["ruleset_rules"]) != len(ISSUE_AGENT_STATE_LEDGER_ANCHOR_RULES)
        or set(anchor["ruleset_rules"]) != ISSUE_AGENT_STATE_LEDGER_ANCHOR_RULES
        or not _exactly(anchor.get("bypass_actors"), [])
    ):
        errors.append("issue_agent_state_ledger must be anchored by a no-bypass deletion+non_fast_forward ruleset")
    writer_spec = ledger.get("writer")
    if not _exactly(writer_spec, {"token": "GITHUB_TOKEN", "role": "control", "ref": "refs/heads/main"}):
        errors.append("issue_agent_state_ledger writer must be the control role's GITHUB_TOKEN on main")
    return errors


def validate_writer_identity_binding(policy: dict[str, Any]) -> list[str]:
    """Validate the Issue #412 writer identity binding as a closed, exact allowlist.

    The binding is the thing that decides whether a commit may be published at
    all, so it is validated by the same authority that validates the ingress
    grant rather than only by the code that consumes it. Two properties carry the
    design and both are checked structurally:

    1. the match semantics stay exact and two-sided -- a binding that allowed
       substring matching, or that let one of author/committer stand in for the
       other, would admit an unrelated account; and
    2. every identity is self-consistent -- its canonical values, which are what
       an agent is told to configure before its first commit, are themselves
       bound values, so following the instruction cannot produce a commit the
       binding then rejects.

    Parsing is delegated to the canonical module so the guard and the enforcer
    cannot drift into two different readings of the same policy.
    """

    binding, error = provenance.parse_binding(policy)
    if binding is None:
        return [f"CODE_WRITE_POLICY {error}"]

    errors: list[str] = []
    raw = policy.get(BINDING_FIELD)
    raw = raw if isinstance(raw, dict) else {}
    for field in ("purpose", "match_semantics", "independence_semantics", "attribution_semantics", "fail_closed"):
        if not _is_non_empty_str(raw.get(field)):
            errors.append(f"{BINDING_FIELD} must declare {field}")

    # Current trusted-main policy explicitly permits multiple independently
    # authorized writers. Recovery is an additional tightly scoped path, not
    # a reason to override the canonical policy with an older single-writer rule.
    if raw.get("require_single_writer_per_range") is not False or binding.require_single_writer_per_range:
        errors.append(f"{BINDING_FIELD}.require_single_writer_per_range must preserve the approved multi-writer policy")

    enforcement = raw.get("enforcement")
    if not isinstance(enforcement, dict):
        errors.append(f"{BINDING_FIELD} must declare where the binding is enforced")
    else:
        for field in ("local_pre_push", "pre_commit_discovery", "governed_range"):
            if not _is_non_empty_str(enforcement.get(field)):
                errors.append(f"{BINDING_FIELD}.enforcement must declare {field}")

    signers = policy.get("ingress_provenance", {})
    authorized = signers.get("authorized_signers") if isinstance(signers, dict) else None
    if isinstance(authorized, list):
        allowed = {provenance.normalize_identity_value(str(item)) for item in authorized if _is_non_empty_str(item)}
        connector = policy.get("connector_write_ingress", {})
        writers = connector.get("authorized_writers") if isinstance(connector, dict) else None
        if isinstance(writers, list):
            allowed |= {
                provenance.normalize_identity_value(str(entry.get("login")))
                for entry in writers
                if isinstance(entry, dict) and _is_non_empty_str(entry.get("login"))
            }
        # A Git identity bound to a login that no ingress authorizes would be a
        # second, silent allowlist sitting beside the authorized one.
        unbound = sorted(
            identity.login
            for identity in binding.identities
            if provenance.normalize_identity_value(identity.login) not in allowed
        )
        if unbound:
            errors.append(
                f"{BINDING_FIELD} binds Git identities for logins no ingress authorizes: " + ", ".join(unbound)
            )

    errors.extend(_validate_writer_signing_key_bindings(policy, binding))
    errors.extend(_validate_owner_recovery(policy, binding))
    return errors


def _validate_writer_signing_key_bindings(policy: dict[str, Any], binding: Any) -> list[str]:
    """Require the identity/key binding, and require it to be switched on.

    The provenance defect this closes is a commit whose author/committer headers
    name one account while the signature belongs to another. Headers are
    caller-chosen, so unless the *signing key* is bound to the resolved writer,
    the binding is a claim rather than a proof. Two structural rules follow:

    1. the section must exist, and must require the key to be bound -- a policy
       that dropped or disabled it would silently restore the defect; and
    2. every bound fingerprint must be a full SSH SHA-256 fingerprint, because a
       truncated or wildcard value would admit any key sharing that prefix.
    """

    errors: list[str] = []
    raw = policy.get(BINDING_FIELD)
    raw = raw if isinstance(raw, dict) else {}
    section = raw.get(provenance.SIGNING_KEY_BINDINGS_FIELD)
    label = f"{BINDING_FIELD}.{provenance.SIGNING_KEY_BINDINGS_FIELD}"
    if not isinstance(section, dict):
        return [f"{label} must be an object binding each writer to its signing key"]
    if section.get("require_key_bound_to_resolved_writer") is not True:
        errors.append(f"{label} must require the signing key to be bound to the resolved writer")
    if not binding.require_key_bound_to_writer:
        errors.append(f"{label} is not enforced by the canonical parser")

    for field in ("purpose", "why", "evidence_source", "binding_evidence", "unsigned_commit_semantics", "fail_closed"):
        if not section.get(field):
            errors.append(f"{label} must declare {field}")

    for identity in binding.identities:
        if not identity.signing_keys:
            errors.append(f"{label} binds no signing key for {identity.login}")
        for key in sorted(identity.signing_keys):
            if not provenance.SSH_KEY_FINGERPRINT.match(key):
                errors.append(f"{label} binds a malformed SSH fingerprint for {identity.login}: {key!r}")
    return errors


def _validate_owner_recovery(policy: dict[str, Any], binding: Any) -> list[str]:
    """Require the owner-recovery boundary to be narrow, owner-only and closed.

    This section is the one place where a range may hold two writers, so it is
    validated as a privilege grant rather than as documentation. What is
    required, and why:

    1. the recovery writer is the repository owner, and the owner is a login the
       binding already authorizes -- otherwise this would be a general
       writer-handover mechanism, which is exactly what it must not be; and
    2. it declares the properties that keep it non-generic, so removing the
       rationale is itself a detectable policy change.
    """

    errors: list[str] = []
    raw = policy.get(BINDING_FIELD)
    raw = raw if isinstance(raw, dict) else {}
    owner = raw.get(provenance.OWNER_WRITER_FIELD)
    owner_label = f"{BINDING_FIELD}.{provenance.OWNER_WRITER_FIELD}"
    if not isinstance(owner, dict):
        return [f"{owner_label} must be an object naming the repository owner"]
    login = owner.get("login")
    if not isinstance(login, str) or not login.strip():
        return [f"{owner_label}.login must name the repository owner"]
    if binding.identity_for(login) is None:
        errors.append(f"{owner_label}.login {login!r} is not an authorization-bound writer identity")
    # Being a bound writer is necessary but not sufficient: every agent is one.
    # Ownership is read from the repository's own identity, never from the
    # policy text that names the owner, so naming another writer here fails.
    actual_owner = provenance.repository_owner(cwd=ROOT)
    if actual_owner is None:
        errors.append(
            f"{owner_label}.login cannot be checked: the repository owner is unknown (no GITHUB_REPOSITORY and "
            "no GitHub upstream/origin remote)"
        )
    elif provenance.normalize_identity_value(actual_owner) != provenance.normalize_identity_value(login):
        errors.append(f"{owner_label}.login {login!r} is not the repository owner {actual_owner!r}")
    if not _is_non_empty_str(owner.get("authority")):
        errors.append(f"{owner_label} must declare the owner authority it rests on")
    if not _is_non_empty_str(owner.get("evidence")):
        errors.append(f"{owner_label} must declare evidence that the login is the repository owner")

    section_label = f"{BINDING_FIELD}.{provenance.OWNER_RECOVERY_FIELD}"
    recovery = binding.owner_recovery
    if recovery is None:
        errors.append(f"{section_label} is unusable or absent")
        return errors
    if recovery.owner_login.strip() != login.strip():
        errors.append(
            f"{section_label} recovers to {recovery.owner_login!r}, which is not the declared owner {login!r}"
        )
    if recovery.max_boundaries != 1:
        errors.append(
            f"{section_label}.max_boundaries_per_range must be exactly 1, so a range can hold at most one "
            "departed epoch and one recovery epoch"
        )

    section = raw.get(provenance.OWNER_RECOVERY_FIELD)
    section = section if isinstance(section, dict) else {}
    for field in (
        "purpose",
        "semantics",
        "why_not_generic_mixed_writers",
        "determinism",
        "fail_closed",
    ):
        if not _is_non_empty_str(section.get(field)):
            errors.append(f"{section_label} must declare {field}")

    # The prose says what the boundary means; these booleans are what the guard
    # can actually hold it to, so a policy edit that weakens one of them is a
    # detectable change rather than a change of emphasis in a paragraph.
    properties = section.get("required_boundary_properties")
    if not isinstance(properties, dict) or not properties:
        errors.append(f"{section_label} must declare required_boundary_properties")
    else:
        for name, value in sorted(properties.items()):
            if value is not True:
                errors.append(
                    f"{section_label}.required_boundary_properties.{name} must be true; the owner-recovery "
                    "boundary is not a relaxation of single-writer provenance"
                )
        missing = sorted(REQUIRED_BOUNDARY_PROPERTIES - set(properties))
        if missing:
            errors.append(f"{section_label}.required_boundary_properties is missing: " + ", ".join(missing))

    forbidden = section.get("forbidden")
    if not isinstance(forbidden, list) or not forbidden:
        errors.append(f"{section_label} must enumerate the transitions it forbids")
    else:
        for required in sorted(REQUIRED_FORBIDDEN_RECOVERIES - set(str(item) for item in forbidden)):
            errors.append(f"{section_label}.forbidden must include {required!r}")
    return errors


def validate_connector_write_ingress(policy: dict[str, Any]) -> list[str]:
    """Validate the Issue #403 connector code-write ingress grant.

    The grant is an additional narrow ingress, so this guard exists to stop it
    from silently becoming a way around the boundaries it sits beside: it may not
    claim local pre-push equivalence, may not auto-promote or auto-merge, may not
    drop the exact base tip requirement, and -- because the connector writes as an
    account that is also a clone-capable signer -- an active grant may not leave
    admission resting on signature identity alone. Overlapping identities are
    therefore allowed and the separation is enforced as evidence: an active grant
    must require trusted hosted exact-head proof for every candidate.
    """
    errors: list[str] = []
    grant = policy.get("connector_write_ingress")
    if not isinstance(grant, dict):
        return ["CODE_WRITE_POLICY connector_write_ingress must be an object"]

    enabled = grant.get("enabled")
    if not isinstance(enabled, bool):
        errors.append("connector write ingress must declare an explicit boolean enabled state")
    if grant.get("local_pre_push_equivalent") is not False:
        errors.append("connector write ingress must never claim local pre-push equivalence")
    if grant.get("require_exact_base_tip") is not True:
        errors.append("connector write ingress must require an exact base tip")

    if not _is_non_empty_str(grant.get("required_capability")):
        errors.append("connector write ingress must declare a required writer capability")
    if grant.get("base_ref") != "main":
        errors.append("connector write ingress must be based on main")

    forbidden = grant.get("forbidden_target_refs")
    if not isinstance(forbidden, list) or "main" not in forbidden:
        errors.append("connector write ingress must forbid main as a write target")

    namespace = grant.get("branch_namespace")
    if not isinstance(namespace, str) or not namespace.strip() or not namespace.endswith("/"):
        errors.append("connector write ingress must declare a connector branch namespace ending in '/'")
        namespace = ""

    template = grant.get("branch_pattern_template")
    if not isinstance(template, str) or "{issue}" not in template:
        errors.append("connector write ingress branch pattern must bind the governing Issue")
    elif namespace and not template.startswith(namespace):
        # The namespace is what tells the trusted controller that a candidate is
        # required to carry an authorization receipt at all, so a pattern outside
        # it would leave connector branches unrecognised.
        errors.append("connector write ingress branch pattern must live inside the connector namespace")

    if grant.get("authorization_receipt_path") != CONNECTOR_AUTHORIZATION_RECEIPT_PATH:
        errors.append(f"connector write ingress must bind authorizations to {CONNECTOR_AUTHORIZATION_RECEIPT_PATH}")
    if enabled is True and not _is_non_empty_str(grant.get("authorization_binding")):
        errors.append("an active connector write ingress must state how authorizations bind to the exact candidate")
    if enabled is True and not _is_non_empty_str(grant.get("base_tip_authority")):
        errors.append("an active connector write ingress must state that the base tip comes from trusted state")

    allowed = grant.get("allowed_paths")
    if not isinstance(allowed, list) or not [item for item in allowed if _is_non_empty_str(item)]:
        errors.append("connector write ingress must declare a non-empty allowed path scope")
    prohibited = grant.get("prohibited_paths")
    if not isinstance(prohibited, list):
        errors.append("connector write ingress prohibited_paths must be a list")
    else:
        # Checked semantically rather than by literal entry text: ".githooks/",
        # ".githooks/*" and ".githooks/**" are the same scope statement, and a
        # guard that accepts only one spelling would reject valid policy.
        entries = [entry for entry in prohibited if _is_non_empty_str(entry)]
        for guarded in MUST_BE_PROHIBITED_FROM_CONNECTOR_WRITES:
            if not any(path_matches_scope_entry(guarded, entry) for entry in entries):
                errors.append(f"connector write ingress must prohibit writes to {guarded}")

    admission = grant.get("hosted_admission")
    if not isinstance(admission, dict):
        errors.append("connector write ingress must declare a hosted admission path")
    else:
        if admission.get("unadmitted_head_state") != "draft":
            errors.append("connector-written candidates must stay Draft until admitted")
        if not _unchanged_protected_ready_baseline(policy) and admission.get("auto_ready") != (
            "trusted-exact-code-admission-only"
        ):
            errors.append("connector Ready progression must use protected exact-code admission only")
        if admission.get("auto_merge") is not False:
            errors.append("connector write ingress must never enable automatic merge")
        if not _is_non_empty_str(admission.get("status_context_prefix")):
            errors.append("connector write ingress must name the trusted hosted exact-head proof status")
        if enabled is True and admission.get("require_for_all_candidates") is not True:
            # Signature identity cannot separate the channels while the grant is
            # active, so this declaration is the safety property that replaces
            # identity disjointness. An active grant without it would silently
            # reduce admission to signature-only.
            errors.append(
                "an active connector write ingress must require trusted hosted exact-head proof for all candidates"
            )

    if enabled is True and not _is_non_empty_str(grant.get("provenance_separation")):
        errors.append("an active connector write ingress must state how connector proof is separated from pre-push")

    writers = grant.get("authorized_writers")
    if not isinstance(writers, list) or not writers:
        return errors + ["connector write ingress must declare at least one writer grant"]

    bound = 0
    for index, entry in enumerate(writers):
        if not isinstance(entry, dict):
            errors.append(f"connector writer grant #{index} must be an object")
            continue
        if not _is_non_empty_str(entry.get("identity")):
            errors.append(f"connector writer grant #{index} must declare an identity")
        # One entry carries one capability. Since Issue #405 the grant may define
        # more than the required one, so the entry must name a capability the
        # grant actually defines rather than only the ordinary one.
        additional = grant.get("additional_capabilities")
        defined_capabilities = {grant.get("required_capability")}
        if isinstance(additional, dict):
            defined_capabilities |= set(additional)
        if entry.get("capability") not in defined_capabilities:
            errors.append(f"connector writer grant #{index} must carry a granted capability")
        login = entry.get("login")
        if not isinstance(login, str):
            errors.append(f"connector writer grant #{index} login must be a string")
            continue
        login = login.strip().lower()
        if not login:
            continue
        bound += 1

    if enabled is True and bound == 0:
        errors.append("connector write ingress is enabled but binds no writer identity")

    errors.extend(validate_governance_maintenance_capability(grant))
    return errors


#: A repository-relative reference to a script, as it appears in a workflow `run:`
#: step, a git hook, or another script that shells out to it.
_SCRIPT_REFERENCE = re.compile(r"scripts/[A-Za-z0-9_][A-Za-z0-9_./-]*\.py")
PUSH_BOUNDARY_HOOK = ".githooks/pre-push"
WORKFLOWS_DIRECTORY = ".github/workflows"
#: A workflow holding any of these write permissions can mint or clear a signal
#: that gates merge, so whatever it runs is authority. Read from the workflow's
#: own permissions rather than from a list of workflow names, so a new gating
#: workflow is covered the moment it is granted the permission.
GATING_WRITE_PERMISSIONS = frozenset({"statuses", "checks", "pull-requests"})
#: The authority files that are not Python and so cannot be reached by following
#: entrypoints: the push boundary itself, the tooling/gate configuration, and the
#: grant. Everything else on the required floor is derived.
STATIC_ROOT_OF_TRUST = (
    PUSH_BOUNDARY_HOOK,
    "pyproject.toml",
    "docs/CODE_WRITE_POLICY.json",
)


def _gate_owned_scripts() -> tuple[str, ...]:
    """Repository scripts the canonical gate chain itself executes."""
    scripts: set[str] = set()
    for _name, command in TRUSTED_CANDIDATE_QUALITY_GATES:
        scripts.update(argument for argument in command if argument.startswith("scripts/") and argument.endswith(".py"))
    return tuple(sorted(scripts))


def _gating_workflows() -> tuple[tuple[str, ...], list[str]]:
    """Workflow files able to mint or clear a merge-gating signal.

    Selected by the write permissions a workflow actually grants -- to statuses,
    checks, or pull requests -- rather than by name, so the set moves with the
    repository instead of with a list someone has to remember to update. An
    unreadable or unparseable workflow is an error rather than an omission: a
    floor derived from a directory that failed to read would be silently short.
    """
    import yaml

    directory = ROOT / WORKFLOWS_DIRECTORY
    if not directory.is_dir():
        return (), [f"{WORKFLOWS_DIRECTORY} is missing, so gating authority cannot be derived"]

    errors: list[str] = []
    gating: set[str] = set()
    for path in sorted(directory.glob("*.yml")) + sorted(directory.glob("*.yaml")):
        relative = path.relative_to(ROOT).as_posix()
        try:
            document = yaml.safe_load(path.read_text(encoding="utf-8"))
        except Exception as exc:
            errors.append(f"{relative} is unreadable, so its gating authority cannot be derived ({exc})")
            continue
        if not isinstance(document, dict):
            errors.append(f"{relative} is not a workflow mapping, so its gating authority cannot be derived")
            continue

        blocks = [document.get("permissions")]
        jobs = document.get("jobs")
        if isinstance(jobs, dict):
            blocks.extend(job.get("permissions") for job in jobs.values() if isinstance(job, dict))
        for block in blocks:
            if isinstance(block, dict) and any(
                str(block.get(name, "")).strip() == "write" for name in GATING_WRITE_PERMISSIONS
            ):
                gating.add(relative)
                break
    return tuple(sorted(gating)), errors


def _authority_entrypoints() -> tuple[tuple[str, ...], list[str]]:
    """Every script the gate chain, the push boundary, or a gating workflow runs."""
    errors: list[str] = []
    entrypoints: set[str] = set(_gate_owned_scripts())

    gating, gating_errors = _gating_workflows()
    errors.extend(gating_errors)

    for relative in (PUSH_BOUNDARY_HOOK, *gating):
        path = ROOT / relative
        try:
            text = path.read_text(encoding="utf-8")
        except OSError as exc:
            errors.append(f"{relative} is unreadable, so the authority it runs cannot be derived ({exc})")
            continue
        entrypoints.update(_SCRIPT_REFERENCE.findall(text))

    return tuple(sorted(entry for entry in entrypoints if (ROOT / entry).is_file())), errors


def _local_script_module(name: str) -> str | None:
    """The `scripts/` file a module name resolves to, or None when it is external."""
    module = name.split(".")[0]
    for candidate in (f"scripts/{module}.py", f"scripts/{module}/__init__.py"):
        if (ROOT / candidate).is_file():
            return candidate
    return None


def _authority_closure() -> tuple[tuple[str, ...], list[str]]:
    """The authority entrypoints plus everything they depend on, as floor entries.

    Follows both imports and literal `scripts/...py` references, because an
    authority reaches its dependencies either way -- `.githooks/pre-push` shells
    out to a script that in turn shells out to the gate chain. A dependency of a
    thing that decides whether a candidate may be written or admitted is itself
    part of that decision, so the floor has to cover it: a capability able to
    rewrite the shared path-scope matcher would rewrite every scope check that
    uses it.
    """
    entrypoints, errors = _authority_entrypoints()

    seen: set[str] = set()
    queue = list(entrypoints)
    while queue:
        relative = queue.pop()
        if relative in seen:
            continue
        seen.add(relative)
        path = ROOT / relative
        try:
            source = path.read_text(encoding="utf-8")
            tree = ast.parse(source, filename=relative)
        except (OSError, SyntaxError, ValueError) as exc:
            errors.append(f"{relative} could not be analysed, so its authority dependencies are unknown ({exc})")
            continue

        if relative.endswith("/__init__.py"):
            queue.extend(sibling.relative_to(ROOT).as_posix() for sibling in path.parent.rglob("*.py"))
        queue.extend(reference for reference in _SCRIPT_REFERENCE.findall(source) if (ROOT / reference).is_file())

        for node in ast.walk(tree):
            names: list[str] = []
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
                names = [node.module]
            for name in names:
                target = _local_script_module(name)
                if target is not None:
                    queue.append(target)

    # A package is protected as a directory: covering only its __init__ would
    # leave every submodule writable.
    floor = {
        relative.rsplit("/", 1)[0] + "/" if "/" in relative.removeprefix("scripts/") else relative for relative in seen
    }
    gating, _ = _gating_workflows()
    return tuple(sorted(floor | set(gating) | set(STATIC_ROOT_OF_TRUST))), errors


GOVERNANCE_MAINTENANCE_CAPABILITY = "governance-maintenance"


def validate_governance_maintenance_capability(grant: dict[str, Any]) -> list[str]:
    """Validate the Issue #405 root-of-trust floor and governance-maintenance capability.

    Three properties carry the anti-self-escalation design, and each is checked
    structurally rather than by wording:

    1. the root-of-trust floor actually covers the authority that evaluates a
       candidate -- the gate chain's own scripts, the push boundary, the trusted
       hosted workflows, the authorizer/controllers, and this policy;
    2. every capability, ordinary and additional alike, prohibits that floor, so
       the floor is not a property of whichever capability remembered to declare
       it; and
    3. no named governance scope unblocks a floor path or reaches outside its
       capability's own allowed paths, and every authorized Issue names only
       scopes the grant defines.

    A grant that declares no additional capabilities is valid and unaffected: this
    is an added capability model, not a new requirement on the #403 grant.
    """
    errors: list[str] = []

    root_of_trust = grant.get("root_of_trust_paths")
    if not isinstance(root_of_trust, list) or not [item for item in root_of_trust if _is_non_empty_str(item)]:
        return ["connector write ingress must declare a non-empty root_of_trust_paths floor"]
    floor = [item for item in root_of_trust if _is_non_empty_str(item)]

    required_floor, derivation_errors = _authority_closure()
    errors.extend(f"root-of-trust derivation failed: {reason}" for reason in derivation_errors)
    for required in required_floor:
        if not any(path_matches_scope_entry(required, entry) for entry in floor):
            errors.append(f"connector write ingress root of trust must cover {required}")

    def prohibits_floor(prohibited: object, label: str) -> None:
        if not isinstance(prohibited, list):
            errors.append(f"{label} prohibited_paths must be a list")
            return
        entries = [item for item in prohibited if _is_non_empty_str(item)]
        for guarded in floor:
            if not any(path_matches_scope_entry(guarded, entry) for entry in entries):
                errors.append(f"{label} must prohibit root-of-trust path {guarded}")

    prohibits_floor(grant.get("prohibited_paths"), "connector write ingress")

    capabilities = grant.get("additional_capabilities", {})
    if not isinstance(capabilities, dict):
        return errors + ["connector write ingress additional_capabilities must be an object"]

    outer_bound: list[str] = []
    for name, entry in sorted(capabilities.items()):
        label = f"connector capability {name!r}"
        if not isinstance(entry, dict):
            errors.append(f"{label} must be an object")
            continue
        if name == grant.get("required_capability"):
            errors.append(f"{label} must not redefine the required capability")
        allowed = entry.get("allowed_paths")
        if not isinstance(allowed, list) or not [item for item in allowed if _is_non_empty_str(item)]:
            errors.append(f"{label} must declare a non-empty allowed path scope")
        else:
            outer_bound.extend(item for item in allowed if _is_non_empty_str(item))
        prohibits_floor(entry.get("prohibited_paths"), label)
        if not isinstance(entry.get("requires_issue_authorization"), bool):
            errors.append(f"{label} must declare an explicit Issue-authorization requirement")
        if name == GOVERNANCE_MAINTENANCE_CAPABILITY and entry.get("requires_issue_authorization") is not True:
            # Without it the capability would be a second, wider default rather
            # than work a governing Issue has to authorize.
            errors.append(f"{label} must require explicit per-Issue authorization")

    scopes = grant.get("governance_maintenance_scopes", {})
    if not isinstance(scopes, dict):
        return errors + ["connector write ingress governance_maintenance_scopes must be an object"]

    known_scopes: set[str] = set()
    for name, entry in sorted(scopes.items()):
        label = f"governance scope {name!r}"
        if not isinstance(entry, dict):
            errors.append(f"{label} must be an object")
            continue
        known_scopes.add(name)
        unblocked = entry.get("unblocked_paths")
        if not isinstance(unblocked, list) or not [item for item in unblocked if _is_non_empty_str(item)]:
            errors.append(f"{label} must declare the paths it unblocks")
            continue
        for path in (item for item in unblocked if _is_non_empty_str(item)):
            if any(ingress.scope_entries_overlap(path, guarded) for guarded in floor):
                errors.append(f"{label} must not unblock root-of-trust path {path}")
            if outer_bound and not any(path_matches_scope_entry(path, bound) for bound in outer_bound):
                errors.append(f"{label} unblocks {path}, which is outside every capability's allowed paths")

    authorizations = grant.get("governance_maintenance_authorizations", [])
    if not isinstance(authorizations, list):
        return errors + ["connector write ingress governance_maintenance_authorizations must be a list"]

    seen_issues: set[str] = set()
    for index, entry in enumerate(authorizations):
        label = f"governance authorization #{index}"
        if not isinstance(entry, dict):
            errors.append(f"{label} must be an object")
            continue
        issue = str(entry.get("issue", "")).strip().lstrip("#")
        if not issue.isdigit():
            errors.append(f"{label} must name one governing Issue number")
        elif issue in seen_issues:
            errors.append(f"{label} authorizes Issue #{issue} a second time")
        else:
            seen_issues.add(issue)
        if not _is_non_empty_str(entry.get("authorized_by")):
            errors.append(f"{label} must record who authorized it")
        entry_scopes = entry.get("scopes")
        if not isinstance(entry_scopes, list) or not [item for item in entry_scopes if _is_non_empty_str(item)]:
            errors.append(f"{label} must authorize at least one named scope")
            continue
        for scope_name in (item for item in entry_scopes if _is_non_empty_str(item)):
            if scope_name not in known_scopes:
                errors.append(f"{label} names unknown governance scope {scope_name!r}")

    defined = {grant.get("required_capability")} | set(capabilities)
    writers = grant.get("authorized_writers")
    if isinstance(writers, list):
        for index, entry in enumerate(writers):
            if isinstance(entry, dict) and entry.get("capability") not in defined:
                errors.append(f"connector writer grant #{index} carries a capability the grant does not define")

    return errors


FAMILY_ID_PATTERN = re.compile(r"\ADFF-[0-9]{3}\Z")
BACKFILL_RECORD_ID_PATTERN = re.compile(r"\AHBF-[0-9]{3,}(-[0-9]+)?\Z")
FAMILY_BOUNDARIES = frozenset({"review", "local-pre-push", "hosted-gate", "merge-gate"})
#: Boundaries that are an executing machine guard rather than a human pass. A
#: family claiming one has to name a guard symbol that actually resolves.
MACHINE_BOUNDARIES = frozenset({"local-pre-push", "hosted-gate", "merge-gate"})


def validate_recurring_defect_families(registry: dict[str, Any], lifecycle: dict[str, Any]) -> list[str]:
    """Structurally validate the machine-enforced recurring-defect family catalog.

    Issue #412 requires each family to carry enough structured information for a
    stable identity, its applicability, its prevention mechanism, its regression
    evidence, and its enforcement state -- and, explicitly, that a historical
    defect is not labelled guarded merely because some old test exists.

    So the enforcement stage is not a free-text claim: it must be supported by
    the evidence the family itself declares. Above ``recorded`` a resolvable
    regression test is required; above ``regression-tested`` a resolvable machine
    guard is required and the boundary must be a machine boundary; and
    ``prevented`` additionally requires a merge-gate boundary plus explicit
    lifecycle enforcement evidence for the family. A guard reference is validated
    the same way a reviewer disposition's is -- the file must exist and the symbol
    must be found in it -- so a family cannot point at a guard that was renamed
    or deleted.
    """

    errors: list[str] = []
    families = registry.get("families")
    if not isinstance(families, list) or not families:
        return ["DEFECT_REGISTRY families must be a non-empty list of recurring-defect families"]

    explicit = lifecycle.get("explicit_enforcement")
    explicit = explicit if isinstance(explicit, dict) else {}

    seen: set[str] = set()
    for index, family in enumerate(families):
        if not isinstance(family, dict):
            errors.append(f"registry family #{index} must be an object")
            continue
        family_id = family.get("id")
        if not isinstance(family_id, str) or not FAMILY_ID_PATTERN.match(family_id):
            errors.append(f"registry family #{index} must carry a stable DFF-NNN identity")
            continue
        if family_id in seen:
            errors.append(f"duplicate defect family id: {family_id}")
        seen.add(family_id)

        for field in ("title", "invariant"):
            if not _is_non_empty_str(family.get(field)):
                errors.append(f"{family_id}: {field} must be a non-empty string")

        applicability = family.get("applicability")
        if not isinstance(applicability, dict):
            errors.append(f"{family_id}: applicability must be an object")
        else:
            scope = applicability.get("changed_paths")
            if not isinstance(scope, list) or not [item for item in scope if _is_non_empty_str(item)]:
                errors.append(f"{family_id}: applicability must declare a non-empty changed_paths scope")
            if not _is_non_empty_str(applicability.get("rationale")):
                errors.append(f"{family_id}: applicability must explain why that scope is the applicable one")

        prevention = family.get("prevention")
        boundary = ""
        guard_reference = ""
        if not isinstance(prevention, dict):
            errors.append(f"{family_id}: prevention must be an object")
        else:
            if not _is_non_empty_str(prevention.get("mechanism")):
                errors.append(f"{family_id}: prevention must describe its mechanism")
            boundary = str(prevention.get("boundary") or "")
            if boundary not in FAMILY_BOUNDARIES:
                errors.append(f"{family_id}: prevention boundary must be one of {sorted(FAMILY_BOUNDARIES)}")
            raw_guard = prevention.get("guard_reference")
            if raw_guard is not None:
                if not _is_non_empty_str(raw_guard):
                    errors.append(f"{family_id}: guard_reference must be a non-empty string when present")
                else:
                    guard_reference = str(raw_guard)
                    problem = _validate_reference_target(guard_reference, role="guard")
                    if problem:
                        errors.append(f"{family_id}: invalid guard_reference {guard_reference!r}: {problem}")
                        guard_reference = ""

        evidence = family.get("regression_evidence")
        resolvable_tests = 0
        if not isinstance(evidence, list):
            errors.append(f"{family_id}: regression_evidence must be a list of pytest targets")
        else:
            for reference in evidence:
                if not _is_non_empty_str(reference):
                    errors.append(f"{family_id}: regression_evidence entries must be non-empty strings")
                    continue
                problem = _validate_reference_target(str(reference), role="test")
                if problem:
                    errors.append(f"{family_id}: invalid regression_evidence {reference!r}: {problem}")
                else:
                    resolvable_tests += 1

        sources = family.get("sources")
        if not isinstance(sources, list) or not [item for item in sources if _is_non_empty_str(item)]:
            errors.append(f"{family_id}: sources must record where the family was established")

        stage = family.get("lifecycle")
        if stage not in EXPECTED_STAGES:
            errors.append(f"{family_id}: lifecycle must be one of the canonical stages {list(EXPECTED_STAGES)}")
            continue
        stage_index = EXPECTED_STAGES.index(stage)

        if stage_index >= EXPECTED_STAGES.index("regression-tested") and resolvable_tests == 0:
            errors.append(
                f"{family_id}: {stage} requires at least one resolvable regression test; a family without one "
                "is only recorded"
            )
        if stage_index >= EXPECTED_STAGES.index("locally-enforced"):
            if not guard_reference:
                errors.append(
                    f"{family_id}: {stage} requires a resolvable guard_reference; an old test alone is detection, "
                    "not enforcement"
                )
            if boundary not in MACHINE_BOUNDARIES:
                errors.append(f"{family_id}: {stage} requires a machine prevention boundary, not {boundary!r}")
        if stage == "prevented":
            if boundary != "merge-gate":
                errors.append(f"{family_id}: prevented requires a merge-gate boundary, not {boundary!r}")
            entry = explicit.get(family_id)
            if not isinstance(entry, dict) or entry.get("state") != "prevented":
                errors.append(
                    f"{family_id}: prevented requires explicit merge-enforcement evidence in "
                    "DEFECT_PREVENTION_LIFECYCLE.json"
                )

    for family_id in sorted(set(explicit) & seen):
        entry = explicit[family_id]
        state = entry.get("state") if isinstance(entry, dict) else None
        declared = next(
            family.get("lifecycle") for family in families if isinstance(family, dict) and family.get("id") == family_id
        )
        if state != declared:
            errors.append(
                f"{family_id}: lifecycle stage {declared!r} disagrees with its explicit enforcement state {state!r}"
            )

    return errors


REVIEWER_COLLECTOR_WORKFLOW = ".github/workflows/hunter-reviewer-collector.yml"


def validate_review_after_remediation_boundary() -> list[str]:
    """DFF-024: a remediated exact head must still be able to be reviewed again.

    Issue #461 / PR #473: every reviewer invocation was keyed by head and claims
    alone, and the collector run correlating those invocations was keyed the same
    way. Once a cycle had spent them, resolving the blocking findings it produced
    could not buy another review of that immutable head, so the candidate was
    stuck reporting MISSING_REVIEW_AUTHORITY with nothing left that could clear
    it. The repair is a remediation generation, and this guard checks the three
    properties that make it both effective and safe -- as semantic invariants of
    the live implementation rather than as wording:

    1. the generation actually separates identities, so a new generation buys a
       real new invocation and an unchanged one buys nothing;
    2. the generation survives a round trip through the trigger a reviewer
       receives, so the collector can tell its own invocations apart; and
    3. it is derived from trusted state and bounded, so it can never become an
       unbounded reviewer retry.
    """

    errors: list[str] = []
    try:
        import hunter_review_orchestrator as orchestration
        import hunter_reviewer_collector as collector
    except Exception as exc:  # pragma: no cover - import failure is itself the defect
        return [f"review-after-remediation modules are unavailable: {type(exc).__name__}: {exc}"]

    head, claims = "a" * 40, "d" * 64
    first, second = "0" * 15 + "1", "0" * 15 + "2"
    base = orchestration.BASE_GENERATION_ID

    # (1) identity separation
    if collector.invocation_key(head, claims, "codex", 1, base) != collector.invocation_key(head, claims, "codex", 1):
        errors.append("the base remediation generation must reproduce the pre-remediation invocation identity")
    keys = {collector.invocation_key(head, claims, "codex", 1, item) for item in (base, first, second)}
    if len(keys) != 3:
        errors.append("a reviewer invocation identity must separate remediation generations")
    if collector.invocation_key(head, claims, "codex", 1, first) != collector.invocation_key(
        head, claims, "codex", 1, first
    ):
        errors.append("a reviewer invocation identity must be stable within one remediation generation")
    names = {orchestration.collector_run_name(1, head, item) for item in (base, first, second)}
    if len(names) != 3 or orchestration.collector_run_name(1, head, base) != orchestration.collector_run_name(1, head):
        errors.append("the collector run name must correlate one run per remediation generation")

    # A separated identity function is not enough: the seam that actually adopts
    # an already-posted reviewer trigger has to consume it, or a superseded
    # generation's trigger is adopted forever and no reviewer is asked again.
    def marker(generation: str) -> str:
        backend = collector.GitHubBackend("owner/repo", "", 1, head, claims, 1, 1, generation)
        return backend.invocation_marker({"id": "codex"}, 1)

    if len({marker(item) for item in (base, first, second)}) != 3 or marker(first) != marker(first):
        errors.append("reviewer trigger adoption must separate remediation generations")

    # (2) trigger round trip
    native_agent = {
        "id": "codex",
        "trigger_method": "github-pr-comment:@codex review",
        "github_login": "chatgpt-codex-connector[bot]",
    }
    api_agent = {"id": "gemini", "trigger_method": "api:gemini"}
    for parse, body in (
        (collector.parse_native_trigger, collector.trigger_body(head, claims, native_agent, 1, 1, 1, first)),
        (collector.parse_api_trigger, collector.api_trigger_body(head, claims, api_agent, 1, 1, 1, first)),
    ):
        parsed = parse(body)
        if not isinstance(parsed, dict) or parsed.get("remediation_generation_id") != first:
            errors.append("a reviewer trigger must carry the remediation generation it was minted for")
        if parse(body.replace(first, second)) is not None:
            errors.append("a reviewer trigger must not verify against a substituted remediation generation")

    # (3) trusted derivation and bounds
    resolved = orchestration.BlockingThread("PRRT_1", 1, "2026-09-18T01:35:24Z", True)
    other = orchestration.BlockingThread("PRRT_2", 2, "2026-09-18T01:35:24Z", True)
    identities = {
        orchestration.remediation_generation_id(head, claims, ()),
        orchestration.remediation_generation_id(head, claims, (resolved,)),
        orchestration.remediation_generation_id(head, claims, (resolved, other)),
        orchestration.remediation_generation_id("b" * 40, claims, (resolved,)),
        orchestration.remediation_generation_id(head, "e" * 64, (resolved,)),
    }
    if len(identities) != 5:
        errors.append("a remediation generation must bind the exact head, the claims digest and the resolved set")
    if orchestration.remediation_generation_id(head, claims, ()) != orchestration.remediation_generation_id(
        head, claims, []
    ):
        errors.append("a remediation generation must be a deterministic function of its evidence")
    if not isinstance(orchestration.MAX_REMEDIATION_GENERATIONS, int) or (
        orchestration.MAX_REMEDIATION_GENERATIONS < 1
    ):
        errors.append("remediation generations must be bounded by a positive budget")
    cycle = orchestration.ReviewCycle(1, head, "WAITING_FOR_REVIEWER", "", 1, "", "d" * 64, first)
    if orchestration.remediation_generation_admissible("owner/repo", "", cycle, first) is not False:
        errors.append("an unchanged remediation generation must never authorise another reviewer invocation")

    # (4) Suppressing dispatch for an exact-head Codex clear must use governance's
    # latest-review semantics. Governance keeps only the newest admissible review,
    # so an older clear that a later finding supersedes must adopt nothing in any
    # consumer, or dispatch is suppressed for evidence governance then refuses.
    import hunter_governance_review_v2 as governance

    clear_body = f"Codex Review: Didn't find any major issues.\n\n**Reviewed commit:** `{head[:10]}`"

    def codex_review(review_id: int, when: str, body: str, state: str = "COMMENTED") -> dict[str, Any]:
        return {
            "id": review_id,
            "user": {"login": governance.reviewer_login({"id": "codex"})},
            "state": state,
            "body": body,
            "commit_id": head,
            "submitted_at": when,
            "trigger_claims_id": claims,
        }

    older = codex_review(1, "2026-09-30T09:00:00Z", clear_body)
    finding = codex_review(2, "2026-09-30T10:00:00Z", "### Codex Review\n\nFound issues.\n\n**P1** unsafe bypass")
    try:
        if not governance.latest_codex_review_is_exact_head_clear([older], head, claims):
            errors.append("a latest exact-head Codex clear must be adopted")
        if governance.latest_codex_review_is_exact_head_clear([older, finding], head, claims):
            errors.append("a Codex clear superseded by a later finding must not be adopted")
        try:
            governance.latest_codex_review_is_exact_head_clear([older, "malformed"], head, claims)
            errors.append("a malformed review record must fail the collection closed")
        except ValueError:
            pass
    except Exception as exc:
        errors.append(f"latest Codex review selection failed: {type(exc).__name__}: {exc}")
    for module in (orchestration, collector):
        source = inspect.getsource(module)
        if "latest_codex_review_is_exact_head_clear" not in source:
            errors.append(f"{module.__name__} must use governance's latest Codex review selection")

    # The generation must be derived where the dispatch decision is made. A
    # derivation nothing consumes would leave the orchestrator dispatching the
    # base generation forever, with every identity above still perfectly correct.
    try:
        tree = ast.parse((ROOT / "scripts/hunter_review_orchestrator.py").read_text(encoding="utf-8"))
    except (OSError, SyntaxError) as exc:
        return [*errors, f"trusted review orchestrator source is unreadable: {type(exc).__name__}: {exc}"]
    ensure_current = next(
        (n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "ensure_current"),
        None,
    )
    if ensure_current is None or not any(
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "current_remediation_generation"
        for node in ast.walk(ensure_current)
    ):
        errors.append("the trusted orchestrator must derive the remediation generation where it decides to dispatch")

    import yaml

    workflow = ROOT / REVIEWER_COLLECTOR_WORKFLOW
    try:
        definition = yaml.safe_load(workflow.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        return [*errors, f"reviewer collector workflow is unreadable: {type(exc).__name__}: {exc}"]
    triggers = definition.get(True) if isinstance(definition, dict) else None
    inputs = ((triggers or {}).get("workflow_dispatch") or {}).get("inputs") or {}
    if "generation_id" not in inputs:
        errors.append("the reviewer collector workflow must accept the remediation generation it is dispatched for")
    steps = [
        step
        for job in (definition.get("jobs") or {}).values()
        if isinstance(job, dict)
        for step in (job.get("steps") or [])
        if isinstance(step, dict)
    ]
    if not any("--generation" in str(step.get("run") or "") for step in steps):
        errors.append("the reviewer collector workflow must forward the remediation generation to the collector")
    return errors


#: A defect whose prevention cannot yet name an executable regression selector must
#: say so with this exact marker rather than cite a file or symbol that does not exist.
UNVERIFIED_DEFECT_SELECTOR = "UNVERIFIED: targeted regression required"


def _validate_defect_regression_selector(defect_id: str, selector: Any) -> list[str]:
    """Every declared defect regression selector must name evidence that exists.

    A registry entry points reviewers at the test that is supposed to hold the line,
    so a selector that resolves to nothing reads as enforcement that is not there.
    The explicit placeholder is the only honest way to record that no executable
    regression exists yet; anything else has to resolve.
    """
    if selector is None:
        return []
    if not _is_non_empty_str(selector):
        return [f"{defect_id}: test selector must be a non-empty string"]
    text = str(selector).strip()
    if text == UNVERIFIED_DEFECT_SELECTOR:
        return []
    errors: list[str] = []
    for part in (token.strip() for token in text.split(";")):
        if not part:
            continue
        if "::" in part:
            problem = _validate_reference_target(part, role="test")
            if problem:
                errors.append(f"{defect_id}: test selector {part!r} is invalid: {problem}")
        elif not (ROOT / part).is_file():
            errors.append(f"{defect_id}: test selector {part!r} points at a file that does not exist")
    return errors


def validate_defect_prevention_lifecycle() -> list[str]:
    errors: list[str] = []
    registry = _load_object(REGISTRY_PATH)
    lifecycle = _load_object(LIFECYCLE_PATH)

    if lifecycle.get("version") != 1:
        errors.append("DEFECT_PREVENTION_LIFECYCLE version must be 1")

    stages = lifecycle.get("stages")
    if stages != list(EXPECTED_STAGES):
        errors.append("defect prevention stages must match the canonical ordered lifecycle")

    legacy = lifecycle.get("legacy_status_semantics")
    if not isinstance(legacy, dict) or legacy.get("guarded") != "detected":
        errors.append("legacy guarded status must map to detected, not prevented")

    family_semantics = lifecycle.get("family_lifecycle_semantics")
    if not isinstance(family_semantics, dict):
        errors.append("defect prevention lifecycle must declare family_lifecycle_semantics")
    else:
        for field in ("authority", "purpose", "rule", "guard"):
            if not _is_non_empty_str(family_semantics.get(field)):
                errors.append(f"family_lifecycle_semantics must declare {field}")
        guard_reference = family_semantics.get("guard")
        if _is_non_empty_str(guard_reference):
            problem = _validate_reference_target(str(guard_reference), role="guard")
            if problem:
                errors.append(f"family_lifecycle_semantics guard {guard_reference!r} is invalid: {problem}")

    defects = registry.get("defects")
    if not isinstance(defects, list):
        return errors + ["DEFECT_REGISTRY defects must be a list"]

    registry_ids: set[str] = set()
    statuses: set[str] = set()
    for index, defect in enumerate(defects):
        if not isinstance(defect, dict):
            errors.append(f"registry defect #{index} must be an object")
            continue
        defect_id = defect.get("id")
        status = defect.get("status")
        if not isinstance(defect_id, str) or not defect_id:
            errors.append(f"registry defect #{index} has invalid id")
            continue
        if defect_id in registry_ids:
            errors.append(f"duplicate defect id: {defect_id}")
        registry_ids.add(defect_id)
        if not isinstance(status, str) or not status:
            errors.append(f"{defect_id}: status must be a non-empty string")
        else:
            statuses.add(status)
        errors.extend(_validate_defect_regression_selector(defect_id, defect.get("test")))

    if isinstance(legacy, dict):
        for status in sorted(statuses):
            if status not in legacy:
                errors.append(f"legacy registry status has no prevention semantics: {status}")

    explicit = lifecycle.get("explicit_enforcement")
    if not isinstance(explicit, dict):
        return errors + ["explicit_enforcement must be an object"]

    for defect_id, evidence in explicit.items():
        if defect_id not in registry_ids:
            errors.append(f"explicit enforcement references unknown defect: {defect_id}")
            continue
        if not isinstance(evidence, dict):
            errors.append(f"{defect_id}: enforcement evidence must be an object")
            continue
        state = evidence.get("state")
        if state not in EXPECTED_STAGES:
            errors.append(f"{defect_id}: unknown enforcement state {state!r}")
            continue
        stage_index = EXPECTED_STAGES.index(state)
        if stage_index >= EXPECTED_STAGES.index("merge-enforced"):
            for field in REQUIRED_ENFORCEMENT_FIELDS:
                value = evidence.get(field)
                if not isinstance(value, str) or not value.strip():
                    errors.append(f"{defect_id}: {state} requires non-empty {field} evidence")
        if state == "prevented" and evidence.get("recurrence") is None:
            errors.append(f"{defect_id}: prevented state requires recurrence escalation")

    errors.extend(validate_recurring_defect_families(registry, lifecycle))
    errors.extend(validate_review_after_remediation_boundary())
    try:
        import hunter_governance_cutover_preflight as cutover_preflight

        errors.extend(cutover_preflight.validate_cutover_contract())
    except Exception as exc:
        errors.append(f"governance cutover prevention guard unavailable: {type(exc).__name__}: {exc}")
    errors.extend(validate_code_write_policy())
    errors.extend(validate_reviewer_finding_dispositions())
    errors.extend(validate_historical_defect_backfill())
    return errors


def _module_assignment(tree: ast.Module, name: str) -> ast.expr | None:
    for node in tree.body:
        if isinstance(node, ast.Assign):
            if any(isinstance(target, ast.Name) and target.id == name for target in node.targets):
                return node.value
        elif isinstance(node, ast.AnnAssign):
            if isinstance(node.target, ast.Name) and node.target.id == name:
                return node.value
    return None


def _run_preflight_uses_normal_gate_sequence(tree: ast.Module) -> bool:
    for node in tree.body:
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) or node.name != "run_preflight":
            continue
        for child in ast.walk(node):
            if not isinstance(child, ast.Call):
                continue
            if not isinstance(child.func, ast.Name) or child.func.id != "run_quality_gates":
                continue
            if any(isinstance(argument, ast.Name) and argument.id == "NORMAL_QUALITY_GATES" for argument in child.args):
                return True
    return False


def _workflow_has_unconditional_exit_before_preflight(content: str) -> bool:
    lines = content.splitlines()
    command_index = next(
        (index for index, line in enumerate(lines) if "python scripts/hunter_pr_preflight.py" in line),
        None,
    )
    if command_index is None:
        return False

    command_indent = len(lines[command_index]) - len(lines[command_index].lstrip())
    for line in lines[:command_index]:
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or stripped != "exit 0":
            continue
        indent = len(line) - len(line.lstrip())
        if indent <= command_indent:
            return True
    return False


def _forbidden_addopt(token: str) -> str | None:
    """The forbidden option ``token`` spells, or ``None``.

    Matched on the option itself rather than on the raw text, so ``-k slow``,
    ``-kslow``, ``--maxfail=1`` and ``--ignore tests/`` are all the same finding,
    and a value that merely looks like an option (``-m`` inside a quoted marker
    expression) is not one -- the caller has already tokenized with shell rules,
    so only actual argument positions reach here.
    """
    if not token.startswith("-"):
        return None
    option = token.split("=", 1)[0]
    if option in FORBIDDEN_CANDIDATE_ADDOPTS:
        return option
    for short in _ATTACHABLE_SHORT_ADDOPTS:
        if token.startswith(short) and len(token) > len(short):
            return short
    return None


def _declared_candidate_addopts(candidate_root: Path) -> tuple[list[tuple[str, str]], list[str]]:
    """Every ``addopts`` a candidate declares, with where it declared it.

    Reads the four sources pytest itself reads. An unreadable or malformed one is
    an error rather than an omission: a rule derived from a file that failed to
    parse would silently pass everything it could not see.
    """
    declarations: list[tuple[str, str]] = []
    errors: list[str] = []
    for relative in CANDIDATE_PYTEST_CONFIG_SOURCES:
        path = candidate_root / relative
        if not path.is_file():
            continue
        try:
            if relative == "pyproject.toml":
                document = tomllib.loads(path.read_text(encoding="utf-8"))
                section = document.get("tool", {}).get("pytest", {}).get("ini_options", {})
                sections = {"[tool.pytest.ini_options]": section} if isinstance(section, dict) else {}
            else:
                parser = configparser.ConfigParser()
                parser.read_string(path.read_text(encoding="utf-8"))
                sections = {
                    f"[{name}]": dict(parser[name]) for name in ("pytest", "tool:pytest") if parser.has_section(name)
                }
        except (OSError, UnicodeError, ValueError, configparser.Error) as exc:
            errors.append(f"candidate pytest configuration is unreadable: {relative} ({type(exc).__name__}: {exc})")
            continue

        for label, values in sections.items():
            declared = values.get("addopts")
            if declared is None:
                continue
            if isinstance(declared, str):
                declarations.append((f"{relative} {label}", declared))
            elif isinstance(declared, list) and all(isinstance(item, str) for item in declared):
                declarations.append((f"{relative} {label}", " ".join(declared)))
            else:
                errors.append(f"candidate {relative} {label} addopts must be a string or a list of strings")
    return declarations, errors


def validate_candidate_pytest_configuration(candidate_root: Path) -> list[str]:
    """Refuse a candidate whose own pytest configuration rewrites its validation.

    The trusted controller runs the repository's ``pytest`` gate *inside* the
    candidate tree, so the candidate's own configuration is read by the run that
    is supposed to prove the candidate. Two things must not reach it: a worker
    requirement of an environment the candidate does not provision, and anything
    that decides which tests are selected. Checked here, from trusted code and
    before any gate executes, rather than only by a test the candidate owns.
    """
    declarations, errors = _declared_candidate_addopts(candidate_root)
    for where, declared in declarations:
        try:
            tokens = shlex.split(declared)
        except ValueError as exc:
            errors.append(f"candidate {where} addopts is not parseable ({exc})")
            continue
        index = 0
        while index < len(tokens):
            token = tokens[index]
            option = _forbidden_addopt(token)
            if option is None:
                if token == "-p" and tokens[index + 1 : index + 2] == ["no:cacheprovider"]:
                    index += 2
                    continue
                safe = (
                    token
                    in {
                        "-q",
                        "-v",
                        "-vv",
                        "-ra",
                        "-rA",
                        "--strict-markers",
                        "--strict-config",
                        "--no-header",
                        "--no-summary",
                    }
                    or re.fullmatch(r"--durations=[0-9]+", token) is not None
                    or re.fullmatch(r"--color=(yes|no|auto)", token) is not None
                    or re.fullmatch(r"--tb=(auto|long|short|line|native|no)", token) is not None
                )
                if not safe:
                    option = token
            if option is not None:
                errors.append(
                    f"candidate {where} addopts declares {option}, which changes what its own trusted "
                    f"validation runs: {declared.strip()!r}"
                )
            index += 1
    return errors


# Only classified knobs may change. A relaxation can be admitted by a prior,
# independently reviewed validator release that pins the exact target config
# bytes. The default has no exceptional pin; never accept a candidate pin.
TRUSTED_CONFIG_RELAXATION_SHA256: frozenset[str] = frozenset()
# A gate-list transition is admitted only by a pin committed in a previously
# independently reviewed validator release. No alternate list is admitted now.
TRUSTED_GATE_TRANSITION_SHA256: frozenset[str] = frozenset()


def _gate_definition_digest(gates: tuple[tuple[str, tuple[str, ...]], ...]) -> str:
    return hashlib.sha256(json.dumps(gates, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()


def _trusted_gate_definition_allowed(gates: tuple[tuple[str, tuple[str, ...]], ...]) -> bool:
    if gates == TRUSTED_CANDIDATE_QUALITY_GATES:
        return True
    # A pin cannot remove, reorder or rename an independently required gate.
    if tuple(name for name, _ in gates) != tuple(name for name, _ in TRUSTED_CANDIDATE_QUALITY_GATES):
        return False
    if any(not command or not all(isinstance(arg, str) and arg for arg in command) for _, command in gates):
        return False
    return _gate_definition_digest(gates) in TRUSTED_GATE_TRANSITION_SHA256


_CONFIG_RULES = {
    "ruff": {
        "line-length": "smaller",
        "target-version": "equal",
        "extend-exclude": "subset",
        "lint": {
            "select": "superset",
            "ignore": "subset",
        },
    },
    "black": {
        "line-length": "smaller",
        "target-version": "equal",
        "extend-exclude": "same-or-empty",
    },
    "mypy": {
        "python_version": "equal",
        "files": "superset",
        "exclude": "same-or-empty",
        "warn_unused_configs": "true-or-equal",
        "disable_error_code": "subset",
    },
    "pytest": {
        "ini_options": {
            "pythonpath": "equal",
            "testpaths": "equal",
            "addopts": "validated-addopts",
        },
    },
}
_OPTIONAL_TIGHTENING_RULES = {"subset", "same-or-empty", "validated-addopts"}


def _config_value_is_nonweakening(rule: str, previous: Any, proposed: Any) -> bool:
    if rule == "equal":
        return type(previous) is type(proposed) and previous == proposed
    if rule == "smaller":
        return type(previous) is int and type(proposed) is int and 0 < proposed <= previous
    if rule in {"subset", "superset"}:
        if not isinstance(previous, list) or not isinstance(proposed, list):
            return False
        if not all(isinstance(item, str) for item in previous + proposed):
            return False
        return set(proposed) <= set(previous) if rule == "subset" else set(proposed) >= set(previous)
    if rule == "same-or-empty":
        return isinstance(proposed, str) and (proposed == previous or proposed == "")
    if rule == "true-or-equal":
        return type(proposed) is bool and type(previous) is bool and (proposed or proposed == previous)
    if rule == "validated-addopts":
        return isinstance(proposed, str) or (
            isinstance(proposed, list) and all(isinstance(item, str) for item in proposed)
        )
    return False


def _compare_tool_config(
    rules: Mapping[str, Any],
    trusted: Mapping[str, Any],
    candidate: Mapping[str, Any],
    prefix: str,
    *,
    relaxation_pinned: bool,
) -> list[str]:
    errors: list[str] = []
    # Unknown keys cannot be legitimised by a relaxation pin.
    for name in sorted(set(candidate) - set(rules)):
        errors.append(f"unclassified candidate configuration: {prefix}.{name}")
    for name, rule in rules.items():
        key = f"{prefix}.{name}"
        prior_present = name in trusted
        candidate_present = name in candidate
        if not prior_present and not candidate_present:
            continue
        if isinstance(rule, dict):
            prior, proposed = trusted.get(name, {}), candidate.get(name, {})
            if not isinstance(prior, dict) or not isinstance(proposed, dict):
                errors.append(f"invalid candidate configuration mapping: {key}")
            else:
                errors.extend(
                    _compare_tool_config(
                        rule, prior, proposed, key, relaxation_pinned=relaxation_pinned and name != "pytest"
                    )
                )
            continue
        if not candidate_present:
            if prior_present and rule not in _OPTIONAL_TIGHTENING_RULES and not relaxation_pinned:
                errors.append(f"candidate removed required configuration: {key}")
            continue
        if not prior_present:
            if rule != "validated-addopts":
                errors.append(f"unclassified candidate configuration baseline: {key}")
            elif not _config_value_is_nonweakening(rule, "", candidate[name]):
                errors.append(f"invalid candidate configuration: {key}")
            continue
        if not _config_value_is_nonweakening(rule, trusted[name], candidate[name]) and not (
            relaxation_pinned and rule != "validated-addopts"
        ):
            errors.append(f"candidate weakens trusted configuration: {key}")
    return errors


def validate_candidate_tool_configuration(
    candidate_root: Path,
    *,
    trusted_root: Path = ROOT,
) -> list[str]:
    """Compare actual tool configuration with the previously trusted tree."""
    import hunter_validation_receipt as receipt

    try:
        trusted_path = trusted_root / "pyproject.toml"
        proposed_path = candidate_root / "pyproject.toml"
        if proposed_path.is_symlink() or trusted_path.is_symlink():
            return ["candidate or trusted pyproject.toml is a symbolic link"]
        trusted_data = tomllib.loads(trusted_path.read_text(encoding="utf-8"))
        proposed_bytes = proposed_path.read_bytes()
        proposed_data = tomllib.loads(proposed_bytes.decode("utf-8"))
        trusted_tools = trusted_data.get("tool", {})
        proposed_tools = proposed_data.get("tool", {})
        if not isinstance(trusted_tools, dict) or not isinstance(proposed_tools, dict):
            return ["candidate or trusted tool configuration is malformed"]
    except (OSError, UnicodeError, ValueError) as exc:
        return [f"candidate tool configuration is unreadable: {type(exc).__name__}: {exc}"]

    pinned = hashlib.sha256(proposed_bytes).hexdigest() in TRUSTED_CONFIG_RELAXATION_SHA256
    errors = _compare_tool_config(
        _CONFIG_RULES,
        {key: value for key, value in trusted_tools.items() if key in _CONFIG_RULES},
        {key: value for key, value in proposed_tools.items() if key in _CONFIG_RULES},
        "tool",
        relaxation_pinned=pinned,
    )
    # The canonical root pyproject is the only registered active tool config.
    # An already-tracked fixture config on the trusted tree may remain byte
    # identical, but a new or altered side config must not win tool discovery.
    for name in sorted(receipt.TOOL_CONFIG_BASENAMES):
        for path in candidate_root.rglob(name):
            relative = path.relative_to(candidate_root)
            if relative.as_posix() == "pyproject.toml":
                continue
            original = trusted_root / relative
            try:
                unchanged = (
                    not path.is_symlink()
                    and original.is_file()
                    and not original.is_symlink()
                    and path.read_bytes() == original.read_bytes()
                )
            except OSError:
                unchanged = False
            if not unchanged:
                errors.append(f"unregistered candidate tool configuration: {relative.as_posix()}")
    return errors


def validate_candidate_preflight_definition(candidate_root: Path) -> list[str]:
    errors: list[str] = []
    workflow_path = candidate_root / ".github" / "workflows" / "hunter-pre-pr-preflight.yml"
    script_path = candidate_root / "scripts" / "hunter_pr_preflight.py"

    if not workflow_path.is_file():
        errors.append(f"candidate preflight workflow missing: {workflow_path}")
    else:
        content = workflow_path.read_text(encoding="utf-8")
        if "python scripts/hunter_pr_preflight.py" not in content:
            errors.append("candidate preflight workflow does not invoke scripts/hunter_pr_preflight.py")
        elif _workflow_has_unconditional_exit_before_preflight(content):
            errors.append("candidate preflight workflow contains unconditional exit 0 before preflight execution")

    if not script_path.is_file():
        errors.append(f"candidate preflight script missing: {script_path}")
    else:
        code = script_path.read_text(encoding="utf-8")
        try:
            tree = ast.parse(code, filename=str(script_path))
            gates_node = _module_assignment(tree, "NORMAL_QUALITY_GATES")
            if gates_node is None:
                errors.append("candidate preflight script defines no module-level NORMAL_QUALITY_GATES")
            else:
                try:
                    candidate_gates = ast.literal_eval(gates_node)
                except (TypeError, ValueError):
                    errors.append("candidate preflight script NORMAL_QUALITY_GATES is not a literal gate sequence")
                else:
                    normalized = tuple((str(name), tuple(command)) for name, command in candidate_gates)
                    if not _trusted_gate_definition_allowed(normalized):
                        errors.append(
                            "candidate preflight script NORMAL_QUALITY_GATES must match the trusted required labels and commands"
                        )
            if not _run_preflight_uses_normal_gate_sequence(tree):
                errors.append("candidate preflight run_preflight does not execute NORMAL_QUALITY_GATES")
        except (SyntaxError, TypeError, ValueError) as exc:
            errors.append(f"candidate preflight script structure error: {exc}")

    errors.extend(validate_candidate_pytest_configuration(candidate_root))
    errors.extend(validate_candidate_tool_configuration(candidate_root))

    return errors


def trusted_parallel_runner_problem() -> str | None:
    """Why this environment cannot execute the trusted parallel lane, or ``None``.

    Asked of the interpreter that is about to launch the gate chain, which is the
    trusted default-branch environment itself -- never of the candidate. The
    candidate's own configuration, dependency manifests and pins live in a
    separate checkout that this environment never installs from, so nothing a
    candidate declares can add, remove, downgrade or substitute the runner that
    executes its validation.
    """
    if importlib.util.find_spec(TRUSTED_PARALLEL_RUNNER_PLUGIN) is None:
        return (
            f"the trusted parallel test runner {TRUSTED_PARALLEL_RUNNER_DISTRIBUTION} does not import as "
            f"{TRUSTED_PARALLEL_RUNNER_PLUGIN!r} in the trusted environment"
        )
    try:
        metadata.version(TRUSTED_PARALLEL_RUNNER_DISTRIBUTION)
    except metadata.PackageNotFoundError:
        return (
            f"the trusted parallel test runner {TRUSTED_PARALLEL_RUNNER_DISTRIBUTION} is not an installed "
            "distribution in the trusted environment"
        )
    return None


def trusted_lane_problem(addopts: str) -> str | None:
    """Why the declared trusted pytest lane may not be executed, or ``None``.

    Two refusals, both fail-closed. A declaration this environment cannot honour
    is refused rather than run some other way: a lane that quietly became serial
    would publish a different execution under the same proof name, and the
    difference would be invisible in the status it produces. A declaration that
    is not exactly the canonical distribution-only lane is refused too, because
    that is the only surface on which selection could be narrowed -- `-k`, `-m`,
    `--deselect`, `--ignore`, `-x`, `--lf` or a path would all arrive here.

    An empty declaration is the serial trusted lane and stays valid. Parallelism
    is a speed property, never a proof property: the gate chain, the commands and
    the tests selected are identical either way, so nothing is weakened by
    running without it -- only by running something other than what was declared.
    """
    tokens = tuple(addopts.split())
    if not tokens:
        return None
    if tokens != TRUSTED_PARALLEL_LANE:
        return (
            f"PYTEST_ADDOPTS declares {' '.join(tokens)}, which is not the canonical trusted "
            f"distribution-only lane {' '.join(TRUSTED_PARALLEL_LANE)}"
        )
    return trusted_parallel_runner_problem()


def verify_trusted_parallel_runner() -> int:
    """Report whether the trusted environment can run the parallel candidate lane."""
    problem = trusted_parallel_runner_problem()
    if problem is not None:
        print(f"[Trusted Parallel Runner] FAIL: {problem}")
        print(
            "[Trusted Parallel Runner] FAIL: the trusted candidate lane declares parallel execution and "
            "must not silently run serially under the same proof name."
        )
        return 2
    version = metadata.version(TRUSTED_PARALLEL_RUNNER_DISTRIBUTION)
    print(
        f"[Trusted Parallel Runner] PASS: {TRUSTED_PARALLEL_RUNNER_DISTRIBUTION} {version} is provisioned by the "
        f"trusted default branch; lane: pytest {' '.join(TRUSTED_PARALLEL_LANE)}"
    )
    return 0


def run_candidate_quality_gates(candidate_root: Path) -> int:
    """Execute the candidate through an immutable trusted gate list.

    The candidate dispatcher is deliberately not used as proof authority. A PR may
    edit hunter_pr_preflight.py, but it cannot remove or bypass a gate from this
    trusted controller because every required command is launched here directly.
    """
    if not candidate_root.is_dir():
        print(f"[Trusted Candidate Gates] FAIL: candidate root missing: {candidate_root}")
        return 2

    env = os.environ.copy()
    env["GITHUB_TOKEN"] = ""
    env["GH_TOKEN"] = ""
    env["HUNTER_TRUSTED_VALIDATION_ROOT"] = str(candidate_root.resolve())

    lane_problem = trusted_lane_problem(env.get("PYTEST_ADDOPTS", ""))
    if lane_problem is not None:
        print(f"[Trusted Candidate Gates] FAIL: {lane_problem}", flush=True)
        print(
            "[Trusted Candidate Gates] FAIL: the trusted lane executes what it declares or nothing at all; "
            "it does not fall back to a different execution under the same proof name.",
            flush=True,
        )
        return 2

    # Gate implementations must come from the trusted checkout, not the PR.
    trusted_root = Path(__file__).resolve().parents[1]
    for name, command in TRUSTED_CANDIDATE_QUALITY_GATES:
        if len(command) >= 2 and command[0] == "python" and command[1].startswith("scripts/"):
            command = (command[0], str(trusted_root / command[1]), *command[2:])
        printable = " ".join(command)
        print(f"[Trusted Candidate Gates] {name}: {printable}", flush=True)
        if name == "Pytest" and (candidate_root / ".git").exists():
            from hunter_pr_preflight import candidate_priority_paths, prioritized_pytest_environment

            with prioritized_pytest_environment(
                env, candidate_priority_paths(trusted_root, candidate_root)
            ) as test_env:
                completed = subprocess.run(command, cwd=candidate_root, env=test_env, check=False)
        else:
            completed = subprocess.run(command, cwd=candidate_root, env=env, check=False)
        if completed.returncode != 0:
            print(
                f"[Trusted Candidate Gates] FAIL: {name} exited {completed.returncode}",
                flush=True,
            )
            return completed.returncode
        print(f"[Trusted Candidate Gates] PASS: {name}", flush=True)

    print("[Trusted Candidate Gates] PASS: immutable trusted gate chain executed", flush=True)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Hunter defect prevention lifecycle and candidate preflight validator")
    parser.add_argument(
        "--validate-candidate",
        type=Path,
        metavar="PATH",
        help="Validate proposed candidate preflight definition files at PATH without executing them.",
    )
    parser.add_argument(
        "--run-candidate-gates",
        type=Path,
        metavar="PATH",
        help="Execute every required candidate quality gate from the trusted controller.",
    )
    parser.add_argument(
        "--verify-parallel-runner",
        action="store_true",
        help=(
            "Verify that the trusted environment has the parallel test runner its candidate lane declares, "
            "failing loudly rather than letting the lane degrade into a different execution."
        ),
    )
    parser.add_argument(
        "--rehearse-governance-recovery",
        type=Path,
        metavar="FIXTURE",
        help="Evaluate a synthetic JSON fixture by filename in the current directory without live authority.",
    )
    args = parser.parse_args()

    if args.rehearse_governance_recovery:
        if args.verify_parallel_runner or args.validate_candidate or args.run_candidate_gates:
            parser.error("recovery rehearsal cannot be combined with another operation")
        try:
            errors = verify_governance_recovery_rehearsal(
                _read_governance_recovery_rehearsal(args.rehearse_governance_recovery)
            )
        except (OSError, ValueError, RecursionError):
            errors = ["malformed or unreadable local rehearsal fixture"]
        print(
            json.dumps(
                {
                    "result": "BLOCKED" if errors else "OFFLINE_REHEARSAL_PASS",
                    "authorizes_live_action": False,
                    "errors": errors,
                }
            )
        )
        return 1 if errors else 0

    if args.verify_parallel_runner:
        return verify_trusted_parallel_runner()

    if args.validate_candidate:
        candidate_errors = validate_candidate_preflight_definition(args.validate_candidate)
        if candidate_errors:
            for message in candidate_errors:
                print(f"[Candidate Preflight Guard] FAIL: {message}")
            return 1
        print("[Candidate Preflight Guard] PASS: proposed candidate preflight definitions are complete and valid")
        return 0

    if args.run_candidate_gates:
        return run_candidate_quality_gates(args.run_candidate_gates)

    try:
        errors = validate_defect_prevention_lifecycle()
    except (OSError, json.JSONDecodeError, ValueError) as exception:
        print(f"[Defect Prevention Guard] FAIL: {exception}")
        return 2
    if errors:
        for message in errors:
            print(f"[Defect Prevention Guard] FAIL: {message}")
        return 1
    print("[Defect Prevention Guard] PASS: prevention lifecycle and code-write ingress policy are explicit and valid")
    coverage = historical_backfill_coverage()
    print(
        "[Defect Prevention Guard] PASS: historical backfill coverage: "
        f"{coverage['guarded_records']}/{coverage['confirmed_records']} confirmed records guarded, "
        f"{coverage['confirmed_families']} confirmed families; needs_guard="
        f"{coverage['needs_guard_records']} without_regression={coverage['families_without_regression']} "
        f"without_selector={coverage['families_without_selector']} without_gate="
        f"{coverage['families_without_gate']} duplicates_unmapped={coverage['duplicates_unmapped']}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
