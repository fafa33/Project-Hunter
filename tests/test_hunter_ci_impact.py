from hunter_ci_impact import classify_review_metadata_only, select_tests


def test_class_qualified_selector_matches_junit_classname():
    """A ``file.py::Class::test`` selector must resolve to pytest's dotted classname.

    Regression (Issue #794 DPM effectiveness): the JUnit matcher only handled
    module-level selectors, so a valid class-based preventive selector executed
    green yet was rejected as "did not execute", blocking publication.
    """
    import hunter_ci_impact as impact

    selector = "tests/test_x.py::TestGroup::test_case"
    counts = {
        "tests": 1,
        "failures": 0,
        "errors": 0,
        "skipped": 0,
        "cases": ["tests.test_x.TestGroup::test_case"],
    }
    ok, reason = impact.junit_success(counts, selectors=(selector,), returncode=0)
    assert ok, reason


def test_module_level_selector_still_matches_junit():
    import hunter_ci_impact as impact

    counts = {
        "tests": 1,
        "failures": 0,
        "errors": 0,
        "skipped": 0,
        "cases": ["tests.test_x::test_case"],
    }
    ok, reason = impact.junit_success(counts, selectors=("tests/test_x.py::test_case",), returncode=0)
    assert ok, reason


def test_changed_test_maps_to_itself():
    assert select_tests(["tests/test_foo.py"], {"tests/test_foo.py"})[1] == ("tests/test_foo.py",)


def test_script_maps_to_focused_test():
    assert select_tests(["scripts/hunter_pr_preflight.py"], {"tests/test_hunter_pr_preflight.py"})[1] == (
        "tests/test_hunter_pr_preflight.py",
    )


def test_unknown_script_fails_closed():
    assert select_tests(["scripts/unknown.py"], set())[0]


def test_workflow_requires_full():
    assert select_tests([".github/workflows/ci.yml"], {"tests/test_ci.py"})[0]


def test_empty_diff_requires_full():
    assert select_tests([], set())[0]


def test_deleted_test_requires_full():
    assert select_tests(["tests/test_removed.py"], set())[0]


def test_dependency_change_requires_full():
    assert select_tests(["requirements/ci-constraints.txt"], set())[0]


def test_cli_focused_executes_and_propagates_failure(monkeypatch, tmp_path):
    import subprocess
    import sys

    import hunter_ci_impact as impact

    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_example.py").write_text("def test_example(): pass\n")
    monkeypatch.setattr(impact, "ROOT", tmp_path)
    monkeypatch.setattr(sys, "argv", ["impact", "--base", "a" * 40, "--head", "b" * 40, "--run-focused"])
    monkeypatch.setenv("PYTEST_ADDOPTS", "-n auto")
    calls = []

    def fake_run(command, **kwargs):
        calls.append((command, kwargs))
        if command[:3] == ["git", "merge-base", "--is-ancestor"]:
            return subprocess.CompletedProcess(command, 0)
        if command[0] == "git":
            return subprocess.CompletedProcess(command, 0, stdout="tests/test_example.py\n")
        assert command == [sys.executable, "-m", "pytest", "-q", "tests/test_example.py"]
        assert "PYTEST_ADDOPTS" not in kwargs["env"]
        return subprocess.CompletedProcess(command, 1)

    monkeypatch.setattr(impact.subprocess, "run", fake_run)
    assert impact.main() == 1
    assert len(calls) == 3


def test_cli_diff_failure_fails_closed(monkeypatch, tmp_path):
    import subprocess
    import sys

    import hunter_ci_impact as impact

    monkeypatch.setattr(impact, "ROOT", tmp_path)
    monkeypatch.setattr(sys, "argv", ["impact", "--base", "a" * 40, "--head", "b" * 40, "--run-focused"])
    calls = []

    def fake_run(command, **kwargs):
        calls.append(command)
        if command[:3] == ["git", "merge-base", "--is-ancestor"]:
            return subprocess.CompletedProcess(command, 0)
        return subprocess.CompletedProcess(command, 128, stderr="invalid revision")

    monkeypatch.setattr(impact.subprocess, "run", fake_run)
    assert impact.main() == 2
    assert len(calls) == 2


def test_cli_full_required_never_runs_focused(monkeypatch, tmp_path):
    import subprocess
    import sys

    import hunter_ci_impact as impact

    monkeypatch.setattr(impact, "ROOT", tmp_path)
    monkeypatch.setattr(sys, "argv", ["impact", "--base", "a" * 40, "--head", "b" * 40, "--run-focused"])
    calls = []

    def fake_run(command, **kwargs):
        calls.append(command)
        if command[:3] == ["git", "merge-base", "--is-ancestor"]:
            return subprocess.CompletedProcess(command, 0)
        return subprocess.CompletedProcess(command, 0, stdout="pyproject.toml\n")

    monkeypatch.setattr(impact.subprocess, "run", fake_run)
    assert impact.main() == 0
    assert len(calls) == 2


def test_cli_rejects_untrusted_git_revision_arguments(monkeypatch):
    import sys

    import hunter_ci_impact as impact

    monkeypatch.setattr(sys, "argv", ["impact", "--base", "HEAD~1", "--head", "b" * 40])
    assert impact.main() == 2


def test_review_request_only_classification_is_advisory():
    assert classify_review_metadata_only([".hunter/pre-ready-hostile-review.json"])
    assert not classify_review_metadata_only([])
    assert not classify_review_metadata_only([".hunter/pre-ready-hostile-review.json", "pyproject.toml"])
    assert not classify_review_metadata_only([".hunter/pre-ready-hostile-review.json.bak"])
    assert select_tests([".hunter/pre-ready-hostile-review.json"], set())[0]


def test_cross_head_equivalence_candidate_never_accepts_unknown_inputs():
    from hunter_ci_impact import classify_cross_head_equivalence_candidate as eligible

    metadata = [".hunter/pre-ready-hostile-review.json"]
    assert eligible(changed=metadata, base_unchanged=True, definitions_unchanged=True, toolchain_unchanged=True)
    for overrides in (
        {"base_unchanged": False},
        {"definitions_unchanged": False},
        {"toolchain_unchanged": False},
        {"changed": [".hunter/pre-ready-hostile-review.json", "pyproject.toml"]},
        {"changed": []},
    ):
        inputs = dict(changed=metadata, base_unchanged=True, definitions_unchanged=True, toolchain_unchanged=True)
        inputs.update(overrides)
        assert not eligible(**inputs)


def test_cli_rejects_divergent_base_before_diff_or_tests(monkeypatch, tmp_path):
    import subprocess
    import sys

    import hunter_ci_impact as impact

    monkeypatch.setattr(impact, "ROOT", tmp_path)
    monkeypatch.setattr(sys, "argv", ["impact", "--base", "a" * 40, "--head", "b" * 40, "--run-focused"])
    calls = []

    def fake_run(command, **kwargs):
        calls.append(command)
        assert command == ["git", "merge-base", "--is-ancestor", "a" * 40, "b" * 40]
        return subprocess.CompletedProcess(command, 1)

    monkeypatch.setattr(impact.subprocess, "run", fake_run)
    assert impact.main() == 2
    assert len(calls) == 1


def test_registry_contract_delta_selects_and_enforces_consumers(tmp_path, capsys):
    """Registry-only applicability edits must execute consumer contracts before push."""
    import json
    import subprocess

    import hunter_ci_impact as impact

    def git(*args):
        return subprocess.check_output(
            [
                "git",
                "-c",
                "user.name=Fixture",
                "-c",
                "user.email=fixture@example.invalid",
                "-c",
                "commit.gpgsign=false",
                *args,
            ],
            cwd=tmp_path,
            text=True,
        ).strip()

    (tmp_path / "docs").mkdir()
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests/test_contract.py").write_text(
        "from pathlib import Path\ndef test_primary(): pass\n"
        'def test_consumer(): assert Path("value.txt").read_text() == "good"\n'
    )
    (tmp_path / "value.txt").write_text("bad")
    primary = "tests/test_contract.py::test_primary"
    consumer = "tests/test_contract.py::test_consumer"
    registry = {
        "families": [
            {
                "id": "DFF-TEST",
                "applicability": {"changed_paths": ["old.py"]},
                "regression_evidence": [primary, consumer],
            }
        ],
        "preventive_obligations": [
            {
                "id": "PO-TEST",
                "finding_ids": ["finding"],
                "families": ["DFF-TEST"],
                "changed_paths": ["old.py"],
                "selectors": [primary],
                "consumer_selectors": [consumer],
            }
        ],
    }
    path = tmp_path / "docs/DEFECT_REGISTRY.json"
    path.write_text(json.dumps(registry))
    git("init", "-q")
    git("add", ".")
    git("commit", "-qm", "base")
    base = git("rev-parse", "HEAD")
    registry["families"][0]["applicability"]["changed_paths"].append("new.py")
    path.write_text(json.dumps(registry))
    git("add", ".")
    git("commit", "-qm", "applicability change only")
    assert impact.enforce_preventive_obligations(base, git("rev-parse", "HEAD"), cwd=tmp_path) == 2
    blocked = capsys.readouterr().out
    assert consumer in blocked and '"outcome": "blocked"' in blocked

    (tmp_path / "value.txt").write_text("good")
    git("add", ".")
    git("commit", "-qm", "correct consumer")
    assert impact.enforce_preventive_obligations(base, git("rev-parse", "HEAD"), cwd=tmp_path) == 0
    assert consumer in capsys.readouterr().out
    green = git("rev-parse", "HEAD")
    (tmp_path / "unrelated.md").write_text("unrelated")
    git("add", ".")
    git("commit", "-qm", "unrelated")
    assert impact.enforce_preventive_obligations(green, git("rev-parse", "HEAD"), cwd=tmp_path) == 0
    assert "no applicable" in capsys.readouterr().out

    # Removing a declared consumer cannot remove the check from this publication.
    before_removal = git("rev-parse", "HEAD")
    registry["preventive_obligations"][0]["consumer_selectors"] = []
    path.write_text(json.dumps(registry))
    (tmp_path / "value.txt").write_text("bad")
    git("add", ".")
    git("commit", "-qm", "attempt to drop consumer while breaking it")
    assert impact.enforce_preventive_obligations(before_removal, git("rev-parse", "HEAD"), cwd=tmp_path) == 2
    assert consumer in capsys.readouterr().out


def test_registry_obligations_cover_real_applicability_and_producer_contracts():
    import hunter_ci_impact as impact

    obligations, error = impact.load_obligations()
    assert not error, error
    selected = impact.applicable_obligations(obligations, ("docs/DEFECT_REGISTRY.json",))
    consumers = {selector for item in selected for selector in item.get("consumer_selectors", ())}
    assert (
        "tests/test_issue_412_prevention_gate.py::test_dependency_manifests_are_deliberately_outside_the_review_scope"
        in consumers
    )
    assert (
        "tests/test_hunter_canonicalization_candidate_pr.py::test_propose_opens_draft_pr_for_confirmed_finding"
        in consumers
    )


def test_consumer_selectors_require_safe_committed_family_evidence(tmp_path):
    import json

    import hunter_ci_impact as impact

    original = json.loads((impact.ROOT / "docs/DEFECT_REGISTRY.json").read_text())
    (tmp_path / "docs").mkdir()
    path = tmp_path / "docs/DEFECT_REGISTRY.json"
    for invalid in (
        "not-a-list",
        ["../escape.py::test_case"],
        ["/absolute.py::test_case"],
        ["tests/test_unregistered.py::test_case"],
    ):
        payload = json.loads(json.dumps(original))
        payload["preventive_obligations"][0]["consumer_selectors"] = invalid
        path.write_text(json.dumps(payload))
        loaded, error = impact.load_obligations(tmp_path)
        assert loaded == () and error, invalid


def test_preventive_git_subprocesses_ignore_hook_repository_binding(tmp_path, monkeypatch):
    """The hook's GIT_DIR must not redirect consumer fixtures into the writer repo."""
    import os
    import subprocess

    import hunter_ci_impact as impact

    for name in ("candidate", "foreign"):
        (tmp_path / name).mkdir()
        subprocess.run(["git", "init", "-q", str(tmp_path / name)], check=True)
    for name in ("candidate", "foreign"):
        subprocess.run(["git", "config", "marker.binding", name], cwd=tmp_path / name, check=True)
    cases = (
        {"GIT_DIR": str(tmp_path / "foreign/.git"), "GIT_WORK_TREE": str(tmp_path / "foreign")},
        {"GIT_CONFIG_PARAMETERS": "'core.worktree=" + str(tmp_path / "foreign") + "'"},
        {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "core.worktree", "GIT_CONFIG_VALUE_0": str(tmp_path / "foreign")},
        {"GIT_CONFIG": str(tmp_path / "foreign/.git/config")},
    )
    for binding in cases:
        with monkeypatch.context() as context:
            for key, value in binding.items():
                context.setenv(key, value)
            environment = impact.preventive_environment()
            actual = subprocess.check_output(
                ["git", "rev-parse", "--show-toplevel"], cwd=tmp_path / "candidate", env=environment, text=True
            ).strip()
            assert os.path.realpath(actual) == os.path.realpath(tmp_path / "candidate"), binding
            marker = subprocess.check_output(
                ["git", "config", "marker.binding"], cwd=tmp_path / "candidate", env=environment, text=True
            ).strip()
            assert marker == "candidate", binding
            assert not (set(binding) & set(environment))


def test_preventive_evidence_rejects_candidate_mutation_during_execution(tmp_path):
    import subprocess

    import hunter_ci_impact as impact

    (tmp_path / "tests").mkdir()
    selector = "tests/test_mutation.py::test_mutation"
    (tmp_path / "tests/test_mutation.py").write_text(
        "from pathlib import Path\nimport subprocess\n"
        "def test_mutation():\n"
        '    Path("changed.txt").write_text("changed")\n'
        '    subprocess.run(["git", "add", "."], check=True)\n'
        '    subprocess.run(["git", "-c", "user.name=Fixture", "-c", '
        '"user.email=fixture@example.invalid", "-c", "commit.gpgsign=false", '
        '"commit", "-qm", "mutation"], check=True)\n'
    )
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-qm",
            "base",
        ],
        cwd=tmp_path,
        check=True,
    )
    record, code = impact.execute_obligations(tmp_path, ({"id": "PO-MUTATION", "selectors": (selector,)},))
    assert code == 2
    assert record["outcome"] == "blocked"
    assert "changed" in record["error"]


def test_read_only_preventive_selector_does_not_dirty_candidate(tmp_path):
    import subprocess

    import hunter_ci_impact as impact

    (tmp_path / "tests").mkdir()
    (tmp_path / "tests/test_clean.py").write_text("def test_clean(): pass\n")
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-qm",
            "base",
        ],
        cwd=tmp_path,
        check=True,
    )
    record, code = impact.execute_obligations(
        tmp_path, ({"id": "PO-CLEAN", "selectors": ("tests/test_clean.py::test_clean",)},)
    )
    assert code == 0, record
    assert not list((tmp_path / "tests").rglob("*.pyc"))


def test_registry_history_rejects_git_options_before_any_file_write(tmp_path):
    import subprocess

    import hunter_ci_impact as impact
    import pytest

    (tmp_path / "docs").mkdir()
    (tmp_path / "docs/DEFECT_REGISTRY.json").write_bytes((impact.ROOT / "docs/DEFECT_REGISTRY.json").read_bytes())
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-qm",
            "base",
        ],
        cwd=tmp_path,
        check=True,
    )
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=tmp_path, text=True).strip()
    assert impact.registry_contract_obligations(tmp_path, "HEAD", "HEAD") == ()
    # git show otherwise treats this caller-supplied revision as --output and
    # writes outside its intended read path before JSON parsing can reject it.
    output = tmp_path / "injected:docs/DEFECT_REGISTRY.json"
    output.parent.mkdir()
    with pytest.raises(ValueError):
        impact.registry_contract_obligations(tmp_path, "--output=" + str(tmp_path / "injected"), head)
    assert not output.exists()
    diff_output = tmp_path / "injected-diff.txt"
    assert impact.enforce_preventive_obligations(head, "--output=" + str(diff_output), cwd=tmp_path) == 2
    assert not diff_output.exists()


def test_issue794_infrastructure_producer_and_consumer_paths_select_behavioral_obligations():
    import hunter_ci_impact as impact

    obligations, error = impact.load_obligations()
    assert not error, error
    groups = {
        "PO-794-TRANSPORT-UNAVAILABLE": [
            "scripts/hunter_github_transport.py",
            "scripts/hunter_preflight_reuse_decision.py",
            "tests/test_preflight_reuse_decision.py",
        ],
        "PO-794-REGISTRY-EXTENSION": [
            "docs/DEFECT_REGISTRY.json",
            "scripts/hunter_canonicalization_candidate_pr.py",
            "tests/test_hunter_canonicalization_candidate_pr.py",
        ],
        "PO-794-CLI-CAPABILITIES": [
            "scripts/bootstrap_hunter_review_runner.sh",
            "scripts/hunter_gh_toolchain.py",
            ".github/workflows/hunter-canonicalization-auto.yml",
            "tests/test_hunter_gh_toolchain.py",
        ],
        "PO-794-CODEQL-LIFECYCLE": [
            "scripts/hunter_codeql_bridge.py",
            "scripts/hunter_resolution_reconcile_ingress.py",
            "tests/test_hma1_trusted_gate.py",
            "tests/test_hunter_review_orchestrator.py",
            "tests/test_issue_575_workflow_temp_input_contract.py",
            "tests/test_issue_agent_resolution_reconcile.py",
            ".github/workflows/hunter-merge-readiness.yml",
            ".github/workflows/codeql-default-setup-bridge.yml",
            ".github/workflows/hunter-governance-reconcile.yml",
            "scripts/hunter_merge_readiness_v2.py",
            "tests/test_codeql_bridge_resilience.py",
        ],
    }
    for ident, paths in groups.items():
        for path in paths:
            selected = impact.applicable_obligations(obligations, (path,))
            selected = {item["id"]: item for item in selected}
            assert ident in selected, (ident, path)
            item = selected[ident]
            assert item["selectors"] and item["consumer_selectors"]
    import ast
    from pathlib import Path

    for ident, filename in [
        ("PO-794-CLI-CAPABILITIES", "tests/test_hunter_gh_toolchain.py"),
        ("PO-794-CODEQL-LIFECYCLE", "tests/test_codeql_bridge_resilience.py"),
    ]:
        item = next(o for o in obligations if o["id"] == ident)
        required = {
            filename + "::" + node.name
            for node in ast.parse((Path(impact.ROOT) / filename).read_text()).body
            if isinstance(node, ast.FunctionDef) and node.name.startswith("test_")
        }
        assert required <= set(item["selectors"]) | set(item["consumer_selectors"])
    assert impact.applicable_obligations(obligations, ("docs/unrelated-explanation.md",)) == ()


def test_parameterized_parent_selector_accepts_executed_cases_without_cross_binding():
    import hunter_ci_impact as impact

    counts = {
        "tests": 2,
        "failures": 0,
        "errors": 0,
        "skipped": 0,
        "cases": ["tests.test_x.TestGroup::test_case[Linux]", "tests.test_x.TestGroup::test_case[Darwin]"],
    }
    parent = "tests/test_x.py::TestGroup::test_case"
    assert impact.junit_success(counts, selectors=(parent,), returncode=0)[0]
    assert impact.junit_success(counts, selectors=(parent + "[Linux]",), returncode=0)[0]
    for wrong in (
        parent + "[Windows]",
        parent + "_unexecuted",
        "tests/test_other.py::TestGroup::test_case",
        "tests/test_x.py::OtherGroup::test_case",
    ):
        assert not impact.junit_success(counts, selectors=(wrong,), returncode=0)[0]
    assert not impact.junit_success({**counts, "skipped": 1}, selectors=(parent,), returncode=0)[0]
    assert not impact.junit_success(counts, selectors=(parent,), returncode=1)[0]
