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


def test_unlisted_transitive_producer_change_executes_registered_consumer(tmp_path: Path, capsys) -> None:
    """A changed producer need not be explicitly listed on its consumer obligation."""
    (tmp_path / "scripts").mkdir()
    (tmp_path / "tests").mkdir()
    (tmp_path / "docs").mkdir()
    (tmp_path / "scripts/producer.py").write_text("VALUE = 1\n")
    (tmp_path / "scripts/consumer.py").write_text("from scripts.producer import VALUE\n")
    (tmp_path / "tests/test_contract.py").write_text(
        "from scripts.consumer import VALUE\ndef test_consumer(): assert VALUE == 1\n"
    )
    selector = "tests/test_contract.py::test_consumer"
    registry = {
        "families": [
            {
                "id": "DFF-TMP",
                "applicability": {"changed_paths": ["scripts/consumer.py"]},
                "regression_evidence": [selector],
            }
        ],
        "preventive_obligations": [
            {
                "id": "PO-TMP",
                "finding_ids": ["finding"],
                "families": ["DFF-TMP"],
                "changed_paths": ["scripts/consumer.py"],
                "selectors": [selector],
            }
        ],
    }
    (tmp_path / "docs/DEFECT_REGISTRY.json").write_text(json.dumps(registry))
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-qm", "base")
    base = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=tmp_path, text=True).strip()
    (tmp_path / "scripts/producer.py").write_text("VALUE = 2\n")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-qm", "regression")
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=tmp_path, text=True).strip()
    assert ci.enforce_preventive_obligations(base, head, cwd=tmp_path) == 2
    assert selector in capsys.readouterr().out


def test_unregistered_related_case_runs_with_registered_case_in_one_batch(tmp_path: Path, capsys) -> None:
    """The exact failure family missing a selector must be caught before push."""
    (tmp_path / "scripts").mkdir()
    (tmp_path / "tests").mkdir()
    (tmp_path / "docs").mkdir()
    (tmp_path / "scripts/producer.py").write_text("VALUE = 1\n")
    (tmp_path / "tests/test_contract.py").write_text(
        "from scripts.producer import VALUE\n"
        "def test_registered(): assert True\n"
        "def test_unregistered_consumer(): assert VALUE == 1\n"
    )
    selector = "tests/test_contract.py::test_registered"
    registry = {
        "families": [
            {
                "id": "DFF-TMP",
                "applicability": {"changed_paths": ["scripts/producer.py"]},
                "regression_evidence": [selector],
            }
        ],
        "preventive_obligations": [
            {
                "id": "PO-TMP",
                "finding_ids": ["finding"],
                "families": ["DFF-TMP"],
                "changed_paths": ["scripts/producer.py"],
                "selectors": [selector],
            }
        ],
    }
    (tmp_path / "docs/DEFECT_REGISTRY.json").write_text(json.dumps(registry))
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-qm", "base")
    base = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=tmp_path, text=True).strip()
    (tmp_path / "scripts/producer.py").write_text("VALUE = 2\n")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-qm", "regression")
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=tmp_path, text=True).strip()
    assert ci.enforce_preventive_obligations(base, head, cwd=tmp_path) == 2
    output = capsys.readouterr().out
    assert '"focused_file": true' in output
    assert '"invocations": 1' in output


def test_explicit_changed_path_is_not_recursive_prepublication_closure(tmp_path: Path, monkeypatch, capsys) -> None:
    """An explicit producer invocation must not activate unrelated outer consumers."""
    import sys

    for directory in ("docs", "scripts", "tests"):
        (tmp_path / directory).mkdir()
    (tmp_path / "scripts/producer.py").write_text("VALUE = 1\n")
    (tmp_path / "scripts/consumer.py").write_text("from scripts.producer import VALUE\n")
    (tmp_path / "tests/test_primary.py").write_text(
        "def test_primary(): assert True\n" "def test_second_primary(): assert 1 + 1 == 2\n"
    )
    (tmp_path / "tests/test_consumer.py").write_text(
        "from scripts.consumer import VALUE\ndef test_consumer(): assert False\n"
    )
    entries = [
        ("DFF-PRIMARY", "PO-PRIMARY", "scripts/producer.py", "tests/test_primary.py::test_primary"),
        ("DFF-SECOND", "PO-SECOND", "scripts/producer.py", "tests/test_primary.py::test_second_primary"),
        ("DFF-OUTER", "PO-OUTER", "scripts/consumer.py", "tests/test_consumer.py::test_consumer"),
    ]
    registry = {
        "families": [
            {"id": fam, "applicability": {"changed_paths": [path]}, "regression_evidence": [selector]}
            for fam, _po, path, selector in entries
        ],
        "preventive_obligations": [
            {"id": po, "finding_ids": ["finding"], "families": [fam], "changed_paths": [path], "selectors": [selector]}
            for fam, po, path, selector in entries
        ],
    }
    (tmp_path / "docs/DEFECT_REGISTRY.json").write_text(json.dumps(registry))
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-qm", "fixture")
    monkeypatch.setattr(sys, "argv", ["preventive", "--root", str(tmp_path), "--changed-path", "scripts/producer.py"])
    assert ci.obligations_main() == 0
    output = capsys.readouterr().out
    assert "test_primary" in output and "test_consumer" not in output
    assert "test_second_primary" in output
    record = json.loads(
        next(
            line.split("PASS: ", 1)[1]
            for line in output.splitlines()
            if line.startswith("[Hunter Preventive Obligations] PASS: {")
        )
    )
    assert record["outcome"] == "passed"
    assert {"PO-PRIMARY", "PO-SECOND"} <= set(record["obligations"])
    assert "PO-OUTER" not in record["obligations"]
    assert all(
        row["tests"] > 0 and not any(row[k] for k in ("skipped", "failures", "errors")) for row in record["test_inputs"]
    )
    assert record["evidence_digest"] == ci.evidence_digest({k: v for k, v in record.items() if k != "evidence_digest"})
