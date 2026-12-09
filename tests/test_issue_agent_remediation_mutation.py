"""ADR 0039 S5b-3/S5b-4 mutation proof: every load-bearing decision in the loop is observed, not assumed.

A guard that never fires is indistinguishable from a guard that is not there, so each mutant below weakens one
real decision and the suite must fail. The harness restores the exact original bytes of every mutated file in a
``finally``, so a killed mutant never leaks into the next run or into the working tree.
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
MUTATION_SELECTORS = {
    "an empty promotion rewrites the governed registry": "tests/test_issue_agent_remediation_promotion.py::test_a_delta_without_a_proven_finding_is_refused",
    "unsorted or duplicated promotion entries": "tests/test_issue_agent_remediation_promotion.py::test_unsorted_or_duplicated_entries_are_refused",
    "a proven family that does not exist at the reviewed head": "tests/test_issue_agent_remediation_promotion.py::test_a_family_that_does_not_exist_at_the_reviewed_head_is_refused",
    "a proposal that names another finding": "tests/test_issue_agent_remediation_promotion.py::test_promote_refuses_a_proposal_that_names_another_finding",
    "a finding observed on another pull request": "tests/test_issue_agent_remediation_promotion.py::test_promote_refuses_a_finding_observed_on_another_pull_request",
    "a result that writes the canonical registry": "tests/test_issue_agent_remediation_promotion.py::test_the_model_may_not_write_the_promotion_files_even_when_the_scope_permits_them",
    "a regression that already passed at the reviewed head": "tests/test_issue_agent_remediation_roles.py::test_a_regression_that_already_passes_is_never_a_red_proof",
    "a fix that does not make the regression pass": "tests/test_issue_agent_remediation_roles.py::test_a_fix_that_leaves_the_regression_red_is_never_a_green_pass",
    "a proposal naming a finding outside the authorization": "tests/test_issue_agent_remediation_promotion.py::test_the_result_contract_refuses_a_proposal_for_another_findings_authorization",
    "a lease that is not the exact base": "tests/test_issue_agent_remediation_promotion.py::test_a_fast_forward_lease_must_be_the_exact_base",
    "a pull request head that moved after the bind": "tests/test_issue_agent_remediation_roles.py::test_a_moved_pr_head_never_reaches_the_model",
    "a branch that moved since completion": "tests/test_issue_agent_remediation_reconcile.py::test_a_moved_pull_request_head_is_not_eligible",
    "an ambiguous finding treated as remediable": "tests/test_issue_agent_remediation_reconcile.py::test_an_ambiguous_finding_waits_for_a_human_disposition",
    "an exhausted per-finding remediation budget": "tests/test_issue_agent_remediation_reconcile.py::test_the_per_finding_budget_is_exhausted_after_two_attempts",
    "two open lifecycle pull requests guessed apart": "tests/test_issue_agent_remediation_reconcile.py::test_two_open_lifecycle_pull_requests_are_ambiguous_and_never_guessed",
    "an outstanding or failed exact-head preflight": "tests/test_issue_agent_remediation_resolution.py::test_no_head_is_ever_proven_without_every_condition",
    "an ambiguous published remediation resolved anyway": "tests/test_issue_agent_remediation_resolution.py::test_two_published_remediations_at_one_head_are_ambiguous_and_never_guessed",
    "a refused resolve reported as a resolution": "tests/test_issue_agent_remediation_resolution.py::test_a_definitively_unresolved_thread_is_not_a_resolution",
    "a repeated pass writing a second proof": "tests/test_issue_agent_remediation_resolution.py::test_a_repeated_pass_writes_no_second_proof",
    "a proof recorded without a proven classification": "tests/test_issue_agent_remediation_resolution.py::test_a_proof_is_impossible_without_a_proven_classification",
    "a thread resolved at a head other than the proven one": "tests/test_issue_agent_remediation_resolution.py::test_a_resolution_at_another_head_is_never_written",
    "a classification for a finding nobody ingested": "tests/test_issue_agent_remediation_resolution.py::test_a_classification_naming_an_uningested_finding_writes_nothing",
}


class Mutant:
    """One targeted source rewrite, applied by exact text so a drifted file cannot mutate anything."""

    def __init__(self, relative: str, old: str, new: str, *, note: str) -> None:
        self.relative = relative
        self.old, self.new, self.note = old, new, note

    @property
    def path(self) -> Path:
        """The canonical candidate path used for anchor validation."""

        return ROOT / self.relative

    def path_in(self, workspace: Path) -> Path:
        """Resolve only a destination in an explicitly isolated checkout."""

        checkout = workspace.resolve()
        path = (checkout / self.relative).resolve()
        if checkout.is_relative_to(ROOT) or path.is_relative_to(ROOT) or not path.is_relative_to(checkout):
            raise AssertionError("a mutant must not target the shared candidate checkout")
        return path

    def apply(self, workspace: Path) -> bytes:
        path = self.path_in(workspace)
        original = path.read_bytes()
        if original.count(self.old.encode()) != 1:
            raise AssertionError(f"{self.note}: the anchor is not unique in {path.name}")
        path.write_bytes(original.replace(self.old.encode(), self.new.encode()))
        return original

    @staticmethod
    def restore(path: Path, original: bytes) -> None:
        path.write_bytes(original)


@contextmanager
def isolated_mutation_checkout() -> Iterator[Path]:
    """Clone committed candidate bytes without sharing its editable working files."""
    with tempfile.TemporaryDirectory(prefix="hunter-mutation-repo-") as directory:
        destination = Path(directory) / "checkout"
        subprocess.run(("git", "clone", "--local", "--no-hardlinks", str(ROOT), str(destination)), check=True)
        yield destination


@pytest.fixture(scope="module")
def mutation_repo() -> Iterator[Path]:
    with isolated_mutation_checkout() as workspace:
        yield workspace


def run_mutation_suite(mutant: Mutant, selector: str, workspace: Path) -> subprocess.CompletedProcess[str]:
    path = mutant.path_in(workspace)
    original = mutant.apply(workspace)
    try:
        # A deliberately failing case must return 1, not a nested xdist error.
        env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
        env.pop("PYTEST_ADDOPTS", None)
        return subprocess.run(
            [sys.executable, "-m", "pytest", selector, "-x", "-q", "-p", "no:randomly"],
            cwd=workspace,
            capture_output=True,
            text=True,
            check=False,
            timeout=120,
            env=env,
        )
    finally:
        Mutant.restore(path, original)


MUTANTS: list[Mutant] = [
    # --- ADR 0039 L6: the promotion delta and its refusals -------------------------------------------
    Mutant(
        "src/hunter/automation/issue_agent_remediation.py",
        '    if not entries:\n        raise PromotionRefused("a promotion delta must name at least one proven finding")',
        "    if not entries:\n        pass",
        note="an empty promotion rewrites the governed registry",
    ),
    Mutant(
        "src/hunter/automation/issue_agent_remediation.py",
        '    if [item["finding_id"] for item in entries] != sorted({item["finding_id"] for item in entries}):\n'
        '        raise PromotionRefused("the promotion entries are not unique and sorted by finding id")',
        "    if False:\n        pass",
        note="unsorted or duplicated promotion entries",
    ),
    Mutant(
        "src/hunter/automation/issue_agent_remediation.py",
        '            raise PromotionRefused(f"the proven family {family_id} does not exist at the reviewed head")',
        "            pass",
        note="a proven family that does not exist at the reviewed head",
    ),
    Mutant(
        "src/hunter/automation/issue_agent_remediation.py",
        '    if proposal["finding_id"] != finding["finding_id"]:\n'
        '        raise PromotionRefused("the proposal does not name the finding whose provenance was supplied")',
        "    if False:\n        pass",
        note="a proposal that names another finding",
    ),
    Mutant(
        "src/hunter/automation/issue_agent_remediation.py",
        '    if int(group["pull_request_number"]) != int(finding["pull_request_number"]):\n'
        '        raise PromotionRefused("the finding was not observed on the remediated pull request")',
        "    if False:\n        pass",
        note="a finding observed on another pull request",
    ),
    # --- ADR 0039 L6: the model may never write the canonical promotion files -----------------------
    Mutant(
        "src/hunter/automation/issue_agent_replacement_executor.py",
        "        if written:\n"
        '            raise ReplacementExecutorError(f"the model may not write the canonical promotion file {written[0]}")',
        "        if False:\n            pass",
        note="a result that writes the canonical registry",
    ),
    # --- ADR 0039 L3.2: the RED->GREEN pair and its optional proposal ---------------------------
    Mutant(
        "src/hunter/automation/issue_agent_replacement_executor.py",
        '            if label == "red" and completed.returncode == 0:\n'
        '                raise ReplacementExecutorError("the named regression test already passed on the reviewed head")',
        "            if False:\n                pass",
        note="a regression that already passed at the reviewed head",
    ),
    Mutant(
        "src/hunter/automation/issue_agent_replacement_executor.py",
        '            if label == "green" and completed.returncode != 0:\n'
        '                raise ReplacementExecutorError("the named regression test does not pass on the full result")',
        "            if False:\n                pass",
        note="a fix that does not make the regression pass",
    ),
    Mutant(
        "src/hunter/automation/issue_agent_replacement_executor.py",
        '            if proposal["finding_id"] not in binding.remediation_finding_ids:\n'
        '                raise ReplacementExecutorError("the remediation proposal names a finding outside this authorization")',
        "            if False:\n                pass",
        note="a proposal naming a finding outside the authorization",
    ),
    # --- ADR 0039 L7: the exact-lease fast-forward ---------------------------------------------
    Mutant(
        "src/hunter/automation/issue_agent_replacement_executor.py",
        "    if validated.base_sha != lease_sha:\n"
        '        raise ReplacementExecutorError("the lease must be the exact base the remediation commits onto")',
        "    if False:\n        pass",
        note="a lease that is not the exact base",
    ),
    # --- ADR 0039 L4: the executor base and the moved head --------------------------------------
    Mutant(
        "src/hunter/automation/issue_agent_roles.py",
        '        if head != base_sha:\n            raise RoleRefused("PR_HEAD_MOVED", "the remediated pull request head is no longer the bound head")',
        "        if False:\n            pass",
        note="a pull request head that moved after the bind",
    ),
    # --- ADR 0039 L4: eligibility and its budgets ----------------------------------------------
    Mutant(
        "src/hunter/automation/issue_agent_control.py",
        '    if published is None or published.get("head_sha") != head:\n'
        "        return None  # the branch moved since completion; the reviewed head is no longer the published one",
        "    if published is None:\n        return None",
        note="a branch that moved since completion",
    ),
    Mutant(
        "src/hunter/automation/issue_agent_control.py",
        '        if classification is not None and classification["outcome"] == "ambiguous":\n'
        "            continue  # an ambiguous finding needs a human disposition, never a guessed family",
        "        if False:\n            continue",
        note="an ambiguous finding treated as remediable",
    ),
    Mutant(
        "src/hunter/automation/issue_agent_control.py",
        "        if attempt > knowledge.MAX_REMEDIATIONS_PER_FINDING:\n"
        "            continue  # the per-finding budget is exhausted",
        "        if False:\n            continue",
        note="an exhausted per-finding remediation budget",
    ),
    Mutant(
        "src/hunter/automation/issue_agent_control.py",
        "    if len(branches) != 1:\n"
        "        return None  # zero, or an ambiguous pair: never guess which pull request to remediate",
        "    if not branches:\n        return None",
        note="two open lifecycle pull requests guessed apart",
    ),
    # --- ADR 0039 L7: the exact-head proof ------------------------------------------------------
    Mutant(
        "src/hunter/automation/issue_agent_control.py",
        '    if conclusion != "success" or preflight_run is None:\n'
        "        return None  # an outstanding or failed exact-head gate is not proof",
        "    if False:\n        return None",
        note="an outstanding or failed exact-head preflight",
    ),
    Mutant(
        "src/hunter/automation/issue_agent_control.py",
        "    if len(published) != 1:\n"
        "        return None  # zero or ambiguous: never resolve against an authorization we cannot name uniquely",
        "    if False:\n        return None",
        note="an ambiguous published remediation resolved anyway",
    ),
    Mutant(
        "src/hunter/automation/issue_agent_control.py",
        '    result = resolved.get("resolveReviewThread", {}).get("thread") if isinstance(resolved, Mapping) else None\n'
        '    return reply_id if isinstance(result, Mapping) and result.get("isResolved") is True else None',
        '    result = resolved.get("resolveReviewThread", {}).get("thread") if isinstance(resolved, Mapping) else None\n'
        "    return reply_id",
        note="a refused resolve reported as a resolution",
    ),
    # --- ADR 0039 L2/L7: the anchored proof and resolution records ------------------------------
    Mutant(
        "src/hunter/automation/issue_agent_remediation.py",
        "    if item is None or item.proven is not None:\n"
        "        return []  # already proven, or not ingested: the insert-only rule makes a repeat a no-op",
        "    if False:\n        return []",
        note="a repeated pass writing a second proof",
    ),
    Mutant(
        "src/hunter/automation/issue_agent_remediation.py",
        '    if item.classifications.get("proven") is None:\n'
        "        return []  # no proven mapping: the fix landed, but the finding is still only fixed, not classified",
        "    if False:\n        return []",
        note="a proof recorded without a proven classification",
    ),
    Mutant(
        "src/hunter/automation/issue_agent_remediation.py",
        "    if adoption_receipt_sha256 is None:\n"
        '        if item.proven is None or item.proven["remediated_head_sha"] != remediated_head_sha:\n'
        "            return []",
        "    if adoption_receipt_sha256 is None:\n" "        if item.proven is None:\n" "            return []",
        note="a thread resolved at a head other than the proven one",
    ),
    Mutant(
        "src/hunter/automation/issue_agent_remediation.py",
        "    if not proven or disposition is None or any(identity not in view.findings for identity in proven):\n"
        "        return []",
        "    if False:\n        return []",
        note="a classification for a finding nobody ingested",
    ),
]


def test_every_mutation_anchor_is_unique() -> None:
    """A drifted exact-text anchor must fail before any expensive mutant is applied."""

    assert set(MUTATION_SELECTORS) == {mutant.note for mutant in MUTANTS}
    for mutant in MUTANTS:
        count = mutant.path.read_bytes().count(mutant.old.encode())
        assert count == 1, f"{mutant.note}: expected exactly one anchor in {mutant.path.name}, found {count}"


@pytest.mark.parametrize("mutant", MUTANTS, ids=[mutant.note for mutant in MUTANTS])
def test_a_weakened_decision_is_always_observed(mutant: Mutant, mutation_repo: Path) -> None:
    completed = run_mutation_suite(mutant, MUTATION_SELECTORS[mutant.note], mutation_repo)
    assert (
        completed.returncode == 1
    ), f"expected a test failure for {mutant.note}, got {completed.returncode}: {completed.stdout[-2000:]} {completed.stderr[-1000:]}"


def test_mutation_harness_does_not_modify_shared_repository(mutation_repo: Path) -> None:
    """A mutant may only touch the isolated repository, never the shared candidate."""

    before = subprocess.run(
        ["git", "status", "--porcelain", "--untracked-files=all"],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    mutant = MUTANTS[0]
    path = mutant.path_in(mutation_repo)
    assert path != mutant.path
    original = mutant.apply(mutation_repo)
    try:
        assert path.read_bytes() != original
        assert mutant.path.read_bytes() == original
    finally:
        Mutant.restore(path, original)
    after = subprocess.run(
        ["git", "status", "--porcelain", "--untracked-files=all"],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    assert before == after


def test_mutant_refuses_the_shared_candidate_even_without_a_fixture() -> None:
    with pytest.raises(AssertionError, match="must not target the shared candidate"):
        MUTANTS[0].apply(ROOT)
