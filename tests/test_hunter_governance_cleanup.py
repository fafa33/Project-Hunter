from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

RETIRED_PATHS = (
    ".github/workflows/hunter-draft-promotion-signal.yml",
    ".github/workflows/coderabbit-hostile-review-adapter.yml",
    "scripts/hunter_draft_promotion_signal.py",
    "scripts/hunter_coderabbit_review_adapter.py",
)


def test_retired_migration_surfaces_are_absent() -> None:
    for relative in RETIRED_PATHS:
        assert not (ROOT / relative).exists(), relative


def test_merge_readiness_preserves_exact_head_lifecycle_wakeups() -> None:
    """Readiness must not silently lose exact-head lifecycle triggers."""
    text = (Path(__file__).resolve().parents[1] / ".github/workflows/hunter-merge-readiness.yml").read_text()
    assert "  pull_request_target:" in text
    assert "      - synchronize" in text
    assert "      - ready_for_review" in text
    assert "  workflow_run:" in text
    assert "  schedule:" in text
    assert "  workflow_dispatch:" in text
    assert "runs-on: ubuntu-24.04" in text


def test_agent_instructions_use_current_state_governance() -> None:
    path = ROOT / ".github/instructions/project-hunter.instructions.md"
    text = path.read_text(encoding="utf-8")
    assert "generate-pr-body" not in text
    assert "Before a governed branch" not in text
    assert "owner-`+1`" in text
    assert "not merge authority" in text
    assert "Issue identity" in text
    assert "top-level PR comments" in text
    assert "metadata-only edits" in text
    assert "superseded historical runs" in text
    assert "it is Draft" in text
    assert "merge conflict or unresolved mergeability" in text
    assert "substantive inline review thread remains unresolved" in text
    assert "current review is `CHANGES_REQUESTED`" in text
    assert "Quality Gates" in text
    assert "dependency-review" in text
    assert "CodeQL" in text
    assert "missing, pending, cancelled, or failed" in text
    assert "compatibility status during the authority cutover" in text
    assert "not a second merge prerequisite" in text
    assert "head cannot be safely attributed" in text
    assert "Hunter Merge Readiness` is the final current-state controller" in text


def test_merge_readiness_docs_name_only_current_risk_inputs() -> None:
    path = ROOT / "docs/MERGE_READINESS_GATE.md"
    text = path.read_text(encoding="utf-8")
    assert "the PR is Draft" in text
    assert "mergeability is unresolved" in text
    assert "substantive unresolved finding" in text
    assert "current review is `CHANGES_REQUESTED`" in text
    assert "Quality Gates" in text
    assert "dependency-review" in text
    assert "CodeQL" in text
    assert "missing, pending, cancelled, or failed" in text
    assert "compatibility status during the authority cutover" in text
    assert "not a second merge prerequisite" in text
    assert "same head SHA is shared by another open PR" in text
    assert "Issue identity" in text
    assert "top-level PR comments" in text
    assert "metadata-only edits" in text
    assert "superseded historical runs" in text
    assert "Non-blocking recommendations do not" in text
