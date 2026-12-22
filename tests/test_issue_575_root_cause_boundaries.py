"""Issue #575 root-cause regressions for PR #789 findings A–D.

Each test executes the affected boundary rather than asserting source text. The
fixtures deliberately remove ambient authority (unrelated Git objects, foreign
product imports, disposable checkout configuration) so a recurrence fails with
the same mechanism reported in review.
"""

from __future__ import annotations

import dataclasses
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, cast

import hunter_ci_impact as ci_impact
import hunter_issue_agent_issuer as issuer
import hunter_validation_receipt as receipts
import pytest
import test_issue_575_preventive_obligations as preventive
import test_issue_agent_issuer as tii
import test_issue_agent_remediation_mutation as mutation
import yaml

from hunter.automation import issue_agent_control as control
from hunter.automation import issue_agent_state as state

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

PR788_UNRELATED_OBJECT = "332638330f8b0a97dc40245e7e315239cd655168"
WORKFLOW = ROOT / ".github" / "workflows" / "hunter-governance-reconcile.yml"
WORKFLOW_STEP = "Refresh lightweight governance status"


def _application_checkout(tmp_path: Path) -> Path:
    checkout = tmp_path / "trusted-application-checkout"
    (checkout / "config").mkdir(parents=True)
    (checkout / "docs").mkdir()
    shutil.copy2(ROOT / "config" / "issue_agent_trust_roots.json", checkout / "config" / "issue_agent_trust_roots.json")
    shutil.copy2(ROOT / "docs" / "DEFECT_REGISTRY.json", checkout / "docs" / "DEFECT_REGISTRY.json")
    return checkout


def test_finding_a_issuer_authority_survives_empty_disposable_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The trust root and registry live in the application checkout, not the workspace."""
    application = _application_checkout(tmp_path)
    workspace = tmp_path / "disposable-workspace"
    workspace.mkdir()
    base_root = tmp_path / "deployment"
    base_root.mkdir()
    base = tii.Deployment(base_root).configuration
    configuration = dataclasses.replace(base, repository_checkout=workspace)

    monkeypatch.setattr(issuer, "application_checkout", lambda: application, raising=False)
    monkeypatch.setattr(control, "GitHubRest", lambda *_args: object())
    monkeypatch.setattr(control, "run_provenance", lambda *_args: object())
    monkeypatch.setattr(control, "require_anchor", lambda *_args: None)
    monkeypatch.setattr(state, "GitLedgerStore", lambda *_args, **_kwargs: object())

    binding = issuer.production_lineage_binding(configuration, environ={"GITHUB_TOKEN": "trusted-test-token"})

    assert list(workspace.iterdir()) == []
    assert binding.resolve_context is not None
    registry_path = cast(Any, binding.engineering_context_authority)._registry_path
    assert Path(registry_path) == application / "docs" / "DEFECT_REGISTRY.json"


def test_finding_a_workspace_authority_cannot_substitute_for_application_checkout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A disposable workspace carrying config files is still not the trust root."""

    application = tmp_path / "unprovisioned-application"
    application.mkdir()
    workspace = _application_checkout(tmp_path)
    base_root = tmp_path / "deployment"
    base_root.mkdir()
    configuration = dataclasses.replace(tii.Deployment(base_root).configuration, repository_checkout=workspace)

    monkeypatch.setattr(issuer, "application_checkout", lambda: application, raising=False)
    monkeypatch.setattr(control, "GitHubRest", lambda *_args: object())
    monkeypatch.setattr(control, "run_provenance", lambda *_args: object())
    monkeypatch.setattr(control, "require_anchor", lambda *_args: None)
    monkeypatch.setattr(state, "GitLedgerStore", lambda *_args, **_kwargs: object())

    with pytest.raises(control.ControlRefused, match="MISSING_CONFIGURATION"):
        issuer.production_lineage_binding(configuration, environ={"GITHUB_TOKEN": "trusted-test-token"})


def test_finding_b_overlay_selectors_run_without_unrelated_pr788_git_object(tmp_path: Path) -> None:
    """A clean candidate checkout has no PR #788 object and must still run all selectors."""
    candidate = preventive._committed_candidate_repo(tmp_path)
    missing = subprocess.run(
        ("git", "cat-file", "-e", PR788_UNRELATED_OBJECT),
        cwd=candidate,
        capture_output=True,
        check=False,
    )
    assert missing.returncode != 0, "clean archive unexpectedly retained the unrelated PR object"

    env = dict(os.environ)
    env.pop("PYTEST_ADDOPTS", None)
    selectors = (
        "tests/test_issue_575_preventive_obligations.py::test_pr788_product_overlay_executes_all_three_selectors",
        "tests/test_issue_575_preventive_obligations.py::test_inherited_product_overlay_is_ignored_by_preventive_gate",
    )
    completed = subprocess.run(
        (sys.executable, "-m", "pytest", "-q", "-p", "no:randomly", *selectors),
        cwd=candidate,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert "not a tree object" not in completed.stdout + completed.stderr
    assert "ModuleNotFoundError" not in completed.stdout + completed.stderr


def test_finding_b_fixture_rejects_tampered_content(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A stale or modified variant pin must not silently become an overlay."""

    fixture = tmp_path / "tampered-fixture"
    shutil.copytree(preventive.PR788_FIXTURE_ROOT, fixture)
    descriptor_path = fixture / "MANIFEST.json"
    descriptor = json.loads(descriptor_path.read_text(encoding="utf-8"))
    descriptor["variant_sha256"] = "0" * 64
    descriptor_path.write_text(json.dumps(descriptor, sort_keys=True) + "\n", encoding="utf-8")
    monkeypatch.setattr(preventive, "PR788_FIXTURE_ROOT", fixture)
    with pytest.raises(AssertionError, match="content mismatch"):
        preventive._materialize_pr788_fixture(tmp_path / "overlay")


def _commit(candidate: Path, message: str) -> None:
    subprocess.run(("git", "add", "-A"), cwd=candidate, check=True)
    subprocess.run(
        ("git", "-c", "user.email=test@example.invalid", "-c", "user.name=test", "commit", "-qm", message),
        cwd=candidate,
        check=True,
    )


def test_finding_c_preventive_gate_ignores_inherited_product_overlay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A foreign overlay must not satisfy an obligation for a defective candidate."""
    candidate = preventive._committed_candidate_repo(tmp_path)
    provider = candidate / "src" / "hunter" / "discovery" / "providers.py"
    provider.write_text("raise RuntimeError('candidate provider must be imported')\n", encoding="utf-8")
    _commit(candidate, "defective candidate provider")

    monkeypatch.setenv("HUNTER_575_PRODUCT_OVERLAY", str(ROOT))
    monkeypatch.setenv("PYTEST_ADDOPTS", "-p definitely_missing_override_plugin")
    obligation = {
        "id": "PO-575-C-isolation",
        "changed_paths": (),
        "selectors": [
            "tests/test_issue_575_preventive_obligations.py::"
            "test_case_b_pagination_budget_does_not_discard_acquired_catalogue"
        ],
    }
    record, code = ci_impact.execute_obligations(candidate, (obligation,), cwd=candidate)

    assert code == 2, record
    assert record["outcome"] == "blocked", record
    assert record["content_identity"] == receipts.commit_tree_identity(candidate, "HEAD")
    assert record["evidence_digest"] == ci_impact.evidence_digest(
        {key: value for key, value in record.items() if key != "evidence_digest"}
    )


def _workflow_step_source() -> str:
    document = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    step = next(item for item in document["jobs"]["reconcile"]["steps"] if item.get("name") == WORKFLOW_STEP)
    return str(step["run"])


@pytest.mark.parametrize(
    ("mode", "expected", "calls"),
    [
        ("no_marker", "0", 2),
        ("newest_marker", "1", 1),
        ("older_marker", "1", 2),
        ("wrong_context", "0", 1),
        ("malformed", "", 2),
        ("missing_context", "", 2),
        ("failure", "", 2),
        ("limited", "", 30),
    ],
)
def test_finding_d_paginated_status_marker_counts_are_aggregated(mode: str, expected: str, calls: int) -> None:
    """Short-circuit only on a match; absence requires a complete bounded read."""
    source = _workflow_step_source()
    helper_start = source.find("lookup_resolution_marker() {")
    if helper_start >= 0:
        helper_end = source.index("\n}", helper_start) + 2
        helper = source[helper_start:helper_end]
    else:
        helper = ""
    start = source.index('marker_count="$(')
    stop = source.index('|| marker_count=""', start) + len('|| marker_count=""')
    fixture = r"""
reconcile_gh() {
  printf 'MOCK_READ\n' >&2
  case "${3}" in
    *page=1) page=1 ;;
    *page=*) page="${3##*page=}" ;;
    *)
      # Legacy unbounded --paginate can yield a seemingly complete absence.
      printf '0\n0\n'
      return
      ;;
  esac
  case "$MODE:$page" in
    newest_marker:1|older_marker:2) printf '[{"context":"hunter-resolution-reconcile/1/1"}]\n' ;;
    wrong_context:1) printf '[{"context":"hunter-resolution-reconcile/1/10"}]\n' ;;
    no_marker:2) printf '[]\n' ;;
    malformed:2) printf '{"not":"an array"}\n' ;;
    missing_context:2) printf '[{"not":"a context"}]\n' ;;
    failure:2) return 44 ;;
    *) jq -cn '[range(100) | {context: ("other/" + tostring)}]' ;;
  esac
}
"""
    script = "set -euo pipefail\n" + fixture + helper + "\n" + source[start:stop] + '\nprintf "%s\\n" "$marker_count"'
    env = dict(
        os.environ,
        MODE=mode,
        GITHUB_REPOSITORY="fafa33/Project-Hunter",
        invocation_head="a" * 40,
        resolution_marker="hunter-resolution-reconcile/1/1",
    )
    completed = subprocess.run(("bash", "-c", script), cwd=ROOT, env=env, capture_output=True, text=True, check=False)
    assert completed.returncode == 0, completed.stderr
    assert completed.stdout.strip() == expected
    assert completed.stderr.count("MOCK_READ") == calls


ABC_MUTANTS: tuple[tuple[mutation.Mutant, str], ...] = (
    (
        mutation.Mutant(
            "scripts/hunter_issue_agent_lifecycle.py",
            "                except control.FactsUnavailable as error:\n"
            "                    governed_blocked.add(finding_id)",
            "                except control.ControlRefused:\n" "                    governed_blocked.add(finding_id)",
            note="a governed proof outage aborts every later finding",
        ),
        "tests/test_issue_agent_manual_pr_resolution.py::" "test_governed_proof_unavailable_defers_only_that_finding",
    ),
    (
        mutation.Mutant(
            "scripts/hunter_ci_impact.py",
            "    if returncode != 0:\n",
            "    if False:\n",
            note="a failed pytest process is accepted as proof",
        ),
        "tests/test_issue_575_preventive_obligations.py::"
        "test_junit_acceptance_rejects_failed_or_substituted_evidence",
    ),
    (
        mutation.Mutant(
            "scripts/hunter_workflow_state.py",
            "        unknown = [family_id for family_id in family_ids if family_id not in family_by_id]\n"
            "        if unknown:",
            "        unknown = [family_id for family_id in family_ids if family_id not in family_by_id]\n"
            "        if False:",
            note="an unknown preventive family mapping is silently admitted",
        ),
        "tests/test_issue_575_preventive_obligations.py::" "test_unknown_preventive_family_mapping_fails_closed",
    ),
)


@pytest.mark.parametrize(("mutant", "selector"), ABC_MUTANTS, ids=[m.note for m, _ in ABC_MUTANTS])
def test_abc_changed_decisions_are_observed_by_mutation(mutant: mutation.Mutant, selector: str) -> None:
    """A weakened A/B/C decision must be killed by its executable regression."""

    with mutation.isolated_mutation_checkout() as workspace:
        completed = mutation.run_mutation_suite(mutant, selector, workspace)
    assert completed.returncode == 1, f"{mutant.note}: expected a test failure, got {completed.returncode}"


def test_abc_mutation_is_invisible_to_concurrent_candidate_consumer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Observe the canonical bytes while the failing-pytest mutant is active."""
    mutant, selector = next(
        (item, test) for item, test in ABC_MUTANTS if item.relative == "scripts/hunter_ci_impact.py"
    )
    canonical = mutant.path.read_bytes()
    actual_run = subprocess.run
    observed = False

    def observe_active_mutation(command, **kwargs):
        nonlocal observed
        if tuple(command[:3]) != (sys.executable, "-m", "pytest"):
            return actual_run(command, **kwargs)

        observed = True
        assert mutant.path.read_bytes() == canonical, "concurrent consumer saw a mutated canonical checkout"
        private = Path(kwargs["cwd"]) / mutant.relative
        assert private != mutant.path
        assert private.read_bytes() == canonical.replace(mutant.old.encode(), mutant.new.encode(), 1)
        assert selector in command
        assert "PYTEST_ADDOPTS" not in kwargs["env"]
        return subprocess.CompletedProcess(command, 1, stdout="expected failure", stderr="")

    monkeypatch.setenv("PYTEST_ADDOPTS", "-n 4 --dist loadfile")
    monkeypatch.setattr(subprocess, "run", observe_active_mutation)
    test_abc_changed_decisions_are_observed_by_mutation(mutant, selector)
    assert observed
    assert mutant.path.read_bytes() == canonical
