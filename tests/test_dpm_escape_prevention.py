"""DPM effectiveness proofs for the four escaped defect classes (Issue #794).

These are not symptom tests. For each escaped class they prove, through the
existing canonical machinery, that:

* SELECTION  - the escaped change path automatically selects the registered
  preventive obligation from canonical registry knowledge (``applicable_obligations``);
* ENFORCEMENT - a failing mandatory selector makes the existing publication
  boundary reject the candidate, and a passing one lets it through
  (``enforce_preventive_obligations`` in an isolated temporary candidate repo);
* EFFICIENCY - an unrelated change does not select these obligations.

The enforcement proof builds a throwaway git candidate repository under tmp_path
so the active candidate is never mutated and no defective commit is introduced
into the published branch.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import hunter_ci_impact as ci
import hunter_workflow_state as ws

ROOT = Path(__file__).resolve().parents[1]

_ESCAPED = {
    "PO-794-BLACK-PARITY": ("requirements/ci-constraints.txt", "scripts/issue_agent/Dockerfile.broker-canary"),
    "PO-794-TRANSPORT-UNAVAILABLE": ("scripts/hunter_github_transport.py",),
    "PO-794-READINESS-HANDOFF": (
        "scripts/hunter_merge_readiness_v2.py",
        "scripts/hunter_readiness_handoff.py",
        ".github/workflows/hunter-governance-reconcile.yml",
        ".github/workflows/hunter-issue-agent-knowledge.yml",
    ),
    "PO-794-REGISTRY-EXTENSION": ("docs/DEFECT_REGISTRY.json",),
}


def _obligations() -> tuple[dict, ...]:
    obligations, error = ws.load_preventive_obligations(ROOT)
    assert not error, error
    return obligations


def _selected(changed_path: str) -> set[str]:
    return {item["id"] for item in ci.applicable_obligations(_obligations(), (changed_path,))}


def test_every_escaped_path_auto_selects_its_obligations() -> None:
    for obligation_id, paths in _ESCAPED.items():
        for path in paths:
            assert obligation_id in _selected(path), f"{path} must auto-select {obligation_id}"


def test_unrelated_change_selects_none_of_the_escaped_obligations() -> None:
    selected = _selected("docs/ROADMAP.md")
    assert selected.isdisjoint(_ESCAPED), f"unrelated change over-selected: {selected & set(_ESCAPED)}"


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ("git", "-c", "user.email=t@example.com", "-c", "user.name=t", *args),
        cwd=cwd,
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )


def _write_candidate(tmp_path: Path, *, passing: bool) -> tuple[str, str]:
    """Build an isolated git candidate whose only obligation selector is test_case."""
    (tmp_path / "src").mkdir()
    (tmp_path / "tests").mkdir()
    (tmp_path / "src" / "mod.py").write_text("VALUE = 1\n", encoding="utf-8")
    assertion = "assert True" if passing else "assert False"
    (tmp_path / "tests" / "test_sel.py").write_text(f"def test_case() -> None:\n    {assertion}\n", encoding="utf-8")
    registry = {
        "families": [
            {
                "id": "DFF-TMP",
                "title": "tmp-escape-fixture",
                "invariant": "a failing mandatory selector blocks publication",
                "applicability": {"changed_paths": ["src/"], "rationale": "isolated fixture"},
                "regression_evidence": ["tests/test_sel.py::test_case"],
                "lifecycle": "regression-tested",
                "sources": ["issue-794 DPM effectiveness fixture"],
            }
        ],
        "preventive_obligations": [
            {
                "id": "PO-TMP",
                "finding_ids": ["issue-794"],
                "families": ["DFF-TMP"],
                "changed_paths": ["src/"],
                "selectors": ["tests/test_sel.py::test_case"],
            }
        ],
    }
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "DEFECT_REGISTRY.json").write_text(json.dumps(registry), encoding="utf-8")
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "base")
    base = subprocess.run(
        ("git", "rev-parse", "HEAD"), cwd=tmp_path, check=True, text=True, stdout=subprocess.PIPE
    ).stdout.strip()
    (tmp_path / "src" / "mod.py").write_text("VALUE = 2\n", encoding="utf-8")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "candidate")
    head = subprocess.run(
        ("git", "rev-parse", "HEAD"), cwd=tmp_path, check=True, text=True, stdout=subprocess.PIPE
    ).stdout.strip()
    return base, head


def test_failing_required_selector_blocks_publication(tmp_path: Path) -> None:
    """RED: the existing boundary rejects a candidate whose mandatory selector fails."""
    base, head = _write_candidate(tmp_path, passing=False)
    code = ci.enforce_preventive_obligations(base, head, cwd=tmp_path)
    assert code != 0, "a failing mandatory preventive selector must block publication"


def test_passing_required_selector_allows_publication(tmp_path: Path) -> None:
    """GREEN: the same boundary passes once the mandatory selector succeeds."""
    base, head = _write_candidate(tmp_path, passing=True)
    code = ci.enforce_preventive_obligations(base, head, cwd=tmp_path)
    assert code == 0, "a passing mandatory preventive selector must allow publication"
