from __future__ import annotations

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REGISTRY = ROOT / "docs" / "DEFECT_REGISTRY.json"
INSTRUCTION_PATHS = (
    ROOT / ".github" / "instructions" / "project-hunter.instructions.md",
    ROOT / "CLAUDE.md",
)
CANONICAL_PREFLIGHT_COMMAND = "python scripts/hunter_pr_preflight.py --mode normal"


def test_recent_preflight_failures_remain_registered() -> None:
    data = json.loads(REGISTRY.read_text(encoding="utf-8"))
    ids = {item["id"] for item in data["defects"]}

    assert {"PRH-007", "PRH-008", "PRH-009", "PRH-010", "PRH-011", "ARCH-AUD-007"} <= ids


def test_agents_reference_canonical_preflight_command() -> None:
    for path in INSTRUCTION_PATHS:
        text = path.read_text(encoding="utf-8")
        assert CANONICAL_PREFLIGHT_COMMAND in text, path


def test_scoped_learning_clause_registry_contract_rejects_noncanonical_mapping():
    import copy
    import json
    from pathlib import Path

    from hunter_defect_prevention_preflight import validate_recurring_defect_families

    registry = json.loads(Path("docs/DEFECT_REGISTRY.json").read_text())
    lifecycle = json.loads(Path("docs/DEFECT_PREVENTION_LIFECYCLE.json").read_text())
    family = next(f for f in registry["families"] if f["id"] == "DFF-099")
    assert not validate_recurring_defect_families(registry, lifecycle)
    invalid = copy.deepcopy(registry)
    target = next(f for f in invalid["families"] if f["id"] == "DFF-099")
    target["learning_clauses"][0]["canonical_clause"] = "Endpoint identity"
    assert family["invariant"].startswith("A finalized onchain event")
    errors = validate_recurring_defect_families(invalid, lifecycle)
    assert any("DFF-099" in error and "clause" in error for error in errors)
