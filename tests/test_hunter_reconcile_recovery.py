"""Retired Issue #585 controller recovery; the existing writer Finalizer owns repair.

The old bounded workflow-run log recovery only interviewed the removed Governance
Reconcile producer and then called the existing Finalizer. Historical evidence
remains in Git and the registry. The current protection is the exact staged
content/Issue/Base binding, no stale judgement, no permission to sign or push,
and no review authority from a request, exercised by
test_hunter_writer_commit_finalizer and test_exact_head_review_authority.
"""

from pathlib import Path


def test_retired_recovery_cannot_be_an_independent_execution_path():
    root = Path(__file__).resolve().parents[1]
    assert not (root / "scripts/hunter_reconcile_recovery.py").exists()
    assert not (root / ".github/workflows/hunter-governance-reconcile.yml").exists()
    assert "hunter_writer_commit_finalizer.py" in (root / ".githooks/pre-commit").read_text()
    assert "hunter_pre_ready_review as review" in (root / "scripts/hunter_writer_commit_finalizer.py").read_text()
