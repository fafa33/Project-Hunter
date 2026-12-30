"""Issue #575 root-cause regressions for PR #789 findings A–D.

Each test executes the affected boundary rather than asserting source text. The
fixtures deliberately remove ambient authority (unrelated Git objects, foreign
product imports, disposable checkout configuration) so a recurrence fails with
the same mechanism reported in review.
"""

from __future__ import annotations

import dataclasses
import hashlib
import importlib
import importlib.util
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, cast

import hunter_ci_impact as ci_impact
import hunter_connector_write_ingress as ingress
import hunter_issue_agent_issuer as issuer
import hunter_pre_ready_review as review
import hunter_validation_receipt as receipts
import hunter_workflow_state as ws
import pytest
import test_issue_agent_issuer as tii
import test_issue_agent_remediation_mutation as mutation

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
    candidate = _committed_candidate_repo(tmp_path)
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
        "tests/test_issue_575_root_cause_boundaries.py::test_pr788_product_overlay_executes_all_three_selectors",
        "tests/test_issue_575_root_cause_boundaries.py::test_inherited_product_overlay_is_ignored_by_preventive_gate",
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
    shutil.copytree(PR788_FIXTURE_ROOT, fixture)
    descriptor_path = fixture / "MANIFEST.json"
    descriptor = json.loads(descriptor_path.read_text(encoding="utf-8"))
    descriptor["variant_sha256"] = "0" * 64
    descriptor_path.write_text(json.dumps(descriptor, sort_keys=True) + "\n", encoding="utf-8")
    monkeypatch.setattr(sys.modules[__name__], "PR788_FIXTURE_ROOT", fixture)
    with pytest.raises(AssertionError, match="content mismatch"):
        _materialize_pr788_fixture(tmp_path / "overlay")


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
    candidate = _committed_candidate_repo(tmp_path)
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


PR788_FIXTURE_SOURCE = "332638330f8b0a97dc40245e7e315239cd655168"
PR788_FIXTURE_ROOT = ROOT / "tests" / "fixtures" / "issue_575" / "pr788_product"
PR788_VARIANT_PATH = ROOT / "tests" / "fixtures" / "issue_575" / "pr788_overlay_variant.py"
PR788_VARIANT_NAME = "pr788-surface-v1"


def _overlay_manifest(root: Path) -> dict[str, Any]:
    """Validate a descriptor-only overlay without importing anything from it."""

    manifest = json.loads((root / "MANIFEST.json").read_text(encoding="utf-8"))
    if manifest.get("schema") != "hunter-issue-575-product-variant-v1":
        raise AssertionError("unsupported PR #788 overlay schema")
    if manifest.get("source_commit") != PR788_FIXTURE_SOURCE:
        raise AssertionError("PR #788 fixture source identity mismatch")
    if manifest.get("variant") != PR788_VARIANT_NAME:
        raise AssertionError("PR #788 fixture content mismatch: variant")
    digest = hashlib.sha256(PR788_VARIANT_PATH.read_bytes()).hexdigest()
    if manifest.get("variant_sha256") != digest:
        raise AssertionError("PR #788 fixture content mismatch: variant digest")
    return manifest


def _ensure_product_import_paths() -> None:
    overlay = os.environ.get("HUNTER_575_PRODUCT_OVERLAY")
    if overlay:
        _overlay_manifest(Path(overlay))
        # The overlay selects a repository-owned executable variant. It never
        # supplies executable code or redirects product imports outside the
        # candidate checkout: the variant patches canonical modules in place.
        name = "hunter575_pr788_overlay_variant"
        module = sys.modules.get(name)
        if module is None:
            spec = importlib.util.spec_from_file_location(name, PR788_VARIANT_PATH)
            if spec is None or spec.loader is None:
                raise AssertionError("PR #788 variant cannot be loaded")
            module = importlib.util.module_from_spec(spec)
            sys.modules[name] = module
            spec.loader.exec_module(module)
            module.apply()
    for path in (ROOT / "src", ROOT / "tests"):
        if str(path) not in sys.path:
            sys.path.insert(0, str(path))


def _committed_candidate_repo(tmp_path: Path) -> Path:
    """Snapshot committed content plus current candidate edits into a clean repo.

    Preventive evidence binds only to a clean tree. The exact candidate bytes
    are copied from the real worktree, then committed in an isolated repo so the
    CLI exercises the same content without mutating the governed checkout.
    """
    destination = tmp_path / "candidate"
    destination.mkdir()
    archive = subprocess.run(("git", "archive", "HEAD"), cwd=ROOT, capture_output=True, check=True).stdout
    subprocess.run(("tar", "-x", "-C", str(destination)), input=archive, check=True)
    tracked_changes = subprocess.run(
        ("git", "diff", "--name-only"),
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.splitlines()
    untracked = subprocess.run(
        ("git", "ls-files", "--others", "--exclude-standard"),
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.splitlines()
    changed = [*tracked_changes, *untracked]
    for relative in changed:
        target = destination / relative
        source = ROOT / relative
        if not source.exists():
            if target.exists():
                target.unlink()
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)
    subprocess.run(("git", "init", "-q"), cwd=destination, check=True)
    subprocess.run(("git", "add", "-A"), cwd=destination, check=True)
    subprocess.run(
        (
            "git",
            "-c",
            "user.email=test@example.invalid",
            "-c",
            "user.name=test",
            "commit",
            "-qm",
            "candidate",
        ),
        cwd=destination,
        check=True,
    )
    return destination


def _run_preventive_cli(root: Path, *changed_paths: str, env: dict[str, str] | None = None) -> dict[str, Any]:
    command = [sys.executable, "scripts/hunter_preventive_obligations.py", "--root", str(root)]
    for path in changed_paths:
        command.extend(("--changed-path", path))
    completed = subprocess.run(command, cwd=root, capture_output=True, text=True, check=False, env=env)
    payload = next(
        line.split(": ", 1)[1]
        for line in completed.stdout.splitlines()
        if line.startswith("[Hunter Preventive Obligations] ")
    )
    record = json.loads(payload)
    assert completed.returncode == int(record["exit_code"]), completed.stderr
    return record


def _materialize_pr788_fixture(destination: Path) -> None:
    """Materialize a descriptor-only overlay for the repository-owned variant.

    A clean deterministic checkout has no unrelated PR #788 Git object and no
    copied product tree. Only the validated descriptor is copied; executable
    behavior comes from the pinned canonical variant, never from the overlay.
    """
    _overlay_manifest(PR788_FIXTURE_ROOT)
    actual = {str(path.relative_to(PR788_FIXTURE_ROOT)) for path in PR788_FIXTURE_ROOT.rglob("*") if path.is_file()}
    if actual != {"MANIFEST.json", "README.md"}:
        raise AssertionError("PR #788 fixture file set differs from its manifest")
    destination.mkdir(parents=True, exist_ok=True)
    for name in sorted(actual):
        target = destination / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes((PR788_FIXTURE_ROOT / name).read_bytes())


def test_pr788_product_overlay_executes_all_three_selectors(tmp_path: Path) -> None:
    """Compatibility with PR #788 is proved in an isolated repository-owned overlay."""
    overlay = tmp_path / "pr788-product"
    _materialize_pr788_fixture(overlay)
    assert (overlay / "MANIFEST.json").is_file()
    assert not (overlay / "src").exists(), "the overlay must not carry copied product source"
    selectors = (
        "tests/test_issue_575_preventive_obligations.py::test_case_a_surface_bound_signature_identity_collision",
        "tests/test_issue_575_preventive_obligations.py::test_case_b_pagination_budget_does_not_discard_acquired_catalogue",
        "tests/test_issue_575_preventive_obligations.py::test_case_c_explicit_limit_still_obeys_request_budget",
    )
    env = dict(os.environ)
    env.pop("PYTEST_ADDOPTS", None)
    env["HUNTER_575_PRODUCT_OVERLAY"] = str(overlay)
    report = tmp_path / "pr788-junit.xml"
    completed = subprocess.run(
        (
            sys.executable,
            "-c",
            "import sys; from pathlib import Path; root=Path.cwd(); "
            "sys.path[:0]=[str(root/'tests'),str(root/'scripts'),str(root/'src')]; "
            "from test_issue_575_root_cause_boundaries import _ensure_product_import_paths; "
            "_ensure_product_import_paths(); import pytest; raise SystemExit(pytest.main(sys.argv[1:]))",
            "-q",
            "-p",
            "no:randomly",
            f"--junitxml={report}",
            *selectors,
        ),
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    counts = ci_impact._junit_counts(report)
    accepted, problem = ci_impact.junit_success(counts, selectors=selectors, returncode=completed.returncode)
    assert accepted, f"{problem}\n{completed.stdout + completed.stderr}"


@pytest.mark.parametrize(
    ("overrides", "returncode", "expected"),
    [
        ({}, 0, ""),
        ({}, 1, "pytest returncode 1"),
        ({"tests": 0}, 0, "no executed tests"),
        ({"failures": 1}, 0, "failures=1"),
        ({"errors": 1}, 0, "errors=1"),
        ({"skipped": 1}, 0, "skipped=1"),
        ({"cases": []}, 0, "JUnit case count"),
        (
            {
                "cases": [
                    "tests.test_issue_575_preventive_obligations::test_case_a_surface_bound_signature_identity_collision",
                    "tests.test_issue_575_preventive_obligations::test_case_b_pagination_budget_does_not_discard_acquired_catalogue",
                    "tests.test_issue_575_preventive_obligations::test_case_c_explicit_limit_was_substituted",
                ]
            },
            0,
            "required selectors did not execute",
        ),
        ({"skipped": "1"}, 0, "malformed JUnit outcome counts"),
    ],
)
def test_junit_acceptance_rejects_failed_or_substituted_evidence(
    overrides: dict[str, Any], returncode: int, expected: str
) -> None:
    """Only a clean, complete, exact-selector JUnit record may be accepted."""
    cases = [
        "tests.test_issue_575_preventive_obligations::test_case_a_surface_bound_signature_identity_collision",
        "tests.test_issue_575_preventive_obligations::test_case_b_pagination_budget_does_not_discard_acquired_catalogue",
        "tests.test_issue_575_preventive_obligations::test_case_c_explicit_limit_still_obeys_request_budget",
    ]
    counts: dict[str, Any] = {"tests": 3, "failures": 0, "errors": 0, "skipped": 0, "cases": cases}
    counts.update(overrides)
    accepted, problem = ci_impact.junit_success(
        counts,
        selectors=(
            "tests/test_issue_575_preventive_obligations.py::test_case_a_surface_bound_signature_identity_collision",
            "tests/test_issue_575_preventive_obligations.py::test_case_b_pagination_budget_does_not_discard_acquired_catalogue",
            "tests/test_issue_575_preventive_obligations.py::test_case_c_explicit_limit_still_obeys_request_budget",
        ),
        returncode=returncode,
    )
    assert accepted is (expected == "")
    if expected:
        assert expected in problem


def test_inherited_product_overlay_is_ignored_by_preventive_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A caller's foreign overlay cannot redirect preventive evidence away from the candidate."""
    overlay = tmp_path / "valid-product"
    _materialize_pr788_fixture(overlay)
    foreign = tmp_path / "foreign-product"
    _materialize_pr788_fixture(foreign)
    descriptor = json.loads((foreign / "MANIFEST.json").read_text(encoding="utf-8"))
    descriptor["variant"] = "foreign-variant"
    (foreign / "MANIFEST.json").write_text(json.dumps(descriptor, sort_keys=True) + "\n", encoding="utf-8")
    monkeypatch.setenv("HUNTER_575_PRODUCT_OVERLAY", str(foreign))
    with pytest.raises(AssertionError, match="content mismatch"):
        _ensure_product_import_paths()
    monkeypatch.setenv("HUNTER_575_PRODUCT_OVERLAY", str(overlay))
    candidate = _committed_candidate_repo(tmp_path)
    obligations = (
        {
            "id": "PO-575-B",
            "changed_paths": (),
            "selectors": [
                "tests/test_issue_575_preventive_obligations.py::test_case_b_pagination_budget_does_not_discard_acquired_catalogue"
            ],
        },
    )
    record, code = ci_impact.execute_obligations(candidate, obligations, cwd=candidate)
    assert code == 0, record
    assert record["outcome"] == "passed", record
    assert record["test_inputs"][0]["tests"] > 0, record
    assert record["test_inputs"][0]["skipped"] == 0, record
    assert record["content_identity"] == receipts.commit_tree_identity(candidate, "HEAD")


def test_preventive_obligations_cover_known_cases() -> None:
    """The canonical obligation data must stay bound to the known findings."""
    obligations, error = ci_impact.load_obligations(ROOT)
    assert not error, error
    identifiers = {str(item["id"]) for item in obligations}
    assert {"PO-575-A", "PO-575-B", "PO-575-C", "PO-575-D", "PO-575-E", "PO-575-F"} <= identifiers
    case_c = next(item for item in obligations if item["id"] == "PO-575-C")
    assert "PRRT_kwDOTRDHr868k0Fu" in case_c["finding_ids"]
    assert "4713782958" in case_c["finding_ids"]


def test_applicable_obligations_select_all_three_cases() -> None:
    obligations, error = ci_impact.load_obligations(ROOT)
    assert not error, error
    changed = (
        "src/hunter/onchain/engine.py",
        "src/hunter/onchain/evidence.py",
        "src/hunter/discovery/engine.py",
        "src/hunter/discovery/providers.py",
    )
    selected = {str(item["id"]) for item in ci_impact.applicable_obligations(obligations, changed)}
    authored = {item for item in selected if not item.startswith(ci_impact.DERIVED_OBLIGATION_PREFIX)}
    assert authored == {
        "PO-575-A",
        "PO-575-B",
        "PO-575-C",
        "PO-575-D",
        "PO-575-E",
        "PO-575-F",
        "PO-587-ONCHAIN-EVIDENCE-PARITY",
    }
    # The same files are guard implementations: their registered families are
    # enforced by derived obligations in addition to the authored PO-575 proof.
    assert any(item.startswith(ci_impact.DERIVED_OBLIGATION_PREFIX) for item in selected)


def test_missing_focused_test_fails_closed_in_bound_record(tmp_path: Path) -> None:
    """A missing selector exits zero under pytest but must not count as proof."""
    (tmp_path / "README.md").write_text("clean exact content\n", encoding="utf-8")
    subprocess.run(("git", "init", "-q"), cwd=tmp_path, check=True)
    subprocess.run(("git", "add", "README.md"), cwd=tmp_path, check=True)
    subprocess.run(
        ("git", "-c", "user.email=test@example.invalid", "-c", "user.name=test", "commit", "-qm", "fixture"),
        cwd=tmp_path,
        check=True,
    )
    missing = (
        {
            "id": "PO-MISSING",
            "changed_paths": ["src/hunter/discovery/engine.py"],
            "selectors": ["tests/test_does_not_exist.py::test_missing"],
        },
    )
    record, code = ci_impact.execute_obligations(tmp_path, missing, cwd=tmp_path)
    assert code == 2
    assert record["outcome"] == "blocked"
    assert "focused test selectors are missing" in record["error"]
    assert record["trusted_proof"] is False
    assert record["evidence_digest"] == ci_impact.evidence_digest(
        {key: value for key, value in record.items() if key != "evidence_digest"}
    )


def _committed_fixture_repo(tmp_path: Path, test_source: str) -> Path:
    """Create a clean committed repository containing one focused test."""
    (tmp_path / "README.md").write_text("fixture\n", encoding="utf-8")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_focused.py").write_text(test_source, encoding="utf-8")
    subprocess.run(("git", "init", "-q"), cwd=tmp_path, check=True)
    subprocess.run(("git", "add", "."), cwd=tmp_path, check=True)
    subprocess.run(
        ("git", "-c", "user.email=test@example.invalid", "-c", "user.name=test", "commit", "-qm", "fixture"),
        cwd=tmp_path,
        check=True,
    )
    return tmp_path


def _assert_digest_describes_final_record(record: dict[str, Any]) -> None:
    assert record["evidence_digest"] == ci_impact.evidence_digest(
        {key: value for key, value in record.items() if key != "evidence_digest"}
    )


def test_skipped_focused_test_is_blocked_in_bound_record(tmp_path: Path) -> None:
    """A skipped selector exits zero under pytest but must not count as proof."""
    fixture = _committed_fixture_repo(
        tmp_path,
        "import pytest\n\ndef test_focused() -> None:\n    pytest.skip('not executed')\n",
    )
    obligations = (
        {
            "id": "PO-SKIP",
            "changed_paths": ["src/hunter/discovery/providers.py"],
            "selectors": ["tests/test_focused.py::test_focused"],
        },
    )
    record, code = ci_impact.execute_obligations(fixture, obligations, cwd=fixture)
    assert code != 0
    assert record["outcome"] == "blocked"
    assert "skipped" in record["error"]
    assert record["test_inputs"][0]["skipped"] == 1
    assert record["trusted_proof"] is False
    _assert_digest_describes_final_record(record)


def test_executed_focused_test_digest_describes_final_record(tmp_path: Path) -> None:
    """The emitted digest must cover the final execution record exactly once."""
    fixture = _committed_fixture_repo(
        tmp_path,
        "def test_focused() -> None:\n    assert True\n",
    )
    obligations = (
        {
            "id": "PO-EXEC",
            "changed_paths": ["src/hunter/discovery/providers.py"],
            "selectors": ["tests/test_focused.py::test_focused"],
        },
    )
    record, code = ci_impact.execute_obligations(fixture, obligations, cwd=fixture)
    assert code == 0
    assert record["outcome"] == "passed"
    assert record["test_inputs"][0]["tests"] == 1
    assert record["test_inputs"][0]["skipped"] == 0
    assert record["trusted_proof"] is False
    _assert_digest_describes_final_record(record)


def _review_for_family_evidence(evidence: str) -> dict[str, Any]:
    changes = (ingress.ConnectorFileChange("modified", "src/hunter/onchain/evidence.py", "", "a" * 40),)
    claims = review.build_claims(
        issue="575",
        base_ref="main",
        base_sha="b" * 40,
        changes=changes,
        acceptance_criteria=(
            {
                "id": "AC-1",
                "criterion": "surface-bound observations keep distinct signed identities",
                "verdict": "satisfied",
                "evidence": evidence,
            },
        ),
        defect_families=({"family": "DFF-087", "outcome": "clear", "evidence": evidence},),
        findings=(),
        adversarial_dimensions=tuple(review.REQUIRED_ADVERSARIAL_DIMENSIONS),
    )
    return review.document_for(claims)


def _real_families() -> tuple[dict[str, Any], ...]:
    families, error = review.load_families(ROOT / "docs" / "DEFECT_REGISTRY.json")
    assert not error, error
    return families


def _canonical_family(family_id: str) -> tuple[dict[str, Any], ...]:
    return tuple(item for item in _real_families() if item["id"] == family_id)


def test_prompt_digest_or_selected_rules_digest_is_not_execution_evidence() -> None:
    """Manual adoption prose, prompt SHA and selected-rules SHA are assertions, not proof."""
    for evidence in (
        "prompt_sha256=" + "0" * 64,
        "selected_prevention_rules_sha256=" + "1" * 64,
        "manual OpenCode session swept DFF-087 and found it clear",
    ):
        verdict = review.verify_claims(
            _review_for_family_evidence(evidence),
            base_sha="b" * 40,
            changes=(ingress.ConnectorFileChange("modified", "src/hunter/onchain/evidence.py", "", "a" * 40),),
            families=_canonical_family("DFF-087"),
            require_authority=False,
        )
        assert verdict.ok is False, evidence
        assert "committed regression selector" in verdict.reason


def test_committed_regression_selector_names_satisfies_the_evidence_shape() -> None:
    selector = "tests/test_issue_575_preventive_obligations.py::test_case_a_surface_bound_signature_identity_collision"
    changes = (ingress.ConnectorFileChange("modified", "src/hunter/onchain/evidence.py", "", "a" * 40),)
    verdict = review.verify_claims(
        _review_for_family_evidence("executed " + selector + " against exact HEAD"),
        base_sha="b" * 40,
        changes=changes,
        families=_canonical_family("DFF-087"),
        require_authority=False,
    )
    assert verdict.ok is True, verdict.reason


def expected_po575() -> dict[str, Any]:
    return {
        "PO-575-D": "DFF-073",
        "PO-575-E": "DFF-064",
        "PO-575-F": "DFF-075",
        "PO-575-A": "DFF-087",
        "PO-575-B": "DFF-088",
        "PO-575-C": "DFF-089",
        "PO-575-NATIVE": "DFF-090",
        "PO-575-RECEIPT": "DFF-075",
        "PO-575-ORIGINAL-THREAD": "DFF-060",
        "PO-575-MUTATION": "DFF-091",
    }


def _assert_preventive_registry_contract(
    obligations: tuple[dict[str, Any], ...],
    families: tuple[dict[str, Any], ...],
    root: Path = ROOT,
) -> None:
    """Every PO-575 obligation stays registered and every obligation is well-formed.

    Completeness is a subset check, not an exact-set assertion: a later issue may
    legitimately extend the registry (e.g. PO-794-RED-TO-NORMAL) without weakening
    the PO-575 contract, while dropping any PO-575 obligation still fails closed.
    Each obligation -- present or future -- must map to a committed family whose
    regression evidence and changed-path scope actually cover its executable
    selectors, so an extension cannot smuggle in unexecutable preventive proof.
    """
    family_by_id = {str(item["id"]): item for item in families}
    obligation_ids = {obligation["id"] for obligation in obligations}
    assert set(expected_po575()) <= obligation_ids, "every PO-575 obligation must remain registered"
    for obligation in obligations:
        family_ids = obligation["families"]
        if obligation["id"] in expected_po575():
            assert expected_po575()[obligation["id"]] in family_ids, obligation
        requirements, requirement_error = ws.preventive_selector_requirements(family_ids, root)
        assert not requirement_error, requirement_error
        union_regression = set()
        union_scopes = set()
        union_requirements = set()
        for family_id in family_ids:
            family = family_by_id[family_id]
            union_regression.update(family["regression_evidence"])
            union_scopes.update(family["applicability"]["changed_paths"])
            union_requirements.update(requirements[family_id])
        assert set(obligation["selectors"]) <= union_regression, obligation
        assert any(
            ci_impact.path_matches_scope_entry(path, scope)
            for path in obligation["changed_paths"]
            for scope in union_scopes
        ), obligation
        assert set(obligation["selectors"]) <= union_requirements, obligation


def test_real_registry_preventive_selector_evidence_is_required() -> None:
    """Every real obligation maps to a committed family and its executable selector."""
    obligations, error = ci_impact.load_obligations(ROOT)
    assert not error, error
    families = _real_families()
    _assert_preventive_registry_contract(obligations, families)

    required = review.applicable_family_ids(families, ("src/hunter/onchain/evidence.py",))
    assert "DFF-087" in required
    prose = review.verify_claims(
        _review_for_family_evidence("manual OpenCode session swept DFF-087 and found it clear"),
        base_sha="b" * 40,
        changes=(ingress.ConnectorFileChange("modified", "src/hunter/onchain/evidence.py", "", "a" * 40),),
        families=_canonical_family("DFF-087"),
        require_authority=False,
    )
    assert prose.ok is False
    assert "committed regression selector" in prose.reason


def test_preventive_registry_supports_future_extensions_without_dropping_po575(tmp_path: Path) -> None:
    """A legitimate registry extension is accepted; dropping a PO-575 obligation is not.

    Regression for the recurring defect where the completeness check asserted the
    global obligation set equals exactly the PO-575 set, so adding a later issue's
    obligation (PO-794-RED-TO-NORMAL) failed the test instead of being validated.
    """
    payload = json.loads((ROOT / "docs" / "DEFECT_REGISTRY.json").read_text(encoding="utf-8"))
    obligations = payload["preventive_obligations"]
    extension = {**obligations[0], "id": "PO-900-FUTURE"}
    (tmp_path / "docs").mkdir()
    registry = tmp_path / "docs" / "DEFECT_REGISTRY.json"

    payload["preventive_obligations"] = [*obligations, extension]
    registry.write_text(json.dumps(payload), encoding="utf-8")
    module = importlib.import_module("hunter_workflow_state")
    loaded, error = module.load_preventive_obligations(tmp_path)
    assert not error, error
    families = _real_families()
    ids = {obligation["id"] for obligation in loaded}
    assert set(expected_po575()) <= ids
    assert "PO-900-FUTURE" in ids
    _assert_preventive_registry_contract(loaded, families, tmp_path)

    payload["preventive_obligations"] = [item for item in obligations if item["id"] != "PO-575-A"]
    registry.write_text(json.dumps(payload), encoding="utf-8")
    reduced, reduced_error = module.load_preventive_obligations(tmp_path)
    assert not reduced_error, reduced_error
    with pytest.raises(AssertionError):
        _assert_preventive_registry_contract(reduced, families, tmp_path)


def test_unknown_preventive_family_mapping_fails_closed(tmp_path: Path) -> None:
    """An obligation naming a family outside the canonical registry is unusable."""
    payload = json.loads((ROOT / "docs" / "DEFECT_REGISTRY.json").read_text(encoding="utf-8"))
    payload["preventive_obligations"][0]["families"] = ["DFF-999"]
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "DEFECT_REGISTRY.json").write_text(json.dumps(payload), encoding="utf-8")
    module = importlib.import_module("hunter_workflow_state")
    obligations, error = module.load_preventive_obligations(tmp_path)
    assert obligations == ()
    assert "unknown family DFF-999" in error
    requirements, requirement_error = module.preventive_selector_requirements(("DFF-999",), tmp_path)
    assert requirements == {}
    assert "unknown family DFF-999" in requirement_error


def test_unscoped_manual_entry_without_registry_obligations_fails_closed(tmp_path: Path) -> None:
    """A plain manual session has no scoped obligation data and cannot opt out."""
    payload = json.loads((ROOT / "docs" / "DEFECT_REGISTRY.json").read_text(encoding="utf-8"))
    payload.pop("preventive_obligations")
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "DEFECT_REGISTRY.json").write_text(json.dumps(payload), encoding="utf-8")
    module = importlib.import_module("hunter_workflow_state")
    obligations, error = module.load_preventive_obligations(tmp_path)
    assert obligations == ()
    assert "preventive_obligations" in error
