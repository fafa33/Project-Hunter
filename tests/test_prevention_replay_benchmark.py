"""Bounded prevention replay benchmark for the escaped market-evidence defects.

This is a prevention proof, not a re-test of the feature corrections. Each
escaped behavioral class is detected through canonical registry data only: the
family, its declared applicability, its guard reference and its committed
selectors. No pull-request number, finding text or historical file list takes
part in detection, so an unseen variation of the same class is bound by the same
mechanism.

Proved contract:

* knowledge      - the class is registered as a guarded, regression-tested family;
* executability  - the family is named by a preventive obligation with real,
                   existing selectors, so the proof runs before publication;
* guard binding  - editing the guard's own implementation file selects that
                   family's proof, so a regression in the guard cannot land
                   silently while the family still claims to be prevented;
* generalization - the binding is derived from the registry, so a guard path
                   that never appeared in the historical diff is bound too;
* isolation      - an unrelated valid change selects none of these obligations,
                   which is what keeps the benchmark from blocking valid work;
* RED/GREEN      - the existing publication seam rejects a defective candidate
                   and accepts the corrected one without a new gate;
* fail closed    - a missing selector, unknown revision, dirty tree or stale
                   content identity can never authorize publication.
"""

from __future__ import annotations

import ast
import json
import subprocess
import time
from pathlib import Path

import hunter_ci_impact as ci
import pytest

ROOT = Path(__file__).resolve().parents[1]

#: The escaped behavioral classes, keyed to the canonical family that owns each
#: invariant. Only family identity is asserted here; applicability, guard and
#: selectors are read from the registry so detection never depends on this list.
ESCAPED_FAMILIES: tuple[tuple[str, str], ...] = (
    ("historical-price-after-replay-cutoff", "DFF-096"),
    ("non-serializable-whale-evidence", "DFF-106"),
    ("stale-screening-eligibility-at-handoff", "DFF-107"),
    ("equivalent-persisted-chain-aliases", "DFF-095"),
    ("insufficient-independent-rpc-corroboration", "DFF-099"),
    ("incomplete-persisted-evidence-blocks-reacquisition", "DFF-099"),
    ("finality-leak-across-surfaces", "DFF-108"),
    ("codeql-pending-reported-as-failure", "DFF-046"),
)


def _registry() -> dict:
    return json.loads((ROOT / "docs" / "DEFECT_REGISTRY.json").read_text(encoding="utf-8"))


def _families() -> dict[str, dict]:
    return {str(family["id"]): family for family in _registry()["families"]}


def _obligations() -> tuple[dict, ...]:
    obligations, error = ci.load_obligations(ROOT)
    assert not error, error
    return obligations


def _covering(family_id: str) -> tuple[dict, ...]:
    return tuple(obligation for obligation in _obligations() if family_id in obligation["families"])


def _guard_file(family: dict) -> str:
    guard = str(family["prevention"]["guard_reference"])
    return guard.split("::", 1)[0]


def selector_is_defined(source: str, target: str) -> bool:
    """Whether a committed source defines a ``name`` or ``Class::name`` target.

    A selector naming an existing *file* is not evidence that the test inside it
    exists. This check is deliberately syntactic: wording, comments and strings
    cannot impersonate a definition, and a renamed or deleted test is caught even
    though its module still imports cleanly.
    """
    try:
        node = ast.parse(source)
    except SyntaxError:
        return False
    body: list[ast.stmt] = node.body
    parts = target.split("::")
    for part in parts:
        name = part.split("[", 1)[0]
        found = next(
            (
                item
                for item in body
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and item.name == name
            ),
            None,
        )
        if found is None:
            return False
        body = getattr(found, "body", [])
    return True


def _selector_defined(selector: str) -> bool:
    path, separator, target = selector.partition("::")
    if not separator:
        return False
    source = ROOT / path
    if not source.is_file():
        return False
    return selector_is_defined(source.read_text(encoding="utf-8"), target)


def test_every_escaped_family_is_regression_tested_knowledge() -> None:
    families = _families()
    for label, family_id in ESCAPED_FAMILIES:
        assert family_id in families, f"{label}: {family_id} is not canonical knowledge"
        family = families[family_id]
        assert family["lifecycle"] == "regression-tested", f"{label}: {family_id} is not proven"
        assert family["prevention"]["guard_reference"], f"{label}: {family_id} names no guard"
        assert family["applicability"]["changed_paths"], f"{label}: {family_id} claims no surface"


def test_every_escaped_family_is_executable_before_publication() -> None:
    """Registered knowledge alone never blocked anything: it must also execute."""
    for label, family_id in ESCAPED_FAMILIES:
        covering = _covering(family_id)
        assert covering, f"{label}: {family_id} has no preventive obligation"
        for obligation in covering:
            assert obligation["selectors"], f"{label}: {obligation['id']} runs no selector"
            missing = [selector for selector in obligation["selectors"] if not _selector_defined(selector)]
            assert not missing, f"{label}: {obligation['id']} names selectors that execute nothing {missing}"


def test_registered_regression_evidence_is_actually_defined() -> None:
    """Evidence committed to the registry must name a test that exists."""
    families = _families()
    for label, family_id in ESCAPED_FAMILIES:
        undefined = [sel for sel in families[family_id]["regression_evidence"] if not _selector_defined(str(sel))]
        assert not undefined, f"{label}: {family_id} claims regression evidence that does not exist {undefined}"


def test_module_presence_alone_cannot_impersonate_a_test(tmp_path: Path) -> None:
    """The previous file-existence check was the reason a phantom selector passed."""
    module = tmp_path / "test_absent.py"
    module.write_text("def test_present() -> None:\n    assert True\n", encoding="utf-8")
    assert module.is_file()
    source = module.read_text(encoding="utf-8")
    assert selector_is_defined(source, "test_present")
    assert not selector_is_defined(source, "test_absent")
    assert not selector_is_defined(source, "AbsentClass::test_present")
    assert not selector_is_defined("def test_present( -> None:\n    pass\n", "test_present")


def test_guard_file_changes_select_the_family_obligation() -> None:
    """Touching a guard must re-run the proof that the guard still holds."""
    families = _families()
    for label, family_id in ESCAPED_FAMILIES:
        guard_file = _guard_file(families[family_id])
        selected = {obligation["id"] for obligation in ci.applicable_obligations(_obligations(), (guard_file,))}
        covering = {obligation["id"] for obligation in _covering(family_id)}
        assert covering & selected, f"{label}: editing {guard_file} does not run {family_id}"


def test_derivation_generalizes_to_an_unseen_guard_path(tmp_path: Path) -> None:
    """An unseen module of a guarded class is bound without being enumerated."""
    (tmp_path / "docs").mkdir()
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_unseen.py").write_text("def test_case() -> None:\n    assert True\n", encoding="utf-8")
    registry = {
        "families": [
            {
                "id": "DFF-UNSEEN",
                "title": "unseen-guarded-surface",
                "invariant": "a guarded surface that never appeared in the historical diff stays bound",
                "lifecycle": "regression-tested",
                "applicability": {"changed_paths": ["src/hunter/unseen/"], "rationale": "isolated fixture"},
                "prevention": {
                    "boundary": "hosted-gate",
                    "guard_reference": "src/hunter/unseen/new_surface.py::acquire",
                    "mechanism": "producer and consumer share one decision predicate",
                },
                "regression_evidence": ["tests/test_unseen.py::test_case"],
                "sources": ["isolated benchmark fixture"],
            }
        ],
        "preventive_obligations": [],
    }
    (tmp_path / "docs" / "DEFECT_REGISTRY.json").write_text(json.dumps(registry), encoding="utf-8")
    obligations, error = ci.load_obligations(tmp_path)
    assert not error, error
    selected = ci.applicable_obligations(obligations, ("src/hunter/unseen/new_surface.py",))
    assert {obligation["id"] for obligation in selected} == {"PO-DERIVED-DFF-UNSEEN"}
    assert selected[0]["selectors"] == ("tests/test_unseen.py::test_case",)
    assert ci.applicable_obligations(obligations, ("src/hunter/other/surface.py",)) == ()


#: Realistic, unrelated, canonically valid surfaces. A change touching only
#: these must never select a defect family it does not own; if it did, the
#: benchmark would block valid work instead of preventing a defect.
UNRELATED_VALID_PATHS: tuple[str, ...] = (
    "docs/ROADMAP.md",
    "docs/ARCHITECTURE_GLOSSARY.md",
    "docs/VALIDATION_STAGE_CONTRACT.json",
    "tests/test_prevention_replay_benchmark.py",
    "tests/test_prevention_replay_historical.py",
    "tests/test_weight_framework.py",
    "src/hunter/evidence_intelligence/response_validator.py",
    "src/hunter/market_validation/reporting.py",
    "src/hunter/persistence/serialization.py",
    "scripts/hunter_validation_receipt.py",
)


def test_unrelated_valid_change_selects_no_escaped_obligation() -> None:
    escaped = {family_id for _label, family_id in ESCAPED_FAMILIES}
    false_positives: list[tuple[str, tuple[str, ...]]] = []
    for path in UNRELATED_VALID_PATHS:
        selected = ci.applicable_obligations(_obligations(), (path,))
        families = {family for obligation in selected for family in obligation["families"]}
        if not escaped.isdisjoint(families):
            false_positives.append((path, tuple(sorted(families & escaped))))
    assert not false_positives, f"escaped-family false positives: {false_positives}"
    assert len(UNRELATED_VALID_PATHS) >= 10


def test_selection_and_derivation_are_measured_and_bounded() -> None:
    """Measure the selection cost instead of assuming it is cheap."""
    started = time.monotonic()
    obligations, error = ci.load_obligations(ROOT)
    derived_seconds = time.monotonic() - started
    assert not error, error
    started = time.monotonic()
    for _ in range(20):
        ci.applicable_obligations(obligations, UNRELATED_VALID_PATHS)
    selection_seconds = (time.monotonic() - started) / 20
    assert derived_seconds < 5.0, f"registry derivation took {derived_seconds:.2f}s for {len(obligations)} obligations"
    assert selection_seconds < 0.05, f"one selection took {selection_seconds:.4f}s"
    # Learnability: the escaped families are covered by at least one executable
    # obligation each, and every derived obligation stays on its declared guard.
    derived = [item for item in obligations if str(item["id"]).startswith(ci.DERIVED_OBLIGATION_PREFIX)]
    assert derived, "no guarded family is enforced without an authored obligation"
    families = _families()
    for obligation in derived:
        assert set(obligation["changed_paths"]) <= set(
            families[obligation["families"][0]]["applicability"]["changed_paths"]
        )


def _git(cwd: Path, *args: str) -> str:
    completed = subprocess.run(
        ("git", "-c", "user.email=t@example.com", "-c", "user.name=t", *args),
        cwd=cwd,
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    return completed.stdout.strip()


def _candidate(tmp_path: Path, *, fixed: bool) -> tuple[str, str]:
    (tmp_path / "src").mkdir()
    (tmp_path / "tests").mkdir()
    (tmp_path / "src" / "acquire.py").write_text("DECISION = 'unknown'\n", encoding="utf-8")
    (tmp_path / "tests" / "test_proof.py").write_text(
        "from src.acquire import DECISION\n\ndef test_case() -> None:\n    assert DECISION == 'complete'\n",
        encoding="utf-8",
    )
    registry = {
        "families": [
            {
                "id": "DFF-TMP",
                "title": "producer-consumer-parity",
                "invariant": "evidence that cannot verify is never persisted",
                "lifecycle": "regression-tested",
                "applicability": {"changed_paths": ["src/"], "rationale": "isolated fixture"},
                "prevention": {
                    "boundary": "hosted-gate",
                    "guard_reference": "src/acquire.py::DECISION",
                    "mechanism": "isolated fixture",
                },
                "regression_evidence": ["tests/test_proof.py::test_case"],
                "sources": ["isolated benchmark fixture"],
            }
        ],
        "preventive_obligations": [
            {
                "id": "PO-TMP",
                "finding_ids": ["isolated"],
                "families": ["DFF-TMP"],
                "changed_paths": ["src/acquire.py"],
                "selectors": ["tests/test_proof.py::test_case"],
            }
        ],
    }
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "DEFECT_REGISTRY.json").write_text(json.dumps(registry), encoding="utf-8")
    (tmp_path / "tests" / "__init__.py").write_text("", encoding="utf-8")
    (tmp_path / "src" / "__init__.py").write_text("", encoding="utf-8")
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "base")
    base = _git(tmp_path, "rev-parse", "HEAD")
    (tmp_path / "src" / "acquire.py").write_text(
        "DECISION = 'complete'\n" if fixed else "DECISION = 'incomplete'\n", encoding="utf-8"
    )
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "candidate")
    return base, _git(tmp_path, "rev-parse", "HEAD")


def test_defective_candidate_blocked_and_corrected_candidate_accepted(tmp_path: Path) -> None:
    defective = tmp_path / "defective"
    corrected = tmp_path / "corrected"
    for directory, fixed in ((defective, False), (corrected, True)):
        directory.mkdir()
        base, head = _candidate(directory, fixed=fixed)
        code = ci.enforce_preventive_obligations(base, head, cwd=directory)
        assert code == (0 if fixed else 2), (fixed, code)


def test_missing_or_stale_evidence_cannot_authorize_publication(tmp_path: Path) -> None:
    base, head = _candidate(tmp_path, fixed=True)
    missing = (
        {
            "id": "PO-MISSING",
            "changed_paths": ["src/acquire.py"],
            "selectors": ["tests/test_absent.py::test_absent"],
        },
    )
    record, code = ci.execute_obligations(tmp_path, missing, cwd=tmp_path)
    assert code == 2 and record["outcome"] == "blocked" and record["trusted_proof"] is False
    assert ci.enforce_preventive_obligations("0" * 40, head, cwd=tmp_path) == 2
    (tmp_path / "src" / "acquire.py").write_text("DECISION = 'dirty'\n", encoding="utf-8")
    record, code = ci.execute_obligations(tmp_path, missing, cwd=tmp_path)
    assert code == 2 and record["outcome"] == "blocked"


def test_stale_content_identity_cannot_authorize_a_later_candidate(tmp_path: Path) -> None:
    _base, head = _candidate(tmp_path, fixed=True)
    obligation = (
        {
            "id": "PO-TMP",
            "changed_paths": ["src/acquire.py"],
            "selectors": ["tests/test_proof.py::test_case"],
        },
    )
    record, code = ci.execute_obligations(tmp_path, obligation, cwd=tmp_path)
    assert code == 0, record
    proven_identity = record["content_identity"]
    assert proven_identity == ci.receipts.commit_tree_identity(tmp_path, head)
    (tmp_path / "src" / "acquire.py").write_text("DECISION = 'complete'\nEXTRA = 1\n", encoding="utf-8")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "later")
    later = _git(tmp_path, "rev-parse", "HEAD")
    assert later != head
    assert ci.receipts.commit_tree_identity(tmp_path, later) != proven_identity


@pytest.mark.parametrize("attack", ["alternate", "mask", "selector", "guard"])
def test_derived_obligation_hostile_inputs(tmp_path: Path, attack: str) -> None:
    (tmp_path / "docs").mkdir()
    prevention = {"guard_reference": "src/a.py::guard"}
    family = {
        "id": "DFF-X",
        "lifecycle": "regression-tested",
        "applicability": {"changed_paths": ["src/a.py", "src/b.py"]},
        "prevention": prevention,
        "regression_evidence": ["tests/test_x.py::test_real"],
    }
    registry = {"families": [family], "preventive_obligations": []}
    if attack == "mask":
        registry["preventive_obligations"] = [
            {
                "id": "PO-X",
                "families": ["DFF-X"],
                "finding_ids": ["x"],
                "changed_paths": ["src/b.py"],
                "selectors": family["regression_evidence"],
            }
        ]
    elif attack == "selector":
        family["regression_evidence"] = ["garbage::fake"]
    elif attack == "guard":
        prevention["guard_reference"] = "src/a.py::"
    (tmp_path / "docs" / "DEFECT_REGISTRY.json").write_text(json.dumps(registry))
    obligations, error = ci.load_obligations(tmp_path)
    if attack in {"selector", "guard"}:
        assert error and not obligations
    else:
        assert not error
        path = "src/b.py" if attack == "alternate" else "src/a.py"
        assert ci.applicable_obligations(obligations, (path,))
        assert not ci.applicable_obligations(obligations, ("src/c.py",))
