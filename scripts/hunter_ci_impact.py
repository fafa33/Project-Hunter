"""Deterministic change-impact selection and pre-publication obligations.

This is a fast-fail optimization only: it never replaces required full-suite
proof. The preventive-obligation half derives executable known-defect checks
from exact candidate content and actually runs them at the repository-owned
push boundary. A recorded selector alone is never evidence.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import hunter_pre_ready_review as review
import hunter_validation_receipt as receipts
from hunter_workflow_state import (
    PREVENTIVE_OBLIGATION_SCHEMA as OBLIGATION_SCHEMA,
)
from hunter_workflow_state import (
    load_preventive_obligations as load_obligations,
)
from hunter_workflow_state import (
    path_matches_scope_entry,
)

ROOT = Path(__file__).resolve().parents[1]
_REVIEW_REQUEST_PATH = ".hunter/pre-ready-hostile-review.json"

#: Ambient inputs that must never cross into a preventive selector subprocess.
#: An inherited overlay silently changes which product code the selector imports
#: while the receipt remains bound to the candidate tree identity.
PREVENTIVE_ENV_DENYLIST: tuple[str, ...] = ("PYTEST_ADDOPTS", "HUNTER_575_PRODUCT_OVERLAY")


def preventive_environment() -> dict[str, str]:
    """A pytest environment derived from the trusted runner, not the caller."""

    env = dict(os.environ)
    for name in PREVENTIVE_ENV_DENYLIST:
        env.pop(name, None)
    return env


def classify_review_metadata_only(changed: list[str]) -> bool:
    """Conservative metadata-only signal; never an authorization to skip proof.

    Empty/unknown diffs and mixed security or code changes always return False.
    Consumers must independently validate exact-head/base and trusted receipts.
    """
    return bool(changed) and all(path == _REVIEW_REQUEST_PATH for path in changed)


def classify_cross_head_equivalence_candidate(
    *, changed: list[str], base_unchanged: bool, definitions_unchanged: bool, toolchain_unchanged: bool
) -> bool:
    """Signal only: an eligible metadata diff is NOT reusable proof.

    The canonical proof authority must separately bind new HEAD, run/attempt,
    job, digest and provenance before any required context can be satisfied.
    """
    return classify_review_metadata_only(changed) and base_unchanged and definitions_unchanged and toolchain_unchanged


def select_tests(changed: list[str], available: set[str]) -> tuple[bool, tuple[str, ...], str]:
    """Return full-proof requirement, focused tests and audit reason."""
    if not changed:
        return True, (), "empty diff or unknown provenance"
    selected: set[str] = set()
    for path in changed:
        if path.startswith("tests/") and path.endswith(".py") and path in available:
            selected.add(path)
        elif path.startswith("scripts/") and path.endswith(".py"):
            stem = Path(path).stem
            matches = {p for p in available if Path(p).stem in {f"test_{stem}", f"test_{stem.removeprefix('hunter_')}"}}
            if not matches:
                return True, (), f"unmapped script: {path}"
            selected.update(matches)
        else:
            return True, (), f"cross-cutting or unclassified path: {path}"
    return False, tuple(sorted(selected)), "mapped focused tests; full proof still required by policy"


# --- Preventive obligations -------------------------------------------------


def applicable_obligations(
    obligations: tuple[dict[str, Any], ...], changed_paths: tuple[str, ...]
) -> tuple[dict[str, Any], ...]:
    """Return obligations whose declared applicability covers a changed path."""
    return tuple(
        obligation
        for obligation in obligations
        if any(
            path_matches_scope_entry(path, str(entry))
            for path in changed_paths
            for entry in obligation["changed_paths"]
            if isinstance(entry, str) and entry.strip()
        )
    )


def _selector_file(selector: str) -> str:
    path, separator, _test = selector.partition("::")
    return path if separator else selector


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def evidence_digest(record: dict[str, Any]) -> str:
    return hashlib.sha256(_canonical(record).encode("utf-8")).hexdigest()


def _evidence_record(
    *,
    obligations: tuple[dict[str, Any], ...],
    content_identity: str,
    toolchain: dict[str, str],
    selectors: tuple[str, ...],
    exit_code: int,
    error: str = "",
) -> dict[str, Any]:
    record: dict[str, Any] = {
        "schema": OBLIGATION_SCHEMA,
        "content_identity": content_identity,
        "obligations": sorted(str(obligation["id"]) for obligation in obligations),
        "selectors": list(selectors),
        "test_inputs": [{"selector": selector, "exists": False} for selector in selectors],
        "toolchain": toolchain,
        "toolchain_identity": receipts.toolchain_identity(toolchain),
        "outcome": "passed" if exit_code == 0 else "blocked",
        "exit_code": exit_code,
        "trusted_proof": False,
    }
    if error:
        record["error"] = error
    return record


def _finalize_evidence(record: dict[str, Any]) -> dict[str, Any]:
    """Hash the finished record exactly once, never a previous digest."""
    record.pop("evidence_digest", None)
    record["evidence_digest"] = evidence_digest(record)
    return record


def _junit_counts(report: Path) -> dict[str, Any]:
    """Read objective execution counts and test identities from pytest's report."""
    try:
        root = ET.parse(report).getroot()
        suite = root if root.tag == "testsuite" else root.find("testsuite")
        if suite is None:
            raise ValueError("JUnit report has no testsuite")
        counts: dict[str, Any] = {
            name: int(suite.attrib.get(name, "0")) for name in ("tests", "failures", "errors", "skipped")
        }
        counts["cases"] = [
            f"{case.attrib.get('classname', '')}::{case.attrib.get('name', '')}" for case in suite.findall("testcase")
        ]
        return counts
    except (OSError, ET.ParseError, TypeError, ValueError) as exc:
        raise RuntimeError(f"focused JUnit report unavailable: {exc}") from exc


def _junit_case_identity(case: str) -> tuple[str, str] | None:
    module, separator, name = case.rpartition("::")
    return (module, name) if separator and module and name else None


def _junit_selector_identity(selector: str) -> tuple[str, str] | None:
    """Resolve a pytest node id to the (dotted module, test name) JUnit reports.

    Supports both module-level (``file.py::test``) and class-qualified
    (``file.py::Class::test``) selectors: pytest's JUnit ``classname`` is the
    dotted module plus the class, so the class segment must be folded into the
    module identity or a valid class-based selector is rejected as "not run".
    """
    parts = selector.split("::")
    if len(parts) < 2 or not parts[-1]:
        return None
    file_part, name = parts[0], parts[-1]
    module = file_part[:-3] if file_part.endswith(".py") else file_part
    module = module.replace("/", ".").removeprefix("./")
    class_parts = [segment for segment in parts[1:-1] if segment]
    if class_parts:
        module = ".".join([module, *class_parts]) if module else ".".join(class_parts)
    return (module, name) if module else None


def junit_success(
    counts: Mapping[str, Any],
    *,
    selectors: Sequence[str],
    returncode: int,
) -> tuple[bool, str]:
    """The single canonical decision for whether JUnit evidence proves required selectors ran."""
    if returncode != 0:
        return False, f"pytest returncode {returncode}"
    tests = counts.get("tests")
    failures = counts.get("failures")
    errors = counts.get("errors")
    skipped = counts.get("skipped")
    cases = counts.get("cases")
    if not isinstance(tests, int) or tests <= 0:
        return False, "no executed tests"
    if not isinstance(cases, (list, tuple)) or len(cases) != tests:
        return False, "JUnit case count does not match reported tests"
    if any(not isinstance(value, int) or value < 0 for value in (failures, errors, skipped)):
        return False, "malformed JUnit outcome counts"
    if failures or errors or skipped:
        return False, f"failures={failures} errors={errors} skipped={skipped}"
    actual = {_junit_case_identity(str(case)) for case in cases}
    required = {_junit_selector_identity(str(s)) for s in selectors if "::" in str(s)}
    if not required or None in required or not required.issubset(actual):
        return False, "required selectors did not execute"
    return True, ""


def _execute_selector(workspace: Path, selector: str, env: dict[str, str]) -> dict[str, Any]:
    """Run one selector and prove its assertions actually executed."""
    with tempfile.TemporaryDirectory(prefix="hunter-obligation-") as directory:
        report = Path(directory) / "junit.xml"
        completed = subprocess.run(
            (sys.executable, "-m", "pytest", "-q", f"--junitxml={report}", selector),
            cwd=workspace,
            env=env,
            check=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        try:
            counts = _junit_counts(report)
            error = ""
        except RuntimeError as exc:
            counts = {"tests": 0, "failures": 0, "errors": 0, "skipped": 0, "cases": []}
            error = str(exc)
    executed, problem = junit_success(counts, selectors=(selector,), returncode=completed.returncode)
    result: dict[str, Any] = {
        "selector": selector,
        "exists": True,
        "pytest_returncode": completed.returncode,
        "outcome": "executed" if executed else "blocked",
        **counts,
    }
    if error:
        result["error"] = error
    elif problem:
        result["error"] = f"JUnit evidence rejected: {problem}"
    return result


def execute_obligations(
    root: Path,
    obligations: tuple[dict[str, Any], ...],
    *,
    cwd: Path | None = None,
    include_consumers: bool = True,
) -> tuple[dict[str, Any], int]:
    """Run applicable selectors against exact content and bind the outcome."""
    workspace = cwd or root
    if include_consumers:
        obligations = tuple(
            {**item, "selectors": tuple(dict.fromkeys((*item["selectors"], *item.get("consumer_selectors", ()))))}
            for item in obligations
        )
    try:
        content_identity = receipts.content_identity(workspace)
        toolchain = receipts.measured_toolchain()
    except Exception as exc:  # noqa: BLE001 - absent evidence must fail closed
        selectors = tuple(sorted({selector for item in obligations for selector in item["selectors"]}))
        return (
            _finalize_evidence(
                _evidence_record(
                    obligations=obligations,
                    content_identity="",
                    toolchain={},
                    selectors=selectors,
                    exit_code=2,
                    error=f"{type(exc).__name__}: {exc}",
                )
            ),
            2,
        )
    selectors = tuple(sorted({selector for item in obligations for selector in item["selectors"]}))
    missing = [selector for selector in selectors if not (workspace / _selector_file(selector)).is_file()]
    if missing:
        return (
            _finalize_evidence(
                _evidence_record(
                    obligations=obligations,
                    content_identity=content_identity,
                    toolchain=toolchain,
                    selectors=selectors,
                    exit_code=2,
                    error="focused test selectors are missing: " + ", ".join(missing),
                )
            ),
            2,
        )
    env = preventive_environment()
    test_inputs = tuple(_execute_selector(workspace, selector, env) for selector in selectors)
    blocked = [item for item in test_inputs if item["outcome"] != "executed"]
    error = ""
    if blocked:
        error = "focused selectors did not execute successfully: " + ", ".join(
            f"{item['selector']}(tests={item['tests']}, skipped={item['skipped']}, "
            f"failures={item['failures']}, errors={item['errors']}, pytest_returncode={item['pytest_returncode']})"
            for item in blocked
        )
    code = 2 if blocked else 0
    record = _evidence_record(
        obligations=obligations,
        content_identity=content_identity,
        toolchain=toolchain,
        selectors=selectors,
        exit_code=code,
        error=error,
    )
    record["test_inputs"] = list(test_inputs)
    return _finalize_evidence(record), code


def registry_contract_obligations(
    workspace: Path,
    base: str,
    head: str,
) -> tuple[dict[str, Any], ...]:
    """Select changed obligation/family contracts, including their prior consumers.

    Path applicability alone cannot notice an edit to applicability itself.
    Compare the immutable registry blobs, ignoring unrelated source/prose churn.
    Retain prior selectors so removing an obligation cannot erase its own check.
    """
    documents = []
    versions = []
    for revision in (base, head):
        raw = subprocess.check_output(
            ("git", "show", f"{revision}:docs/DEFECT_REGISTRY.json"), cwd=workspace, text=True
        )
        document = json.loads(raw)
        with tempfile.TemporaryDirectory(prefix="hunter-registry-contract-") as directory:
            root = Path(directory)
            (root / "docs").mkdir()
            (root / "docs/DEFECT_REGISTRY.json").write_text(raw, encoding="utf-8")
            loaded, error = load_obligations(root)
        if error:
            raise ValueError(error)
        documents.append({family["id"]: family for family in document["families"]})
        versions.append({item["id"]: item for item in loaded})
    selected = []
    for ident in sorted(versions[0].keys() | versions[1].keys()):
        old, new = versions[0].get(ident), versions[1].get(ident)
        entries = [item for item in (old, new) if item is not None]
        families = {family for item in entries for family in item["families"]}
        family_changed = any(
            any(
                documents[0].get(family, {}).get(field) != documents[1].get(family, {}).get(field)
                for field in ("applicability", "regression_evidence")
            )
            for family in families
        )
        if old == new and not family_changed:
            continue
        selected.append(
            {
                **entries[-1],
                "selectors": tuple(dict.fromkeys(s for item in entries for s in item["selectors"])),
                "consumer_selectors": tuple(
                    dict.fromkeys(s for item in entries for s in item.get("consumer_selectors", ()))
                ),
            }
        )
    return tuple(selected)


def enforce_preventive_obligations(base: str, head: str, *, cwd: Path | None = None) -> int:
    """Existing push-boundary seam: derive and execute exact-content obligations."""
    workspace = cwd or ROOT
    obligations, error = load_obligations(workspace)
    if error:
        print(f"[Hunter Preventive Obligations] BLOCKED: {error}", file=sys.stderr)
        return 2
    try:
        changes = review.local_changes(base, head, cwd=workspace)
    except Exception as exc:  # noqa: BLE001 - missing git evidence must fail closed
        print(f"[Hunter Preventive Obligations] BLOCKED: exact content evidence unavailable ({exc})", file=sys.stderr)
        return 2
    changed_paths = tuple(
        sorted({path for change in review.target_changes(changes) for path in change.affected_paths()})
    )
    selected = {item["id"]: item for item in applicable_obligations(obligations, changed_paths)}
    if "docs/DEFECT_REGISTRY.json" in changed_paths:
        try:
            selected.update({item["id"]: item for item in registry_contract_obligations(workspace, base, head)})
        except (OSError, ValueError, subprocess.CalledProcessError) as exc:
            print(
                f"[Hunter Preventive Obligations] BLOCKED: registry contract evidence unavailable ({exc})",
                file=sys.stderr,
            )
            return 2
    applicable = tuple(selected.values())
    if not applicable:
        print("[Hunter Preventive Obligations] PASS: no applicable known-defect obligations in this exact range")
        return 0
    record, code = execute_obligations(workspace, applicable, cwd=workspace)
    print(
        "[Hunter Preventive Obligations] " + ("BLOCKED" if code else "PASS") + ": " + json.dumps(record, sort_keys=True)
    )
    return code


def obligations_main() -> int:
    parser = argparse.ArgumentParser(description="Execute applicable preventive obligations.")
    parser.add_argument("--base", help="Exact base SHA of the governed range.")
    parser.add_argument("--head", default="HEAD", help="Exact candidate head (default: HEAD).")
    parser.add_argument("--root", default=str(ROOT), help="Repository root containing the obligation data.")
    parser.add_argument("--changed-path", action="append", default=[], help="Explicit changed path (repeatable).")
    args = parser.parse_args()
    root = Path(args.root).resolve()
    obligations, error = load_obligations(root)
    if error:
        print(f"[Hunter Preventive Obligations] BLOCKED: {error}", file=sys.stderr)
        return 2
    if args.changed_path:
        applicable = applicable_obligations(obligations, tuple(args.changed_path))
        if not applicable:
            print("[Hunter Preventive Obligations] PASS: no applicable known-defect obligations")
            return 0
        record, code = execute_obligations(root, applicable, cwd=root)
    else:
        if not args.base:
            parser.error("--base is required unless --changed-path is supplied")
        return enforce_preventive_obligations(args.base, args.head, cwd=root)
    print(
        "[Hunter Preventive Obligations] " + ("BLOCKED" if code else "PASS") + ": " + json.dumps(record, sort_keys=True)
    )
    return code


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", required=True)
    parser.add_argument("--head", required=True)
    parser.add_argument("--run-focused", action="store_true")
    parser.add_argument("--preventive-obligations", action="store_true")
    args = parser.parse_args()
    if not all(re.fullmatch(r"[0-9a-f]{40}", value) for value in (args.base, args.head)):
        print("[Hunter CI Impact] FULL REQUIRED: base/head must be exact 40-hex commit IDs", flush=True)
        return 2
    ancestry_command = "git merge-base --is-ancestor " + shlex.quote(args.base) + " " + shlex.quote(args.head)
    ancestry = subprocess.run(shlex.split(ancestry_command), cwd=ROOT, capture_output=True, check=False)
    if ancestry.returncode != 0:
        print("[Hunter CI Impact] FULL REQUIRED: base is not a verified ancestor of head", flush=True)
        return 2
    command = (
        "git diff --name-only --diff-filter=ACDMRTUXB " + shlex.quote(args.base) + " " + shlex.quote(args.head) + " --"
    )
    result = subprocess.run(shlex.split(command), cwd=ROOT, text=True, capture_output=True, check=False)
    if result.returncode:
        print("[Hunter CI Impact] FULL REQUIRED: git diff unavailable", flush=True)
        return 2
    available = {str(p.relative_to(ROOT)) for p in (ROOT / "tests").rglob("test_*.py")}
    changed = result.stdout.splitlines()
    if classify_review_metadata_only(changed):
        print(
            "[Hunter CI Impact] REVIEW-METADATA-ONLY: advisory classification; authoritative full proof still required",
            flush=True,
        )
    full, tests, reason = select_tests(changed, available)
    print(f"[Hunter CI Impact] {'FULL REQUIRED' if full else 'FOCUSED FIRST'}: {reason}", flush=True)
    if tests:
        print("[Hunter CI Impact] selected: " + " ".join(tests), flush=True)
        if args.run_focused and not full:
            env = preventive_environment()
            completed = subprocess.run([sys.executable, "-m", "pytest", "-q", *tests], cwd=ROOT, env=env, check=False)
            return completed.returncode
    if args.preventive_obligations:
        return enforce_preventive_obligations(args.base, args.head, cwd=ROOT)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
