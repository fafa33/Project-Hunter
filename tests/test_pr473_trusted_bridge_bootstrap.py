"""Historical PR #473 bootstrap contract superseded by protected Readiness.

The active route needs no temporary bootstrap publisher or self-certifying
candidate evidence. Native reviewer availability is advisory; authenticated
exact-head evidence and unresolved findings retain their own protections.
"""

from pathlib import Path

import hunter_governance_review_v2 as core

ROOT = Path(__file__).resolve().parents[1]
HEAD = "a" * 40
CLAIMS = "c" * 64
BOT = "chatgpt-codex-connector[bot]"


def _review(review_id=1, login=BOT, head=HEAD, state="COMMENTED", body=None, claims=CLAIMS):
    return {
        "id": review_id,
        "user": {"login": login},
        "commit_id": head,
        "state": state,
        "body": (
            body
            if body is not None
            else (
                "### 💡 Codex Review\nDidn't find any major issues. Nice work!\n"
                f"**Reviewed commit:** `{HEAD[:10]}`\n"
                "<details><summary>ℹ️ About Codex in GitHub</summary>GitHub integration details</details>"
            )
        ),
        "trigger_claims_id": claims,
    }


def test_retired_bootstrap_has_no_active_publisher_or_admission_bypass():
    assert not (ROOT / "scripts/hunter_governance_review/bootstrap_external_review_469.py").exists()
    assert not (ROOT / ".github/workflows/hunter-governance-review.yml").exists()
    assert not (ROOT / ".github/workflows/hunter-governance-reconcile.yml").exists()
    assert not (ROOT / ".github/workflows/hunter-candidate-admission.yml").exists()
    active = (ROOT / ".github/workflows/hunter-merge-readiness.yml").read_text()
    assert "ref: ${{ github.workflow_sha }}" in active
    assert "persist-credentials: false" in active
    assert "python scripts/hunter_merge_readiness_v2.py" in active
    assert "bootstrap_external_review" not in active


def test_canonical_optional_review_requires_exact_authenticated_provenance():
    assert core.latest_codex_review_is_exact_head_clear([_review()], HEAD, CLAIMS)
    assert not core.latest_codex_review_is_exact_head_clear([_review(login="fafa33")], HEAD, CLAIMS)
    assert not core.latest_codex_review_is_exact_head_clear([_review(login="chatgpt-codex-connector")], HEAD, CLAIMS)
    assert not core.latest_codex_review_is_exact_head_clear([_review(head="b" * 40)], HEAD, CLAIMS)
    assert not core.latest_codex_review_is_exact_head_clear([_review(claims=None)], HEAD, CLAIMS)
    assert not core.latest_codex_review_is_exact_head_clear([_review(claims="d" * 64)], HEAD, CLAIMS)


def test_canonical_latest_review_revokes_clear_without_erasing_findings():
    clear = _review(1)
    for newer in (
        _review(2, body="Blocking finding: current exact HEAD permits stale authority and must fail closed."),
        _review(2, state="CHANGES_REQUESTED", body="Fix"),
        _review(2, state="DISMISSED", body=""),
    ):
        assert not core.latest_codex_review_is_exact_head_clear([newer, clear], HEAD, CLAIMS)
    finding = _review(1, body="Blocking finding: the authenticated head has unresolved structured evidence.")
    assert core.latest_codex_review_is_exact_head_clear([finding, _review(2)], HEAD, CLAIMS)
    actionable = _review(1, state="CHANGES_REQUESTED", body="Fix")
    assert not core.latest_codex_review_is_exact_head_clear([actionable, _review(2)], HEAD, CLAIMS)
