import json
import subprocess
from pathlib import Path

import hunter_ci_impact as impact
import pytest
from canonicalization_test_support import ReadOnlyRun, _assert_reader_only, _git, _observation, _read_plan, _seed_origin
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
    # The canonical mapping owns the relocated path; an assertion literal
    # must not create an artificial reverse dependency on that test package.
    assert sum(selector.endswith("::test_propose_opens_draft_pr_for_confirmed_finding") for selector in consumers) == 1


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


def test_preventive_git_subprocesses_ignore_inherited_writer_identity(tmp_path, monkeypatch):
    """Nested signed-provenance fixtures must use their own configured identities."""
    import os
    import subprocess

    import hunter_ci_impact as impact

    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    subprocess.run(["git", "config", "user.name", "Fixture Writer"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.email", "fixture@example.invalid"], cwd=tmp_path, check=True)
    hostile = {
        "GIT_AUTHOR_NAME": "GIT Hostile Author",
        "GIT_AUTHOR_EMAIL": "git-hostile-author@example.invalid",
        "GIT_COMMITTER_NAME": "GIT Hostile Committer",
        "GIT_COMMITTER_EMAIL": "git-hostile-committer@example.invalid",
        "EMAIL": "hostile-email@example.invalid",
    }
    for key, value in hostile.items():
        monkeypatch.setenv(key, value)
    env = impact.preventive_environment()
    assert not (set(hostile) & set(env))
    for role in ("GIT_AUTHOR_IDENT", "GIT_COMMITTER_IDENT"):
        identity = subprocess.check_output(["git", "var", role], cwd=tmp_path, env=env, text=True)
        assert identity.startswith("Fixture Writer <fixture@example.invalid>")
    # The caller remains untouched: an actual publication still evaluates
    # the real commit headers rather than silently laundering its identity.
    assert all(os.environ[key] == value for key, value in hostile.items())


def test_852_nested_identity_consumer_is_selected_without_recursion():
    import hunter_ci_impact as impact

    obligations, error = impact.load_obligations(impact.ROOT)
    assert not error, error
    (consumer,) = {
        selector
        for item in obligations
        for selector in item.get("consumer_selectors", ())
        if selector.endswith("::test_propose_records_canonicalized_commits_under_the_bound_writer_identity")
    }
    direct = "tests/test_hunter_ci_impact.py::test_preventive_git_subprocesses_ignore_inherited_writer_identity"
    for path in ("scripts/hunter_ci_impact.py", ".github/workflows/hunter-trusted-preflight-upgrade.yml"):
        selected = impact.applicable_obligations(obligations, (path,))
        assert any(consumer in item.get("consumer_selectors", ()) for item in selected), path
        assert any(direct in item["selectors"] for item in selected), path
    assert all(consumer not in item["selectors"] for item in obligations)

    from hunter.evidence_intelligence.engineering_context_authority import EngineeringContextAuthority
    from hunter.evidence_intelligence.smart_prompt_routing import ENGINEERING_IMPLEMENT_TASK_KEY
    from hunter.task_scope import TaskScopeContract

    scope = TaskScopeContract(
        task_id="852-nested-prevention",
        branch_pattern="issue-*",
        base_sha="a" * 40,
        allowed_paths=("scripts/hunter_ci_impact.py",),
    )
    context = EngineeringContextAuthority().compile(ENGINEERING_IMPLEMENT_TASK_KEY, scope=scope)
    family = next(item for item in context["applicable_defect_families"] if item["id"] == "DFF-086")
    assert "caller Git identity" in family["invariant"]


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


def _init_obligation_repo(path):
    """Create the minimal clean Git content identity execute_obligations binds to."""
    import subprocess

    subprocess.run(["git", "init", "-q"], cwd=path, check=True)
    subprocess.run(["git", "add", "."], cwd=path, check=True)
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
        cwd=path,
        check=True,
    )


def test_compatible_selectors_execute_in_one_deterministic_batch(tmp_path):
    """Duplicate selectors across obligations and same-file selectors share one process."""
    import hunter_ci_impact as impact

    (tmp_path / "tests").mkdir()
    (tmp_path / "tests/test_batch.py").write_text("def test_one(): pass\ndef test_two(): pass\n")
    _init_obligation_repo(tmp_path)
    primary = "tests/test_batch.py::test_one"
    secondary = "tests/test_batch.py::test_two"
    record, code = impact.execute_obligations(
        tmp_path,
        (
            {"id": "PO-FIRST", "selectors": (primary,)},
            {"id": "PO-SECOND", "selectors": (primary, secondary)},
        ),
    )
    assert code == 0, record
    assert record["execution"]["invocations"] == 1
    assert record["execution"]["required_selectors"] == 2
    assert record["execution"]["deduplicated_selectors"] == 1
    assert record["execution"]["executed_selectors"] == 2
    assert [item["selector"] for item in record["test_inputs"]] == [primary, secondary]
    assert all(item["outcome"] == "executed" for item in record["test_inputs"])


def test_batch_isolation_groups_one_process_per_test_file(tmp_path):
    """File-level isolation survives batching; two files never share a process."""
    import hunter_ci_impact as impact

    (tmp_path / "tests").mkdir()
    (tmp_path / "tests/test_alpha.py").write_text("def test_alpha(): pass\n")
    (tmp_path / "tests/test_beta.py").write_text("def test_beta(): pass\n")
    _init_obligation_repo(tmp_path)
    record, code = impact.execute_obligations(
        tmp_path,
        (
            {
                "id": "PO-ISOLATION",
                "selectors": (
                    "tests/test_alpha.py::test_alpha",
                    "tests/test_beta.py::test_beta",
                ),
            },
        ),
    )
    assert code == 0, record
    assert record["execution"]["invocations"] == 2
    assert {batch["selector_file"] for batch in record["execution"]["batches"]} == {
        "tests/test_alpha.py",
        "tests/test_beta.py",
    }


def test_skipped_selector_fails_closed_without_poisoning_a_passing_one(tmp_path):
    import hunter_ci_impact as impact

    (tmp_path / "tests").mkdir()
    (tmp_path / "tests/test_skip_batch.py").write_text(
        "import pytest\n\ndef test_ok():\n    pass\n\ndef test_skipped():\n    pytest.skip('required')\n"
    )
    _init_obligation_repo(tmp_path)
    record, code = impact.execute_obligations(
        tmp_path,
        (
            {
                "id": "PO-SKIP",
                "selectors": (
                    "tests/test_skip_batch.py::test_ok",
                    "tests/test_skip_batch.py::test_skipped",
                ),
            },
        ),
    )
    assert code == 2
    assert record["execution"]["invocations"] == 1
    results = {item["selector"]: item for item in record["test_inputs"]}
    assert results["tests/test_skip_batch.py::test_ok"]["outcome"] == "executed"
    assert results["tests/test_skip_batch.py::test_skipped"]["outcome"] == "blocked"
    assert results["tests/test_skip_batch.py::test_skipped"]["skipped"] == 1


def test_failing_selector_cannot_be_hidden_by_another_passing_selector(tmp_path):
    import hunter_ci_impact as impact

    (tmp_path / "tests").mkdir()
    (tmp_path / "tests/test_fail_batch.py").write_text("def test_ok(): pass\ndef test_failing(): assert False\n")
    _init_obligation_repo(tmp_path)
    record, code = impact.execute_obligations(
        tmp_path,
        (
            {
                "id": "PO-FAIL",
                "selectors": (
                    "tests/test_fail_batch.py::test_ok",
                    "tests/test_fail_batch.py::test_failing",
                ),
            },
        ),
    )
    assert code == 2
    results = {item["selector"]: item for item in record["test_inputs"]}
    assert results["tests/test_fail_batch.py::test_ok"]["outcome"] == "executed"
    assert results["tests/test_fail_batch.py::test_failing"]["outcome"] == "blocked"
    assert results["tests/test_fail_batch.py::test_failing"]["failures"] == 1
    assert "test_failing" in record["error"]


def test_parameterized_case_cannot_satisfy_an_unrequested_parameter(tmp_path):
    import hunter_ci_impact as impact

    (tmp_path / "tests").mkdir()
    (tmp_path / "tests/test_param_batch.py").write_text(
        "import pytest\n\n@pytest.mark.parametrize('value', [1])\ndef test_param(value):\n    assert value == 1\n"
    )
    _init_obligation_repo(tmp_path)
    record, code = impact.execute_obligations(
        tmp_path,
        ({"id": "PO-PARAM", "selectors": ("tests/test_param_batch.py::test_param[2]",)},),
    )
    assert code == 2
    result = record["test_inputs"][0]
    assert result["outcome"] == "blocked"
    assert "did not execute" in result["error"]


def test_uncollected_selector_fails_closed_in_a_batch(tmp_path):
    import hunter_ci_impact as impact

    (tmp_path / "tests").mkdir()
    (tmp_path / "tests/test_present.py").write_text("def test_present(): pass\n")
    _init_obligation_repo(tmp_path)
    record, code = impact.execute_obligations(
        tmp_path,
        ({"id": "PO-ABSENT", "selectors": ("tests/test_present.py::test_absent",)},),
    )
    assert code == 2
    assert "did not execute" in record["test_inputs"][0]["error"]


def test_evidence_digest_is_stable_across_timing_differences():
    """Wall-clock observations never change the digest of identical evidence."""
    import hunter_ci_impact as impact

    base = {
        "schema": "x",
        "selectors": ["tests/test_a.py::test_a"],
        "execution": {
            "invocations": 1,
            "required_selectors": 1,
            "batches": [{"selector_file": "tests/test_a.py", "tests": 1, "duration_seconds": 1.25}],
            "duration_seconds": 1.25,
        },
    }
    slower = {
        **base,
        "execution": {
            "invocations": 1,
            "required_selectors": 1,
            "batches": [{"selector_file": "tests/test_a.py", "tests": 1, "duration_seconds": 9.75}],
            "duration_seconds": 9.75,
        },
    }
    assert impact.evidence_digest(base) == impact.evidence_digest(slower)

    changed = {**base, "execution": {**base["execution"], "invocations": 2}}
    assert impact.evidence_digest(base) != impact.evidence_digest(changed)


@pytest.mark.parametrize(
    ("outcomes", "selector"),
    [
        ([{"module": "tests.test_x", "name": "test_case", "status": "passed"}], "tests/test_x.py::test_case"),
        ([{"module": "tests.test_x", "name": "test_case", "status": "failed"}], "tests/test_x.py::test_case"),
        ([{"module": "tests.test_x", "name": "test_case", "status": "skipped"}], "tests/test_x.py::test_case"),
        ([{"module": "tests.test_x", "name": "test_other", "status": "passed"}], "tests/test_x.py::test_case"),
    ],
    ids=("passed", "failed", "skipped", "uncollected"),
)
def test_per_selector_verdict_agrees_with_the_whole_run_decision(outcomes, selector) -> None:
    """Batch attribution must not become a second, weaker acceptance rule.

    For every single-selector outcome the two canonical decisions -- the
    whole-run :func:`junit_success` and the per-selector
    :func:`junit_selector_verdict` -- must reach the same verdict.
    """
    import hunter_ci_impact as impact

    counts = {
        "tests": len(outcomes),
        "failures": sum(1 for item in outcomes if item["status"] == "failed"),
        "errors": sum(1 for item in outcomes if item["status"] == "error"),
        "skipped": sum(1 for item in outcomes if item["status"] == "skipped"),
        "cases": [f"{item['module']}::{item['name']}" for item in outcomes],
    }
    whole_run_ok, _reason = impact.junit_success(counts, selectors=(selector,), returncode=0)
    per_selector_ok, _reason, _attribution = impact.junit_selector_verdict(selector, outcomes)
    assert per_selector_ok == whole_run_ok


def test_a_teardown_failure_without_a_case_failure_blocks_every_selector(tmp_path):
    """An unattributable pytest failure must not leave any selector green."""
    import hunter_ci_impact as impact

    (tmp_path / "tests").mkdir()
    (tmp_path / "tests/test_teardown_batch.py").write_text(
        "import pytest\n\n"
        "@pytest.fixture\n"
        "def broken():\n"
        "    yield\n"
        "    raise RuntimeError('teardown')\n\n"
        "def test_ok(broken):\n"
        "    pass\n"
    )
    _init_obligation_repo(tmp_path)
    record, code = impact.execute_obligations(
        tmp_path,
        ({"id": "PO-TEARDOWN", "selectors": ("tests/test_teardown_batch.py::test_ok",)},),
    )
    assert code == 2
    assert record["test_inputs"][0]["outcome"] == "blocked"
    assert "errors=1" in record["test_inputs"][0]["error"]


def test_an_exit_code_with_no_attributable_failure_blocks_the_batch(tmp_path):
    """pytest failing outside a test case (here: session finish) still fails closed."""
    import hunter_ci_impact as impact

    (tmp_path / "tests").mkdir()
    (tmp_path / "tests/test_session_batch.py").write_text("def test_ok(): pass\n")
    (tmp_path / "conftest.py").write_text(
        "def pytest_sessionfinish(session, exitstatus):\n    raise RuntimeError('boom')\n"
    )
    _init_obligation_repo(tmp_path)
    record, code = impact.execute_obligations(
        tmp_path,
        ({"id": "PO-SESSION", "selectors": ("tests/test_session_batch.py::test_ok",)},),
    )
    assert code == 2
    result = record["test_inputs"][0]
    assert result["outcome"] == "blocked"
    assert "attributable" in result["error"]


def test_dpm_retains_inner_assertion_line_without_raw_test_output(tmp_path):
    import json

    import hunter_ci_impact as impact

    source = "tests/test_nested_batch.py"
    (tmp_path / "tests").mkdir()
    (tmp_path / source).write_text(
        "def test_inner_failure():\n"
        "    assert False, 'synthetic-sensitive-assertion-text'\n\n"
        "def test_sibling():\n"
        "    print('synthetic-sensitive-stdout')\n"
    )
    _init_obligation_repo(tmp_path)
    selectors = tuple(f"{source}::{name}" for name in ("test_inner_failure", "test_sibling"))
    record, code = impact.execute_obligations(tmp_path, ({"id": "PO-INNER-ASSERTION", "selectors": selectors},))

    assert code == 2
    failed, sibling = record["test_inputs"]
    assert failed["outcome"] == "blocked"
    assert failed["failure_line"] == 2
    assert "line 2" in record["error"]
    assert sibling["outcome"] == "executed" and "failure_line" not in sibling
    wire = json.dumps(record)
    assert "synthetic-sensitive-assertion-text" not in wire
    assert "synthetic-sensitive-stdout" not in wire


@pytest.mark.parametrize(
    "trace",
    [
        "/private/tests/test_example.py:13: AssertionError",
        "tests/test_other.py:13: AssertionError",
        "tests/test_example.py:13: AssertionError: private payload",
        "tests/test_example.py:9999999: AssertionError",
        "tests/test_example.py:13: AssertionError\ntests/test_example.py:14: AssertionError",
    ],
)
def test_dpm_failure_location_omits_foreign_or_ambiguous_details(trace):
    import xml.etree.ElementTree as ET

    import hunter_ci_impact as impact

    failure = ET.Element("failure", {"message": "tests/test_example.py:15: AssertionError"})
    failure.text = trace
    assert impact._junit_failure_line(failure, "tests/test_example.py") is None


def test_dpm_junit_reader_without_file_context_preserves_previous_contract(tmp_path):
    import hunter_ci_impact as impact

    report = tmp_path / "report.xml"
    report.write_text(
        '<testsuite tests="1" failures="1">'
        '<testcase classname="tests.test_example" name="test_inner">'
        "<failure>tests/test_example.py:13: AssertionError</failure>"
        "</testcase></testsuite>"
    )
    counts = impact._junit_counts(report)
    assert counts["outcomes"] == [{"module": "tests.test_example", "name": "test_inner", "status": "failed"}]
    assert impact._junit_counts(report, "tests/test_example.py")["outcomes"][0]["failure_line"] == 13


def test_structural_selection_follows_nested_import_and_fixture_dependencies(tmp_path):
    import hunter_ci_impact as impact

    files = {
        "scripts/producer.py": "VALUE = 1\n",
        "scripts/consumer.py": "from scripts.producer import VALUE\n",
        "tests/conftest.py": "from scripts.consumer import VALUE\n",
        "tests/test_other.py": "def test_other(): pass\n",
        "tests/test_nested.py": "from scripts.consumer import VALUE\nfrom test_helper import fixture_value\ndef test_nested(): pass\n",
        "tests/test_helper.py": "fixture_value = 1\n",
        "tests/other/test_helper.py": "fixture_value = 2\n",
        "docs/fixture.json": "{}",
    }
    for name, content in files.items():
        p = tmp_path / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content)
    result = impact.select_tests(
        ["scripts/producer.py"],
        {"tests/test_other.py", "tests/test_nested.py"},
        root=tmp_path,
        tracked_paths=tuple(files),
    )
    assert set(result[1]) == {"tests/test_other.py", "tests/test_nested.py"}
    # The native pytest prepend import binds the same-directory helper,
    # not an identical basename in an unrelated test directory.
    result = impact.select_tests(
        ["tests/test_helper.py"],
        {"tests/test_other.py", "tests/test_nested.py"},
        root=tmp_path,
        tracked_paths=tuple(files),
    )
    assert set(result[1]) == {"tests/test_nested.py"}
    result = impact.select_tests(
        ["tests/other/test_helper.py"],
        {"tests/test_other.py", "tests/test_nested.py"},
        root=tmp_path,
        tracked_paths=tuple(files),
    )
    assert not result[1]


def test_overlapping_parameter_selectors_do_not_execute_same_case_twice(tmp_path):
    import hunter_ci_impact as impact

    (tmp_path / "tests").mkdir()
    file = tmp_path / "tests/test_param.py"
    file.write_text(
        "import pytest\nfrom pathlib import Path\n"
        "@pytest.mark.parametrize('value', [1, 2])\n"
        "def test_param(value):\n"
        "    with Path('case-log.txt').open('a') as f: f.write(str(value)+'\\n')\n"
    )
    parent = "tests/test_param.py::test_param"
    child = parent + "[1]"
    results, _batch = impact._execute_selector_batch(tmp_path, (parent, child), impact.preventive_environment())
    assert all(result["outcome"] == "executed" for result in results)
    assert sorted((tmp_path / "case-log.txt").read_text().splitlines()) == ["1", "2"]


def test_nested_preventive_environment_does_not_inherit_early_suite_plugin(monkeypatch):
    import hunter_ci_impact as impact

    monkeypatch.setenv("PYTEST_PLUGINS", "hunter_early_order_parent")
    monkeypatch.setenv("HUNTER_EARLY_TEST_PATHS", '["tests/test_parent.py"]')
    monkeypatch.setenv("PYTEST_ADDOPTS", "-n auto --dist loadfile --no-loadscope-reorder")
    for mode in ("macos", "linux"):
        monkeypatch.setenv("RUNNER_OS", mode)
        env = impact.preventive_environment()
        assert "PYTEST_PLUGINS" not in env
        assert "HUNTER_EARLY_TEST_PATHS" not in env
        assert "PYTEST_ADDOPTS" not in env
        assert env["RUNNER_OS"] == mode


def test_532_preventive_shell_directory_context_is_canonical(tmp_path, monkeypatch):
    """Prior caller directory is shell transport, not a local test contract."""
    import os

    import hunter_ci_impact as impact

    monkeypatch.chdir(tmp_path)
    for previous in ("/", str(tmp_path.parent)):
        monkeypatch.setenv("OLDPWD", previous)
        env = impact.preventive_environment()
        assert env["OLDPWD"] == str(tmp_path.resolve())
        assert os.environ["OLDPWD"] == previous


def test_dependency_closure_real_852_consumers_without_manual_mapping():
    from pathlib import Path

    import hunter_ci_impact as impact

    root = Path(impact.ROOT)
    available = {path.relative_to(root).as_posix() for path in (root / "tests").rglob("test_*.py")}
    obligations, error = impact.load_obligations(root)
    assert not error
    (writer_consumer,) = {
        selector.split("::", 1)[0]
        for item in obligations
        for selector in item.get("consumer_selectors", ())
        if selector.endswith("::test_propose_records_canonicalized_commits_under_the_bound_writer_identity")
    }
    for path, expected in (
        (
            "scripts/hunter_preflight_reuse_decision.py",
            {"tests/test_hma1_trusted_gate.py", "tests/test_connector_write_ingress.py"},
        ),
        ("scripts/hunter_ci_impact.py", {writer_consumer}),
    ):
        _full, selected, _reason = impact.select_tests([path], available, root=root)
        assert expected <= set(selected), (path, expected - set(selected))
        from hunter.evidence_intelligence.engineering_context_authority import dependency_impact, related_test_nodes

        closure = dependency_impact(root, (path,))
        nodes, _unknown = related_test_nodes(root, (path,), closure)
        obligations, error = impact.load_obligations(root)
        assert not error
        # Remove explicit path registration from this selection input. The
        # historical consumer must still be found through the graph.
        derived = impact.applicable_obligations(
            tuple({**entry, "changed_paths": []} for entry in obligations),
            (path,),
            affected_paths=closure.affected_paths,
        )
        registered = {
            selector for entry in derived for selector in (*entry["selectors"], *entry.get("consumer_selectors", ()))
        }
        assert expected <= {node.split("::", 1)[0] for node in (*nodes, *registered)}
        if path.endswith("hunter_ci_impact.py"):
            assert any(
                "::test_propose_records_canonicalized_commits_under_the_bound_writer_identity" in node
                for node in registered
            )


def test_dependency_closure_cycle_paths_and_unknown_fail_closed(tmp_path):
    from hunter.evidence_intelligence.engineering_context_authority import dependency_impact

    files = {
        "scripts/a.py": "from scripts import b\nDATA = 'fixtures/sample.json'\n",
        "scripts/b.py": "from scripts import a\n",
        "tests/test_contract.py": "from scripts import b\n",
        "fixtures/sample.json": "{}",
        "scripts/dynamic.py": "import importlib\ndef load(name): return importlib.import_module(name)\n",
    }
    for name, content in files.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
    closure = dependency_impact(tmp_path, ("fixtures/sample.json",), tracked_paths=tuple(files))
    assert set(closure.affected_paths) == {
        "scripts/a.py",
        "scripts/b.py",
        "tests/test_contract.py",
        "fixtures/sample.json",
    }
    assert not closure.full_required
    assert dependency_impact(tmp_path, ("scripts/deleted.py",), tracked_paths=tuple(files)).full_required
    ambiguous = dependency_impact(tmp_path, ("scripts/dynamic.py",), tracked_paths=tuple(files))
    assert ambiguous.full_required


def test_early_nodes_do_not_propagate_module_alias_to_unrelated_functions(tmp_path):
    from hunter.evidence_intelligence.engineering_context_authority import dependency_impact, related_test_nodes

    files = {
        "scripts/producer.py": "def changed(): return 1\ndef unchanged(): return 2\n",
        "scripts/consumer.py": "import scripts.producer as producer\ndef run(): return producer.changed()\n",
        "tests/test_direct.py": (
            "import scripts.producer as producer\n"
            "def helper(): return producer.changed()\n"
            "def test_changed(): assert helper() == 1\n"
            "def test_unchanged(): assert producer.unchanged() == 2\n"
        ),
        "tests/test_indirect.py": (
            "import scripts.consumer as consumer\n"
            "def test_consumer(): assert consumer.run() == 1\n"
            "def test_unrelated(): assert True\n"
        ),
    }
    for name, content in files.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
    impact = dependency_impact(tmp_path, ("scripts/producer.py",), tracked_paths=tuple(files))
    nodes, unknown = related_test_nodes(
        tmp_path,
        ("scripts/producer.py",),
        impact,
        changed_symbols={"scripts/producer.py": frozenset({"changed"})},
    )
    assert nodes == ("tests/test_direct.py::test_changed",)
    assert "tests/test_indirect.py" in unknown  # Full hosted + registered consumer, not module-wide early execution.
    import hunter_ci_impact as ci

    obligation = {
        "id": "consumer",
        "changed_paths": ["scripts/consumer.py"],
        "selectors": (),
        "consumer_selectors": ("tests/test_indirect.py::test_consumer",),
    }
    direct = ci.applicable_obligations((obligation,), ("scripts/producer.py",))
    derived = ci.applicable_obligations((obligation,), ("scripts/producer.py",), affected_paths=impact.affected_paths)
    assert not direct
    assert derived[0]["consumer_selectors"] == obligation["consumer_selectors"]


def test_primary_executor_never_recurses_into_consumer_contracts(tmp_path):
    import hunter_ci_impact as impact

    (tmp_path / "tests").mkdir()
    (tmp_path / "tests/test_contract.py").write_text(
        "def test_primary(): assert True\ndef test_consumer(): assert False\n"
    )
    primary = "tests/test_contract.py::test_primary"
    consumer = "tests/test_contract.py::test_consumer"
    import subprocess

    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=t@example.com",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-qm",
            "fixture",
        ],
        cwd=tmp_path,
        check=True,
    )
    obligations = ({"id": "test-contract", "selectors": (primary,), "consumer_selectors": (consumer,)},)
    nested, nested_code = impact.execute_obligations(tmp_path, obligations, include_consumers=False)
    assert nested_code == 0 and nested["selectors"] == [primary]
    outer, outer_code = impact.execute_obligations(tmp_path, obligations)
    assert outer_code == 2 and set(outer["selectors"]) == {primary, consumer}
    assert outer["execution"]["invocations"] == 1


def test_registry_invariant_text_delta_reselects_budget_contract(tmp_path) -> None:
    """A pure rule-content edit cannot evade the committed capacity witness."""
    import json
    import subprocess

    import hunter_ci_impact as impact

    def git(*args: str) -> str:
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
    selector = "tests/test_contract.py::test_capacity"
    registry = {
        "families": [
            {
                "id": "DFF-TEST",
                "invariant": "original invariant",
                "applicability": {"changed_paths": ["docs/DEFECT_REGISTRY.json"]},
                "regression_evidence": [selector],
            }
        ],
        "preventive_obligations": [
            {
                "id": "PO-TEST",
                "finding_ids": ["fixture"],
                "families": ["DFF-TEST"],
                "changed_paths": ["docs/DEFECT_REGISTRY.json"],
                "selectors": [selector],
            }
        ],
    }
    path = tmp_path / "docs/DEFECT_REGISTRY.json"
    path.write_text(json.dumps(registry), encoding="utf-8")
    git("init", "-q")
    git("add", ".")
    git("commit", "-qm", "base")
    base = git("rev-parse", "HEAD")
    families = registry["families"]
    assert isinstance(families, list) and isinstance(families[0], dict)
    families[0]["invariant"] = "original invariant " + "additional required content " * 100
    path.write_text(json.dumps(registry), encoding="utf-8")
    git("add", ".")
    git("commit", "-qm", "invariant-only growth")
    head = git("rev-parse", "HEAD")
    selected = impact.registry_contract_obligations(tmp_path, base, head)
    assert len(selected) == 1
    assert selected[0]["selectors"] == (selector,)


def test_532_shadow_impact_uses_exact_lineage_and_shared_dependency_closure(tmp_path):
    import subprocess

    import hunter_ci_impact as impact

    def git(*args):
        return subprocess.check_output(("git", *args), cwd=tmp_path, text=True).strip()

    git("init", "-q")
    git("config", "user.name", "Shadow fixture")
    git("config", "user.email", "fixture@example.invalid")
    git("config", "commit.gpgsign", "false")
    (tmp_path / "scripts").mkdir()
    (tmp_path / "tests").mkdir()
    (tmp_path / "scripts" / "helper.py").write_text("def answer(): return 1\n")
    (tmp_path / "scripts" / "consumer.py").write_text("from helper import answer\n")
    (tmp_path / "tests" / "test_consumer.py").write_text(
        "from consumer import answer\ndef test_answer(): assert answer()\n"
    )
    (tmp_path / "tests" / "test_other.py").write_text("def test_other(): assert True\n")
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "DEFECT_REGISTRY.json").write_text('{"families": [], "preventive_obligations": []}')
    git("add", ".")
    git("commit", "-qm", "base")
    old = git("rev-parse", "HEAD")
    (tmp_path / "scripts" / "helper.py").write_text("def answer(): return 2\n")
    git("add", ".")
    git("commit", "-qm", "candidate")
    head = git("rev-parse", "HEAD")
    result = impact.incremental_shadow_impact(tmp_path, old, old, head)
    assert result["linear"] is True
    assert "tests/test_consumer.py" in result["affected_paths"]
    assert "tests/test_other.py" not in result["affected_paths"]
    assert result["changed_paths"] == ["scripts/helper.py"]
    assert impact.incremental_shadow_impact(tmp_path, old, head, old)["full_required"] is True
    (tmp_path / "scripts" / "helper.py").write_text("def answer(): return 3\n")
    assert impact.incremental_shadow_impact(tmp_path, old, old, head)["full_required"] is True


def test_532_shadow_complete_input_digest_is_real_git_bound_and_refuses_dynamic_units(tmp_path):
    import subprocess

    import hunter_ci_impact as impact

    def git(*args):
        return subprocess.check_output(("git", *args), cwd=tmp_path, text=True).strip()

    git("init", "-q")
    git("config", "user.name", "fixture")
    git("config", "user.email", "fixture@example.invalid")
    git("config", "commit.gpgsign", "false")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests/test_green.py").write_text("def test_green():\n    assert 2 + 2 == 4\n")
    (tmp_path / "tests/test_other.py").write_text("def test_other():\n    assert 1 == 1\n")
    (tmp_path / "tests/test_dynamic.py").write_text("import time\ndef test_dynamic():\n    assert time.time() > 0\n")
    git("add", ".")
    git("commit", "-qm", "base")
    old = git("rev-parse", "HEAD")
    (tmp_path / "tests/test_other.py").write_text("def test_other():\n    assert 2 == 2\n")
    git("add", ".")
    git("commit", "-qm", "candidate")
    head = git("rev-parse", "HEAD")
    results = impact.incremental_shadow_inputs(tmp_path, head, old)
    green = "tests/test_green.py::test_green"
    other = "tests/test_other.py::test_other"
    dynamic = "tests/test_dynamic.py::test_dynamic"
    assert results["current"][green] == results["previous"][green] and len(results["current"][green]) == 64
    assert results["current"][other] != results["previous"][other]
    assert dynamic not in results["current"]
    # Git status alone may miss assume-unchanged / same-HEAD source drift.
    green_path = tmp_path / "tests/test_green.py"
    git("update-index", "--assume-unchanged", "tests/test_green.py")
    green_path.write_text("def test_green():\n    assert 3 + 3 == 6\n")
    assert not git("status", "--porcelain")
    assert not impact.incremental_shadow_inputs(tmp_path, head, old)["current"]
    green_path.write_text("def test_green():\n    assert 2 + 2 == 4\n")
    git("update-index", "--no-assume-unchanged", "tests/test_green.py")

    (tmp_path / "tests/conftest.py").write_text("import os\n")
    git("add", ".")
    git("commit", "-qm", "unqualified fixture")
    latest = git("rev-parse", "HEAD")
    assert not impact.incremental_shadow_inputs(tmp_path, latest, head)["current"]


def test_532_shadow_tree_revision_is_closed_and_option_terminated(tmp_path, monkeypatch):
    import subprocess

    import hunter_ci_impact as impact

    original = subprocess.check_output

    def git(*args):
        return original(("git", *args), cwd=tmp_path, text=True).strip()

    git("init", "-q")
    git("config", "user.name", "fixture")
    git("config", "user.email", "fixture@example.invalid")
    git("config", "commit.gpgsign", "false")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests/test_green.py").write_text("def test_green():\n    assert 2 + 2 == 4\n")
    git("add", ".")
    git("commit", "-qm", "base")
    head = git("rev-parse", "HEAD")
    observed = []

    def spy(command, *args, **kwargs):
        if tuple(command[:2]) == ("git", "ls-tree"):
            observed.append(tuple(command))
        return original(command, *args, **kwargs)

    monkeypatch.setattr(impact.subprocess, "check_output", spy)
    result = impact.incremental_shadow_inputs(tmp_path, head, head)
    assert result["current"] == result["previous"] and len(result["current"]) == 1
    assert observed == [("git", "ls-tree", "-r", "-z", "--end-of-options", head)] * 2
    observed.clear()
    malicious = "--output=" + str(tmp_path / "unexpected")
    assert impact.incremental_shadow_inputs(tmp_path, malicious, head) == {"current": {}, "previous": {}}
    assert observed == []
    result = impact.incremental_shadow_inputs(tmp_path, head, malicious)
    assert result["current"] and not result["previous"]
    assert observed == [("git", "ls-tree", "-r", "-z", "--end-of-options", head)]
    assert not (tmp_path / "unexpected").exists()


def test_532_selector_reasons_record_real_paths_and_keep_selection(tmp_path):
    import hunter_ci_impact as ci

    from hunter.evidence_intelligence.engineering_context_authority import dependency_impact, related_test_nodes

    files = {
        "scripts/producer.py": "def changed(): return 1\n",
        "scripts/middle.py": "from scripts import producer\n",
        "tests/test_direct.py": (
            "from scripts import producer\ndef helper(): return producer.changed()\n"
            "def test_direct(): assert helper() == 1\n"
        ),
        "tests/test_indirect.py": "from scripts import middle\ndef test_indirect(): pass\n",
        "tests/test_other.py": "from scripts import producer\ndef test_other(): pass\n",
    }
    for name, content in files.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
    changed = ("scripts/producer.py",)
    direct = "tests/test_direct.py::test_direct"
    indirect = "tests/test_indirect.py::test_indirect"
    other = "tests/test_other.py::test_other"
    obligations = (
        {
            "id": "PO-1",
            "families": ["DFF-1"],
            "changed_paths": ["scripts/"],
            "selectors": (direct,),
            "consumer_selectors": (direct,),
        },
        {
            "id": "PO-2",
            "families": ["DFF-2"],
            "changed_paths": ["other.py"],
            "selectors": (),
            "consumer_selectors": (indirect, other),
        },
    )
    trace = ci.SelectionTrace("a" * 40, "b" * 40, started=0, clock=lambda: 10.0)
    closure = dependency_impact(tmp_path, changed, tracked_paths=tuple(files), observer=trace)
    expected = dependency_impact(tmp_path, changed, tracked_paths=tuple(files))
    assert closure == expected
    selected = ci.applicable_obligations(obligations, changed, affected_paths=closure.affected_paths, trace=trace)
    assert selected == ci.applicable_obligations(obligations, changed, affected_paths=closure.affected_paths)
    nodes, unknown = related_test_nodes(tmp_path, changed, closure, observer=trace)
    assert (nodes, unknown) == related_test_nodes(tmp_path, changed, closure)
    # A direct edit to a test declaration does not make an unrelated test
    # body in the same file a local requirement. Unknown/global changes do.
    path = tmp_path / "tests/test_direct.py"
    path.write_text(files["tests/test_direct.py"] + "def test_sibling(): pass\n")
    _init_obligation_repo(tmp_path)
    old = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=tmp_path, text=True).strip()
    path.write_text(path.read_text().replace("assert helper() == 1", "assert helper() != 0"))
    subprocess.run(["git", "add", "tests/test_direct.py"], cwd=tmp_path, check=True)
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
            "test body",
        ],
        cwd=tmp_path,
        check=True,
    )
    new = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=tmp_path, text=True).strip()
    test_file = "tests/test_direct.py"
    delta = ci.changed_python_symbols(tmp_path, old, new, (test_file,))
    assert delta[test_file] == frozenset({"test_direct"})
    scoped = dependency_impact(tmp_path, (test_file,))
    focused, _ = related_test_nodes(tmp_path, (test_file,), scoped, changed_symbols=delta)
    assert focused == (direct,)
    broad, _ = related_test_nodes(tmp_path, (test_file,), scoped, changed_symbols={test_file: None})
    assert set(broad) == {direct, test_file + "::test_sibling"}
    trace.unknown_paths = frozenset({"scripts/middle.py"})
    record = {"content_identity": "tree", "selectors": [direct, indirect, other], "outcome": "passed"}
    trace.attach(record, nodes)
    receipt = record["selection_reasons"]
    assert receipt["state"] == "complete"
    assert receipt["base"] == "a" * 40 and receipt["head"] == "b" * 40
    rows = {row["selector"]: row["causes"] for row in _compact_test_rows(record)}
    assert len(rows) == 3
    assert {cause["match"] for cause in rows[direct]} >= {"declared_path", "focused_symbol"}
    assert {cause["role"] for cause in rows[direct] if cause["match"] == "declared_path"} == {"primary", "consumer"}
    cause = next(c for c in rows[indirect] if c["match"] == "closure")
    assert cause["chain"] == ["scripts/producer.py", "scripts/middle.py", "tests/test_indirect.py"]
    assert cause["families"] == ["DFF-2"] and cause["obligation"] == "PO-2"
    assert cause["risk"] == "unknown"
    assert cause["risk_flags"] == ["unresolved_dependency"]
    other_cause = next(c for c in rows[other] if c["match"] == "closure")
    assert other_cause["chain"] == ["scripts/producer.py", "tests/test_other.py"]
    assert other_cause["risk_flags"] == []
    focus = next(c for c in rows[direct] if c["match"] == "focused_symbol")
    assert "helper" in focus["symbols"]
    assert focus["diff_path"] == "scripts/producer.py"


def test_532_selector_reason_budget_and_digest_do_not_change_verdict():
    import hunter_ci_impact as ci

    class Clock:
        value = 10.0

        def __call__(self):
            return self.value

    clock = Clock()
    trace = ci.SelectionTrace("a" * 40, "b" * 40, started=0, clock=clock, byte_limit=1500)
    selector = "tests/test_x.py::test_x"
    # Large escaped input cannot escape the actual UTF-8/JSON cap.
    trace.event("seed", "tests/test_x.py", "scripts/" + '"' * 5000)
    trace.event("focused", selector, "test_x")
    record = {"content_identity": "tree", "selectors": [selector], "outcome": "blocked", "exit_code": 2}
    trace.attach(record, ())
    reasons = record["selection_reasons"]
    assert reasons["state"] == "incomplete"
    assert len(ci._canonical(reasons).encode()) <= 1500
    assert record["outcome"] == "blocked" and record["exit_code"] == 2
    digest = ci.evidence_digest(record)
    reasons["overhead_seconds"] = 0.123
    assert ci.evidence_digest(record) == digest
    reasons["state"] = "complete"
    assert ci.evidence_digest(record) != digest

    timed = ci.SelectionTrace("a" * 40, "b" * 40, started=10.0, clock=clock)
    timed.event("seed", "a", "a")
    timed.attach(record, ())
    assert record["selection_reasons"]["state"] == "incomplete"


def test_532_selector_reasons_registry_delta_old_and_new(tmp_path):
    import json
    import subprocess

    import hunter_ci_impact as ci

    def git(*args):
        return subprocess.check_output(
            (
                "git",
                "-c",
                "user.name=Fixture",
                "-c",
                "user.email=fixture@example.invalid",
                "-c",
                "commit.gpgsign=false",
                *args,
            ),
            cwd=tmp_path,
            text=True,
        ).strip()

    (tmp_path / "docs").mkdir()
    old_selector = "tests/test_contract.py::test_old"
    new_selector = "tests/test_contract.py::test_new"
    registry = {
        "families": [
            {
                "id": "DFF-TEST",
                "applicability": {"changed_paths": ["old.py"]},
                "regression_evidence": [old_selector, new_selector],
            }
        ],
        "preventive_obligations": [
            {
                "id": "PO-TEST",
                "finding_ids": ["finding"],
                "families": ["DFF-TEST"],
                "changed_paths": ["old.py"],
                "selectors": [old_selector],
                "consumer_selectors": [],
            }
        ],
    }
    path = tmp_path / "docs/DEFECT_REGISTRY.json"
    path.write_text(json.dumps(registry))
    git("init", "-q")
    git("add", ".")
    git("commit", "-qm", "base")
    base = git("rev-parse", "HEAD")
    registry["preventive_obligations"][0]["selectors"] = [new_selector]
    path.write_text(json.dumps(registry))
    git("add", ".")
    git("commit", "-qm", "delta")
    head = git("rev-parse", "HEAD")
    trace = ci.SelectionTrace(base, head, started=0, clock=lambda: 10.0)
    obligations = ci.registry_contract_obligations(tmp_path, base, head, trace=trace)
    assert set(obligations[0]["selectors"]) == {old_selector, new_selector}
    record = {
        "content_identity": ci.receipts.content_identity(tmp_path),
        "selectors": list(obligations[0]["selectors"]),
    }
    trace.attach(record, (), workspace=tmp_path)
    reasons = record["selection_reasons"]
    assert reasons["binding"] == "exact_head_tree" and reasons["state"] == "complete"
    import hashlib

    assert reasons["registry_sha256"] == {
        "base": hashlib.sha256(
            subprocess.check_output(("git", "show", f"{base}:docs/DEFECT_REGISTRY.json"), cwd=tmp_path)
        ).hexdigest(),
        "head": hashlib.sha256(
            subprocess.check_output(("git", "show", f"{head}:docs/DEFECT_REGISTRY.json"), cwd=tmp_path)
        ).hexdigest(),
    }
    causes = {row["selector"]: row["causes"] for row in _compact_test_rows(record)}
    assert causes[old_selector][0]["match"] == "registry_previous"
    assert causes[new_selector][0]["match"] == "registry_current"
    wrong = ci.SelectionTrace(base, base, started=0, clock=lambda: 10.0)
    wrong.register(obligations[0], "registry_previous", "docs/DEFECT_REGISTRY.json")
    wrong.attach(record, (), workspace=tmp_path)
    assert record["selection_reasons"]["state"] == "incomplete"
    assert record["selection_reasons"]["binding"] == "mismatch"


def test_532_selector_reasons_preserve_one_real_batch_and_failure(tmp_path):
    import subprocess

    import hunter_ci_impact as ci

    (tmp_path / "tests").mkdir()
    (tmp_path / "tests/test_contract.py").write_text(
        "import pytest\ndef test_ok(): pass\ndef test_bad(): assert False\n"
        "@pytest.mark.skip(reason='fixture')\ndef test_skip(): pass\n"
    )

    def git(*args):
        return subprocess.check_output(
            (
                "git",
                "-c",
                "user.name=Fixture",
                "-c",
                "user.email=fixture@example.invalid",
                "-c",
                "commit.gpgsign=false",
                *args,
            ),
            cwd=tmp_path,
            text=True,
        ).strip()

    git("init", "-q")
    git("add", ".")
    git("commit", "-qm", "base")
    head = git("rev-parse", "HEAD")
    selectors = tuple(f"tests/test_contract.py::{name}" for name in ("test_ok", "test_bad", "test_skip"))
    obligations = (
        {
            "id": "PO-TEST",
            "families": ["DFF-TEST"],
            "changed_paths": ["tests/"],
            "selectors": selectors,
            "consumer_selectors": (selectors[0],),
        },
    )
    trace = ci.SelectionTrace(head, head, started=0, clock=lambda: 10.0)
    selected = ci.applicable_obligations(obligations, ("tests/test_contract.py",), trace=trace)
    record, code = ci.execute_obligations(tmp_path, selected, trace=trace)
    assert code == 2 and record["outcome"] == "blocked"
    assert record["execution"]["invocations"] == 1
    assert record["execution"]["required_selectors"] == 3
    assert len(record["selection_reasons"]["rows"]) == 3
    assert record["selection_reasons"]["binding"] == "exact_head_tree"
    outcomes = {item["selector"]: item["outcome"] for item in record["test_inputs"]}
    assert outcomes == {selectors[0]: "executed", selectors[1]: "blocked", selectors[2]: "blocked"}


def test_532_selector_reasons_do_not_guess_ambiguous_source_or_veto(tmp_path):
    import hunter_ci_impact as ci

    from hunter.evidence_intelligence.engineering_context_authority import dependency_impact, related_test_nodes

    files = {
        "fixtures/a/data.json": "{}",
        "fixtures/b/data.json": "{}",
        "tests/test_data.py": "def test_data(): assert 'data.json'\n",
    }
    for name, content in files.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
    changed = ("fixtures/a/data.json", "fixtures/b/data.json", "tests/test_data.py")
    # Use the graph's real reached file, but omit the changed-test shortcut
    # when observing the node's literal dependency. Both basenames match.
    trace = ci.SelectionTrace("a" * 40, "b" * 40, started=0, clock=lambda: 10.0)
    closure = dependency_impact(tmp_path, changed, tracked_paths=tuple(files), observer=trace)
    nodes, unknown = related_test_nodes(tmp_path, changed[:2], closure, observer=trace)
    assert nodes == ("tests/test_data.py::test_data",)
    record = {"selectors": list(nodes), "content_identity": "tree"}
    trace.attach(record, nodes)
    reasons = record["selection_reasons"]
    assert reasons["state"] == "incomplete"
    assert reasons["cause_table"][reasons["rows"][0]["causes"][0]]["diff_path"] is None

    class BrokenObserver:
        def event(self, *_):
            raise RuntimeError("observation only")

        def capture(self, _):
            raise RuntimeError("observation only")

    broken = BrokenObserver()
    assert dependency_impact(tmp_path, changed, tracked_paths=tuple(files), observer=broken) == closure
    assert related_test_nodes(tmp_path, changed[:2], closure, observer=broken) == (nodes, unknown)


def test_532_selector_reason_time_budget_stops_optional_work():
    import hunter_ci_impact as ci

    class Clock:
        value = 10.0

        def __call__(self):
            return self.value

    clock = Clock()
    trace = ci.SelectionTrace("a" * 40, "b" * 40, started=0.0, clock=clock)
    calls = []

    def costly():
        calls.append("once")
        clock.value += 0.3  # >2% of the ten-second natural interval

    trace.capture(costly)
    trace.capture(costly)
    assert calls == ["once"]
    record = {"selectors": ["test_x.py::test_x"], "outcome": "passed"}
    trace.attach(record, ())
    reasons = record["selection_reasons"]
    assert reasons["state"] == "incomplete" and reasons["reason"] == "time_budget"
    assert reasons["overhead_seconds"] >= 0.3
    assert reasons["rows"] == [] and record["outcome"] == "passed"


def test_532_selector_reasons_explicit_missing_selector_is_never_proof(tmp_path):
    import subprocess

    import hunter_ci_impact as ci

    def git(*args):
        return subprocess.check_output(
            (
                "git",
                "-c",
                "user.name=Fixture",
                "-c",
                "user.email=fixture@example.invalid",
                "-c",
                "commit.gpgsign=false",
                *args,
            ),
            cwd=tmp_path,
            text=True,
        ).strip()

    (tmp_path / "README").write_text("fixture")
    git("init", "-q")
    git("add", ".")
    git("commit", "-qm", "base")
    selector = "tests/test_missing.py::test_missing"
    record, code = ci.execute_obligations(
        tmp_path,
        ({"id": "PO-TEST", "families": ["DFF-TEST"], "selectors": (selector,)},),
        include_consumers=False,
    )
    assert code == 2 and record["execution"]["invocations"] == 0
    assert record["selection_reasons"]["state"] == "incomplete"
    assert record["selection_reasons"]["base"] is None
    assert record["selection_reasons"]["head"] is None


def test_532_selector_reasons_actual_json_byte_cap():
    import hunter_ci_impact as ci

    trace = ci.SelectionTrace("a" * 40, "b" * 40, started=0, clock=lambda: 10.0, byte_limit=1500)
    selector = "tests/test_x.py::test_x"
    path = "docs/" + '"' * 700
    trace.register({"id": "PO-1", "families": ["DFF-1"], "selectors": [selector]}, "declared_path", path, path)
    assert not trace.stopped  # intermediate raw data fits, escaped receipt does not
    record = {"selectors": [selector], "content_identity": "tree"}
    trace.attach(record, ())
    reasons = record["selection_reasons"]
    assert reasons["state"] == "incomplete" and reasons["reason"] == "byte_budget"
    assert reasons["recorded"] == 0
    assert len(ci._canonical(reasons).encode()) < 1500


def _decode_fixture_receipt(raw, **kwargs):
    import hashlib

    import hunter_ci_impact as ci

    return ci.decode_selection_reasons(
        raw, expected_receipt_sha256=hashlib.sha256(raw).hexdigest(), expected_budget_met=True, **kwargs
    )


def _compact_test_rows(record):
    import json

    import hunter_ci_impact as ci

    ext = record["selection_reasons"]
    receipt = ci._finalize_evidence(dict(record))
    return _decode_fixture_receipt(
        json.dumps(receipt).encode(),
        expected_digest=receipt["evidence_digest"],
        base=ext["base"],
        head=ext["head"],
        content_identity=record["content_identity"],
    )


def test_532_lossless_trace_shared_causes_fit_before_raw_cap(monkeypatch):
    import hunter_ci_impact as ci

    canonical = ci._reason_canonical
    encoded_causes = []

    def count_cause(value):
        if isinstance(value, dict) and value.get("obligation") == "PO-532":
            encoded_causes.append(value)
        return canonical(value)

    monkeypatch.setattr(ci, "_reason_canonical", count_cause)
    selectors = [f"tests/test_contract.py::test_case_{i:04}" for i in range(720)]
    trace = ci.SelectionTrace("a" * 40, "b" * 40, started=0, clock=lambda: 10.0, byte_limit=64000)
    path = "docs/" + "é" * 90
    obligation = {"id": "PO-532", "families": ["DFF-093"], "selectors": selectors}
    trace.register(obligation, "declared_path", path, path)
    record = {"selectors": selectors, "content_identity": "tree"}
    trace.attach(record, ())
    reasons = record["selection_reasons"]
    assert reasons["state"] == "complete", reasons
    assert reasons["recorded"] == reasons["required"] == 720
    assert reasons["schema"] == "hunter.selector-reasons/2"
    assert len(reasons["cause_table"]) == 1
    assert len(ci._canonical(reasons).encode()) < 64000
    # A single shared semantic cause is serialized once at capture and once
    # after its exact chain/risk fields are resolved, not per selector.
    assert len(encoded_causes) == 2


def test_532_lossless_codec_roundtrip_and_authenticated_tamper():
    import copy
    import json

    import hunter_ci_impact as ci

    a, b = "tests/test_contract.py::test_a", "tests/test_contract.py::test_b"
    trace = ci.SelectionTrace("a" * 40, "b" * 40, started=0, clock=lambda: 10.0)
    trace.register(
        {"id": "PO-1", "families": ["DFF-093"], "selectors": (a, b), "consumer_selectors": (a,)},
        "declared_path",
        "docs/é",
        "docs/",
    )
    record = {"selectors": [a, b], "content_identity": "tree"}
    trace.attach(record, ())
    receipt = ci._finalize_evidence(record)
    digest = receipt["evidence_digest"]
    rows = _decode_fixture_receipt(
        json.dumps(receipt).encode(), expected_digest=digest, base="a" * 40, head="b" * 40, content_identity="tree"
    )
    assert [row["selector"] for row in rows] == [a, b]
    assert [c["role"] for c in rows[0]["causes"]] == ["primary", "consumer"]
    assert rows[0]["causes"][0] == rows[1]["causes"][0]
    forged = copy.deepcopy(record)
    forged["selection_reasons"]["cause_table"][0]["diff_path"] = "elsewhere"
    ci._finalize_evidence(forged)
    with pytest.raises(ValueError):
        _decode_fixture_receipt(
            json.dumps(forged).encode(), expected_digest=digest, base="a" * 40, head="b" * 40, content_identity="tree"
        )


def test_532_lossless_decoder_rejects_malformed_authenticated_contract():
    import copy
    import json

    import hunter_ci_impact as ci

    a, b = "tests/test_contract.py::test_a", "tests/test_contract.py::test_b"
    trace = ci.SelectionTrace("a" * 40, "b" * 40, started=0, clock=lambda: 10.0)
    trace.register({"id": "PO-1", "families": ["DFF-093"], "selectors": (a, b)}, "declared_path", "docs/a", "docs/")
    record = {"selectors": [a, b], "content_identity": "tree"}
    trace.attach(record, ())

    def decode(payload):
        ci._finalize_evidence(payload)
        return _decode_fixture_receipt(
            json.dumps(payload).encode(),
            expected_digest=payload["evidence_digest"],
            base="a" * 40,
            head="b" * 40,
            content_identity="tree",
        )

    assert len(decode(record)) == 2
    for mutation in (
        lambda ext: ext["rows"][0]["causes"].__setitem__(0, True),
        lambda ext: ext["rows"][0]["causes"].__setitem__(0, -1),
        lambda ext: ext["rows"][0]["causes"].__setitem__(0, 100),
        lambda ext: ext["rows"][0]["selector"].__setitem__(0, "foreign"),
        lambda ext: ext["rows"][0]["selector"].__setitem__(1, True),
        lambda ext: ext["rows"][0]["selector"].__setitem__(1, 1),
        lambda ext: ext.update(required=3),
        lambda ext: ext.update(reference_count=3),
        lambda ext: ext.update(focused_only=[a]),
        lambda ext: ext["cause_table"][0].update(role="invented"),
        lambda ext: ext["cause_table"][0].update(families=[True]),
        lambda ext: ext["cause_table"][0].update(unknown_field="forged"),
        lambda ext: ext.update(registry_sha256={"base": "invalid"}),
    ):
        broken = copy.deepcopy(record)
        mutation(broken["selection_reasons"])
        with pytest.raises(ValueError):
            decode(broken)
    raw = json.dumps(record).encode()
    for malformed in (
        raw.replace(b'"selectors":', b'"selectors": [], "selectors":', 1),
        raw.replace(b'"required": 2', b'"required": -0', 1),
        raw.replace(b'"required": 2', b'"required": NaN', 1),
    ):
        assert malformed != raw
        with pytest.raises(ValueError):
            _decode_fixture_receipt(
                malformed,
                expected_digest=record["evidence_digest"],
                base="a" * 40,
                head="b" * 40,
                content_identity="tree",
            )


def test_532_lossless_legacy_roundtrip_preserves_existing_verdict():
    import json

    import hunter_ci_impact as ci

    selector = "tests/test_x.py::test_x"
    record = {
        "selectors": [selector],
        "content_identity": "tree",
        "outcome": "blocked",
        "selection_reasons": {
            "schema": "hunter.selector-reasons/1",
            "base": "a" * 40,
            "head": "b" * 40,
            "content_identity": "tree",
            "state": "complete",
            "reason": "",
            "required": 1,
            "recorded": 1,
            "rows": [{"selector": selector, "causes": [{"role": "primary", "chain": ["a"]}]}],
        },
    }
    ci._finalize_evidence(record)
    assert (
        _decode_fixture_receipt(
            json.dumps(record).encode(),
            expected_digest=record["evidence_digest"],
            base="a" * 40,
            head="b" * 40,
            content_identity="tree",
        )
        == record["selection_reasons"]["rows"]
    )
    assert record["outcome"] == "blocked"


def test_532_lossless_typed_canonical_identity():
    import hunter_ci_impact as ci

    values = [1, 1.0, -0.0, 0.0, None, {}, {"missing": None}, "é", "e\u0301"]
    assert len({ci._reason_canonical(value) for value in values}) == len(values)
    assert ci._reason_canonical({"b": 1, "a": 2}) == ci._reason_canonical({"a": 2, "b": 1})
    with pytest.raises(ValueError):
        ci._reason_canonical(float("inf"))


def test_532_lossless_focus_namespace_and_measured_emission(capsys):
    import json

    import hunter_ci_impact as ci

    a, b = "tests/test_contract.py::test_a", "tests/test_contract.py::test_b"
    trace = ci.SelectionTrace("a" * 40, "b" * 40, started=0, clock=lambda: 10.0)
    trace.register({"id": "PO-1", "families": ["DFF-093"], "selectors": (a,)}, "declared_path", "docs/a", "docs/")
    trace.event("focused_changed", b, "tests/test_contract.py")
    record = {"selectors": [a], "content_identity": "tree", "outcome": "passed"}
    trace.attach(record, (b,))
    assert record["selection_reasons"]["focused_only"] == [b]
    ci._finalize_evidence(record, trace=trace)
    ci._emit_preventive_record(record, 0, trace=trace)
    proof, cost = capsys.readouterr().out.splitlines()
    receipt = json.loads(proof.split("PASS: ", 1)[1])
    metric = json.loads(cost.split("] ", 1)[1])
    assert metric["evidence_digest"] == receipt["evidence_digest"]
    assert metric["coverage_claim"] == "selection_witness_only"
    rows = ci.decode_selection_reasons(
        proof.split("PASS: ", 1)[1].encode(),
        expected_receipt_sha256=metric["receipt_sha256"],
        expected_budget_met=metric["budget_met"],
        expected_digest=receipt["evidence_digest"],
        base="a" * 40,
        head="b" * 40,
        content_identity="tree",
    )
    assert [row["selector"] for row in rows] == [a, b]
    assert rows[1]["causes"][0]["role"] == "focused"


@pytest.mark.parametrize("hash_delay", [0.02, 0.25], ids=["normal", "time_budget"])
def test_532_receipt_seal_is_immutable_through_real_emitter(tmp_path, monkeypatch, capsys, hash_delay):
    """Use a real Git tree, actual pytest, actual hash, emitted JSON and decoder.

    Only monotonic elapsed time is controlled to reproduce both hash branches.
    """
    import copy
    import hashlib
    import json
    import subprocess
    from types import SimpleNamespace

    import hunter_ci_impact as ci

    (tmp_path / "tests").mkdir()
    (tmp_path / "tests/test_contract.py").write_text("def test_contract(): assert 1 + 1 == 2\n")
    _init_obligation_repo(tmp_path)
    head = subprocess.check_output(("git", "rev-parse", "HEAD"), cwd=tmp_path, text=True).strip()
    selector = "tests/test_contract.py::test_contract"

    clock = SimpleNamespace(value=10.0)
    monkeypatch.setattr(ci, "time", SimpleNamespace(monotonic=lambda: clock.value))
    trace = ci.SelectionTrace(head, head, started=0, clock=lambda: clock.value)
    obligation = {"id": "PO-532", "families": ["DFF-093"], "changed_paths": ["tests/"], "selectors": (selector,)}
    selected = ci.applicable_obligations((obligation,), ("tests/test_contract.py",), trace=trace)
    original_digest = ci.evidence_digest
    snapshots = []

    def measured_digest(payload):
        digest = original_digest(payload)
        snapshots.append((copy.deepcopy(payload), digest))
        clock.value += hash_delay
        return digest

    monkeypatch.setattr(ci, "evidence_digest", measured_digest)
    record, code = ci.execute_obligations(tmp_path, selected, trace=trace)
    assert code == 0 and record["execution"]["invocations"] == 1
    assert record["execution"]["executed_selectors"] == 1
    sealed, digest = snapshots[-1]
    assert record["evidence_digest"] == digest
    # Compare ALL fields, not just the timing-excluded semantic digest.
    assert {k: v for k, v in record.items() if k != "evidence_digest"} == sealed
    frozen = copy.deepcopy(record)
    ci._emit_preventive_record(record, code, trace=trace)
    assert record == frozen
    lines = capsys.readouterr().out.splitlines()
    raw = next(
        line.split("PASS: ", 1)[1].encode()
        for line in lines
        if line.startswith("[Hunter Preventive Obligations] PASS: ")
    )
    metric = json.loads(
        next(line.split("] ", 1)[1] for line in lines if line.startswith("[Hunter Selection Evidence Cost] "))
    )
    emitted = json.loads(raw)
    assert emitted["evidence_digest"] == original_digest({k: v for k, v in emitted.items() if k != "evidence_digest"})
    assert metric["evidence_digest"] == emitted["evidence_digest"]
    assert metric["receipt_sha256"] == hashlib.sha256(raw).hexdigest()
    assert metric["overhead_seconds_upper_bound"] == pytest.approx(hash_delay * len(snapshots))
    assert emitted["outcome"] == "passed"
    kwargs = {
        "expected_digest": emitted["evidence_digest"],
        "expected_receipt_sha256": metric["receipt_sha256"],
        "expected_budget_met": metric["budget_met"],
        "base": head,
        "head": head,
        "content_identity": emitted["content_identity"],
    }
    if hash_delay > 0.2:
        assert emitted["selection_reasons"]["state"] == "incomplete"
        assert emitted["selection_reasons"]["reason"] == "time_budget"
        assert metric["budget_met"] is False
        with pytest.raises(ValueError, match="incomplete"):
            ci.decode_selection_reasons(raw, **kwargs)
    else:
        assert metric["budget_met"] is True
        assert ci.decode_selection_reasons(raw, **kwargs)[0]["selector"] == selector
        with pytest.raises(ValueError, match="byte"):
            ci.decode_selection_reasons(raw, **{**kwargs, "expected_receipt_sha256": None})
        with pytest.raises(ValueError, match="budget"):
            ci.decode_selection_reasons(raw, **{**kwargs, "expected_budget_met": False})
        tampered = copy.deepcopy(emitted)
        tampered["selection_reasons"]["overhead_seconds"] = 0.123
        assert (
            original_digest({k: v for k, v in tampered.items() if k != "evidence_digest"}) == emitted["evidence_digest"]
        )
        with pytest.raises(ValueError, match="byte"):
            ci.decode_selection_reasons(json.dumps(tampered, sort_keys=True).encode(), **kwargs)


@pytest.mark.parametrize("delay_phase", ["encode", "write", "missing_trace"])
def test_532_receipt_emission_budget_cannot_be_claimed_after_overrun(monkeypatch, capsys, delay_phase):
    import builtins
    import copy
    import hashlib
    import json
    from types import SimpleNamespace

    import hunter_ci_impact as ci

    clock = SimpleNamespace(value=10.0)
    monkeypatch.setattr(ci, "time", SimpleNamespace(monotonic=lambda: clock.value))
    trace = ci.SelectionTrace("a" * 40, "b" * 40, started=0, clock=lambda: clock.value)
    selector = "tests/test_contract.py::test_a"
    trace.register(
        {"id": "PO-532", "families": ["DFF-093"], "selectors": (selector,)}, "declared_path", "docs/a", "docs/"
    )
    record = {"selectors": [selector], "content_identity": "tree", "outcome": "passed"}
    trace.attach(record, ())
    if delay_phase == "encode":
        original_dumps = json.dumps

        def delayed_dumps(value, *args, **kwargs):
            result = original_dumps(value, *args, **kwargs)
            if value is record:
                clock.value += 0.25
            return result

        monkeypatch.setattr(ci, "json", SimpleNamespace(dumps=delayed_dumps))
    record = ci._finalize_evidence(record, trace=trace)
    original = copy.deepcopy(record)
    if delay_phase == "write":

        def delayed_print(*args, **kwargs):
            builtins.print(*args, **kwargs)
            if args[0].startswith("[Hunter Preventive Obligations]"):
                clock.value += 0.25

        monkeypatch.setattr(ci, "print", delayed_print, raising=False)

    ci._emit_preventive_record(record, 0, trace=None if delay_phase == "missing_trace" else trace)
    assert record == original
    proof, cost = capsys.readouterr().out.splitlines()
    raw = proof.split("PASS: ", 1)[1].encode()
    receipt, metric = json.loads(raw), json.loads(cost.split("] ", 1)[1])
    assert receipt["outcome"] == "passed" and metric["receipt_sha256"] == hashlib.sha256(raw).hexdigest()
    assert metric["budget_met"] is False
    assert metric["observation_state"] == "incomplete"
    assert metric["overhead_seconds_upper_bound"] == (None if delay_phase == "missing_trace" else pytest.approx(0.25))
    assert receipt["selection_reasons"]["state"] == ("complete" if delay_phase == "write" else "incomplete")
    # Restore the real parser after the controlled serialization delay.
    if delay_phase == "encode":
        monkeypatch.setattr(ci, "json", json)
    # No independently verified budget means a /2 receipt is not a complete
    # coverage witness, even if its semantic contents and bytes are valid.
    with pytest.raises(ValueError):
        ci.decode_selection_reasons(
            raw,
            expected_digest=receipt["evidence_digest"],
            expected_receipt_sha256=metric["receipt_sha256"],
            base="a" * 40,
            head="b" * 40,
            content_identity="tree",
        )


def test_532_receipt_emitter_uses_sealed_bytes_not_mutable_alias(capsys):
    import hashlib
    import json

    import hunter_ci_impact as ci

    trace = ci.SelectionTrace("a" * 40, "b" * 40, started=0, clock=lambda: 10.0)
    selector = "tests/test_contract.py::test_a"
    trace.register(
        {"id": "PO-532", "families": ["DFF-093"], "selectors": (selector,)}, "declared_path", "docs/a", "docs/"
    )
    record = {"selectors": [selector], "content_identity": "tree", "outcome": "passed"}
    trace.attach(record, ())
    record = ci._finalize_evidence(record, trace=trace)
    original = json.dumps(record, sort_keys=True).encode()
    original_sha = hashlib.sha256(original).hexdigest()
    semantic = record["evidence_digest"]
    # Timing is excluded from semantic digest by design; change an alias of
    # the sealed dictionary between finalization and emission.
    record["selection_reasons"]["natural_seconds"] = 100000.0
    record["selection_reasons"]["overhead_seconds"] = 0.125
    assert ci.evidence_digest({k: v for k, v in record.items() if k != "evidence_digest"}) == semantic
    ci._emit_preventive_record(record, 0, trace=trace)
    proof, cost = capsys.readouterr().out.splitlines()
    metric = json.loads(cost.split("] ", 1)[1])
    raw = proof.split("PASS: ", 1)[1].encode()
    assert raw == original and metric["receipt_sha256"] == original_sha
    assert metric["natural_seconds"] == 10.0


def test_532_dynamic_coverage_denominator_is_independent_of_selected_tests(tmp_path):
    import json
    import subprocess

    import hunter_ci_impact as ci

    (tmp_path / "docs").mkdir()
    (tmp_path / "tests").mkdir()
    (tmp_path / "src").mkdir()
    (tmp_path / "src/product.py").write_text("value = 1\n")
    (tmp_path / "tests/test_contract.py").write_text("def test_primary(): pass\ndef test_consumer(): pass\n")
    primary = "tests/test_contract.py::test_primary"
    consumer = "tests/test_contract.py::test_consumer"
    registry = {
        "families": [
            {
                "id": "DFF-MAPPED",
                "invariant": "exact producer consumer contract",
                "lifecycle": "regression-tested",
                "prevention": {"boundary": "review"},
                "applicability": {"changed_paths": ["src/product.py"]},
                "regression_evidence": [primary, consumer],
            },
            {
                "id": "DFF-GAP",
                "invariant": "fixture contract is known but not mapped",
                "lifecycle": "recorded",
                "prevention": {"boundary": "review"},
                "applicability": {"changed_paths": ["tests/test_contract.py"]},
                "regression_evidence": [],
            },
        ],
        "preventive_obligations": [
            {
                "id": "PO-MAPPED",
                "finding_ids": ["one"],
                "families": ["DFF-MAPPED"],
                "changed_paths": ["src/product.py"],
                "selectors": [primary],
                "consumer_selectors": [consumer],
            }
        ],
    }
    (tmp_path / "docs/DEFECT_REGISTRY.json").write_text(json.dumps(registry))
    _init_obligation_repo(tmp_path)
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=tmp_path, text=True).strip()
    inventory = ci.exact_coverage_inventory(tmp_path, head, head, ("src/product.py",), ("tests/test_contract.py",))
    assert set(inventory["families"]) == {"DFF-MAPPED", "DFF-GAP"}
    assert inventory["families"]["DFF-MAPPED"]["required_selectors"] == [consumer, primary]
    assert inventory["families"]["DFF-GAP"]["required_selectors"] == []
    trace = ci.SelectionTrace(head, head, started=0, clock=lambda: 10.0)
    trace.coverage_inventory = inventory
    record, code = ci.execute_obligations(tmp_path, ({"id": "PO-MAPPED", "selectors": (primary,)},), trace=trace)
    assert code == 0
    observation = ci.unpack_coverage_observation(record["coverage_observation"])
    assert observation["family_denominator"] == 2
    assert observation["mapped_execution_count"] == 0
    assert observation["state"] == "incomplete"
    assert observation["families"]["DFF-MAPPED"]["unexecuted"] == [consumer]
    assert "unmapped" in observation["families"]["DFF-GAP"]["gaps"]
    assert ci.evidence_digest({k: v for k, v in record.items() if k != "evidence_digest"}) == record["evidence_digest"]


def test_532_coverage_registry_deletion_and_exact_identity_are_not_success(tmp_path):
    import json
    import subprocess

    import hunter_ci_impact as ci

    (tmp_path / "docs").mkdir()
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests/test_contract.py").write_text("def test_contract(): pass\n")
    selector = "tests/test_contract.py::test_contract"
    family = {
        "id": "DFF-OLD",
        "invariant": "old contract cannot disappear from denominator",
        "lifecycle": "regression-tested",
        "prevention": {"boundary": "review"},
        "applicability": {"changed_paths": ["tests/test_contract.py"]},
        "regression_evidence": [selector],
    }
    registry = tmp_path / "docs/DEFECT_REGISTRY.json"
    registry.write_text(json.dumps({"families": [family], "preventive_obligations": []}))
    _init_obligation_repo(tmp_path)
    base = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=tmp_path, text=True).strip()
    registry.write_text(json.dumps({"families": [], "preventive_obligations": []}))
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
            "remove family",
        ],
        cwd=tmp_path,
        check=True,
    )
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=tmp_path, text=True).strip()
    inventory = ci.exact_coverage_inventory(tmp_path, base, head, ("docs/DEFECT_REGISTRY.json",), ())
    assert inventory["families"]["DFF-OLD"]["removed"] is True
    assert inventory["families"]["DFF-OLD"]["required_selectors"] == [selector]
    trace = ci.SelectionTrace(base, head, started=0, clock=lambda: 10.0)
    trace.coverage_inventory = inventory
    record, _ = ci.execute_obligations(tmp_path, ({"id": "PO-OLD", "selectors": (selector,)},), trace=trace)
    assert record["coverage_observation"]["state"] == "incomplete"
    assert (
        "removed_contract"
        in ci.unpack_coverage_observation(record["coverage_observation"])["families"]["DFF-OLD"]["gaps"]
    )
    import pytest

    with pytest.raises(ValueError, match="exact"):
        ci.exact_coverage_inventory(tmp_path, base, "f" * 40, (), ())


def test_532_coverage_positive_real_execution_is_not_semantic_acceptance(tmp_path):
    import json
    import subprocess

    import hunter_ci_impact as ci

    (tmp_path / "docs").mkdir()
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests/test_contract.py").write_text("def test_real(): assert 1 + 1 == 2\n")
    selector = "tests/test_contract.py::test_real"
    (tmp_path / "docs/DEFECT_REGISTRY.json").write_text(
        json.dumps(
            {
                "families": [
                    {
                        "id": "DFF-A",
                        "invariant": "real invariant",
                        "lifecycle": "regression-tested",
                        "prevention": {"boundary": "review"},
                        "applicability": {"changed_paths": ["tests/test_contract.py"]},
                        "regression_evidence": [selector],
                    }
                ],
                "preventive_obligations": [
                    {
                        "id": "PO-A",
                        "finding_ids": ["finding"],
                        "families": ["DFF-A"],
                        "changed_paths": ["tests/test_contract.py"],
                        "selectors": [selector],
                    }
                ],
            }
        )
    )
    _init_obligation_repo(tmp_path)
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=tmp_path, text=True).strip()
    trace = ci.SelectionTrace(head, head, started=0, clock=lambda: 10.0)
    trace.coverage_inventory = ci.exact_coverage_inventory(tmp_path, head, head, ("tests/test_contract.py",), ())
    record, code = ci.execute_obligations(tmp_path, ({"id": "PO-A", "selectors": (selector,)},), trace=trace)
    assert code == 0
    observation = ci.unpack_coverage_observation(record["coverage_observation"])
    assert observation["mapped_execution_count"] == observation["family_denominator"] == 1
    assert observation["state"] == "execution_witness_complete"
    assert observation["coverage_claim"] == "mapped_execution_only"
    assert record["trusted_proof"] is False


def test_532_coverage_derived_mapping_and_future_growth_are_independent(tmp_path):
    import json
    import subprocess

    import hunter_ci_impact as ci

    (tmp_path / "docs").mkdir()
    (tmp_path / "scripts").mkdir()
    (tmp_path / "tests").mkdir()
    (tmp_path / "scripts/product.py").write_text("def guard(): return True\n")
    (tmp_path / "tests/test_contract.py").write_text("def test_guard(): pass\n")
    selector = "tests/test_contract.py::test_guard"
    families = [
        {
            "id": f"DFF-GROWTH-{i}",
            "invariant": f"invariant {i}",
            "lifecycle": "regression-tested",
            "prevention": {"boundary": "review", "guard_reference": "scripts/product.py::guard"},
            "applicability": {"changed_paths": ["scripts/product.py"]},
            "regression_evidence": [selector],
        }
        for i in range(25)
    ]
    (tmp_path / "docs/DEFECT_REGISTRY.json").write_text(
        json.dumps(
            {
                "families": families,
                "preventive_obligations": [],
            }
        )
    )
    _init_obligation_repo(tmp_path)
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=tmp_path, text=True).strip()
    inventory = ci.exact_coverage_inventory(tmp_path, head, head, ("scripts/product.py",), ())
    assert len(inventory["families"]) == 25
    assert len(inventory["obligations"]) == 25
    assert all(family["mapped_selectors"] == [selector] for family in inventory["families"].values())


def test_532_coverage_missing_identity_and_unknown_dependency_cannot_be_complete(tmp_path):
    import json
    import subprocess

    import hunter_ci_impact as ci

    (tmp_path / "docs").mkdir()
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests/test_contract.py").write_text("def test_real(): pass\n")
    selector = "tests/test_contract.py::test_real"
    (tmp_path / "docs/DEFECT_REGISTRY.json").write_text(
        json.dumps(
            {
                "families": [
                    {
                        "id": "DFF-A",
                        "invariant": "real invariant",
                        "lifecycle": "regression-tested",
                        "prevention": {"boundary": "review"},
                        "applicability": {"changed_paths": ["tests/test_contract.py"]},
                        "regression_evidence": [selector],
                    }
                ],
                "preventive_obligations": [
                    {
                        "id": "PO-A",
                        "finding_ids": ["one"],
                        "families": ["DFF-A"],
                        "changed_paths": ["tests/test_contract.py"],
                        "selectors": [selector],
                    }
                ],
            }
        )
    )
    _init_obligation_repo(tmp_path)
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=tmp_path, text=True).strip()
    inventory = ci.exact_coverage_inventory(tmp_path, head, head, ("tests/test_contract.py",), ())
    trace = ci.SelectionTrace(head, head, started=0, clock=lambda: 10.0)
    trace.coverage_inventory = inventory
    trace.unknown_paths = frozenset({"dynamic.py"})
    record, code = ci.execute_obligations(tmp_path, ({"id": "PO-A", "selectors": (selector,)},), trace=trace)
    assert code == 0
    assert record["coverage_observation"]["state"] == "incomplete"
    assert record["coverage_observation"]["unknown_dependency_count"] == 1
    trace.head = "f" * 40
    assert ci._coverage_observation(record, trace, tmp_path)["identity_valid"] is False


def test_532_coverage_receipt_lossless_shared_selector_inventory():
    import copy
    import json

    import hunter_ci_impact as ci
    import pytest

    selectors = [f"tests/test_contract.py::test_evidence_for_contract_{n:04d}" for n in range(100)]
    observation = {
        "schema": "hunter.coverage-observation/1",
        "families": {
            f"DFF-{n}": {
                "required_selectors": selectors,
                "mapped_selectors": selectors,
                "unexecuted": selectors[2:],
                "obligations": [f"PO-{n}"],
                "gaps": ["unexecuted"],
            }
            for n in range(100)
        },
        "obligations": {
            f"PO-{n}": {
                "required_selectors": selectors,
                "current_selectors": selectors,
                "unexecuted": selectors[2:],
                "families": [f"DFF-{n}"],
            }
            for n in range(100)
        },
        "family_denominator": 100,
        "obligation_denominator": 100,
        "state": "incomplete",
    }
    packed = ci.pack_coverage_observation(observation)
    assert len(packed["selector_table"]) == 100
    assert len(json.dumps(packed).encode()) < len(json.dumps(observation).encode()) / 4
    assert ci.unpack_coverage_observation(packed) == observation
    bad = copy.deepcopy(packed)
    bad["families"]["DFF-0"]["required_selectors"][0] = 100
    with pytest.raises(ValueError, match="reference"):
        ci.unpack_coverage_observation(bad)
    bad = copy.deepcopy(packed)
    bad["selector_table"].append(bad["selector_table"][0])
    with pytest.raises(ValueError, match="selector inventory"):
        ci.unpack_coverage_observation(bad)


@pytest.mark.parametrize("optional_refusal", [None, "time_budget", "byte_budget"])
def test_532_coverage_receipt_consumer_rejects_stale_tampered_and_missing_budget(tmp_path, optional_refusal):
    import hashlib
    import json
    import subprocess
    from typing import Any

    import hunter_ci_impact as ci
    import pytest

    (tmp_path / "docs").mkdir()
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests/test_contract.py").write_text("def test_real(): pass\n")
    node = "tests/test_contract.py::test_real"
    (tmp_path / "docs/DEFECT_REGISTRY.json").write_text(
        json.dumps(
            {
                "families": [
                    {
                        "id": "DFF-A",
                        "invariant": "real invariant",
                        "lifecycle": "regression-tested",
                        "prevention": {"boundary": "review"},
                        "applicability": {"changed_paths": ["tests/test_contract.py"]},
                        "regression_evidence": [node],
                    }
                ],
                "preventive_obligations": [
                    {
                        "id": "PO-A",
                        "finding_ids": ["one"],
                        "families": ["DFF-A"],
                        "changed_paths": ["tests/test_contract.py"],
                        "selectors": [node],
                    }
                ],
            }
        )
    )
    _init_obligation_repo(tmp_path)
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=tmp_path, text=True).strip()
    inventory = ci.exact_coverage_inventory(tmp_path, head, head, ("tests/test_contract.py",), ())
    trace = ci.SelectionTrace(head, head, started=0, clock=lambda: 10.0)
    trace.coverage_inventory = inventory
    # The independent exact inventory and actual execution are authoritative
    # for mapped coverage. An optional reason-capture refusal does not erase
    # them when the independently measured aggregate budget is still met.
    if optional_refusal is not None:
        trace.stopped = optional_refusal
    record, code = ci.execute_obligations(tmp_path, ({"id": "PO-A", "selectors": (node,)},), trace=trace)
    assert code == 0 and trace.sealed_payload is not None
    if optional_refusal is not None:
        assert record["selection_reasons"]["reason"] == optional_refusal
        assert record["selection_reasons"]["state"] == "incomplete"
    wire = trace.sealed_payload.encode()
    args: dict[str, Any] = {
        "expected_digest": record["evidence_digest"],
        "expected_receipt_sha256": hashlib.sha256(wire).hexdigest(),
        "expected_budget_met": True,
        "expected_inventory": inventory,
        "expected_unknown_paths": (),
        "base": head,
        "head": head,
        "content_identity": record["content_identity"],
        "workspace": tmp_path,
    }
    observed = ci.decode_coverage_observation(wire, **args)
    assert observed["state"] == "execution_witness_complete"
    assert observed["semantic_coverage"] == "unproven"
    with pytest.raises(ValueError, match="budget"):
        ci.decode_coverage_observation(wire, **{**args, "expected_budget_met": False})
    with pytest.raises(ValueError, match="revision"):
        ci.decode_coverage_observation(wire, **{**args, "head": "f" * 40})
    # Even someone who can re-hash fabricated bytes cannot shrink the
    # independently computed denominator or replace the live registry.
    forged = json.loads(wire)
    forged["coverage_observation"]["families"] = {}
    forged["coverage_observation"]["obligations"] = {}
    forged["coverage_observation"]["family_denominator"] = 0
    forged["coverage_observation"]["obligation_denominator"] = 0
    forged["coverage_observation"]["selector_table"] = []
    forged["evidence_digest"] = ci.evidence_digest({k: v for k, v in forged.items() if k != "evidence_digest"})
    bad = json.dumps(forged, sort_keys=True).encode()
    with pytest.raises(ValueError, match="inventory"):
        ci.decode_coverage_observation(
            bad,
            **{
                **args,
                "expected_digest": forged["evidence_digest"],
                "expected_receipt_sha256": hashlib.sha256(bad).hexdigest(),
            },
        )


def test_532_coverage_shared_obligation_does_not_inflate_family_evidence():
    from hunter_workflow_state import coverage_requirement_inventory

    first, second = "tests/test_contract.py::test_first", "tests/test_contract.py::test_second"
    registry = {
        "families": [
            {
                "id": ident,
                "invariant": ident,
                "lifecycle": "regression-tested",
                "applicability": {"changed_paths": ["src/product.py"]},
                "prevention": {"boundary": "review"},
                "regression_evidence": [node],
            }
            for ident, node in (("DFF-A", first), ("DFF-B", second))
        ],
        "preventive_obligations": [
            {
                "id": "PO-BOTH",
                "finding_ids": ["one"],
                "families": ["DFF-A", "DFF-B"],
                "changed_paths": ["src/product.py"],
                "selectors": [first, second],
            }
        ],
    }
    inventory = coverage_requirement_inventory(registry, registry, ("src/product.py",), ())
    assert inventory["families"]["DFF-A"]["required_selectors"] == [first]
    assert inventory["families"]["DFF-B"]["required_selectors"] == [second]
    assert inventory["obligations"]["PO-BOTH"]["required_selectors"] == [first, second]


@pytest.mark.parametrize(
    "scenario", ["valid", "tampered", "missing", "stale", "consumer_overrun", "unknown", "natural"]
)
def test_532_canonical_coverage_consumer_uses_real_emitted_receipt(tmp_path, monkeypatch, capsys, scenario):
    """The actual push-boundary consumes one real execution, not a caller's claimed PASS."""
    import copy
    import hashlib
    import json
    import subprocess
    from types import SimpleNamespace

    import hunter_ci_impact as ci

    (tmp_path / "docs").mkdir()
    (tmp_path / "tests").mkdir()
    source = tmp_path / "tests/test_contract.py"
    source.write_text("def test_real(): assert 1 + 1 == 2\n")
    node = "tests/test_contract.py::test_real"
    (tmp_path / "docs/DEFECT_REGISTRY.json").write_text(
        json.dumps(
            {
                "families": [
                    {
                        "id": "DFF-A",
                        "invariant": "real invariant",
                        "lifecycle": "regression-tested",
                        "prevention": {"boundary": "review"},
                        "applicability": {"changed_paths": ["tests/test_contract.py"]},
                        "regression_evidence": [node],
                    }
                ],
                "preventive_obligations": [
                    {
                        "id": "PO-A",
                        "finding_ids": ["one"],
                        "families": ["DFF-A"],
                        "changed_paths": ["tests/test_contract.py"],
                        "selectors": [node],
                    }
                ],
            }
        )
    )
    _init_obligation_repo(tmp_path)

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

    base = git("rev-parse", "HEAD")
    source.write_text(
        ("import importlib\ndef dynamic(name): return importlib.import_module(name)\n" if scenario == "unknown" else "")
        + "def test_real(): assert 2 + 2 == 4\n"
    )
    git("add", ".")
    git("commit", "-qm", "changed real test")
    head = git("rev-parse", "HEAD")

    # Deterministic budget branch only: real Git, pytest and wire validation
    # run below. This clock is NOT elapsed-time evidence for the product.
    clock = SimpleNamespace(value=10.0)
    if scenario != "natural":
        monkeypatch.setattr(ci, "time", SimpleNamespace(monotonic=lambda: clock.value))
    trace_type = ci.SelectionTrace

    def trace_at_budget(base, head, *, started, **kwargs):
        return trace_type(base, head, started=0, clock=lambda: clock.value, **kwargs)

    if scenario != "natural":
        monkeypatch.setattr(ci, "SelectionTrace", trace_at_budget)
    original_finalizer = ci._finalize_evidence
    decoded = []
    frozen = []

    def finalizer(record, *, trace=None):
        sealed = original_finalizer(record, trace=trace)
        frozen.append((sealed, copy.deepcopy(sealed)))
        if scenario == "tampered":
            altered = json.loads(trace.sealed_payload)
            altered["selection_reasons"]["overhead_seconds"] = 0.123
            trace.sealed_payload = json.dumps(altered, sort_keys=True)
        elif scenario == "missing":
            trace.sealed_payload = None
        elif scenario == "stale":
            source.write_text(source.read_text() + "# dirty after execution\n")
        return sealed

    monkeypatch.setattr(ci, "_finalize_evidence", finalizer)
    original_decoder = ci.decode_coverage_observation

    def decode(raw, **kwargs):
        decoded.append(raw)
        try:
            return original_decoder(raw, **kwargs)
        finally:
            if scenario == "consumer_overrun":
                clock.value += 0.25

    monkeypatch.setattr(ci, "decode_coverage_observation", decode)
    code = ci.enforce_preventive_obligations(base, head, cwd=tmp_path)
    assert code == 0
    assert len(frozen) == 1 and frozen[0][0] == frozen[0][1]
    output = capsys.readouterr().out.splitlines()
    raw = next(
        line.split("PASS: ", 1)[1].encode()
        for line in output
        if line.startswith("[Hunter Preventive Obligations] PASS: ")
    )
    receipt = json.loads(raw)
    metric = json.loads(
        next(line.split("] ", 1)[1] for line in output if line.startswith("[Hunter Selection Evidence Cost] "))
    )
    assert receipt["execution"]["invocations"] == receipt["execution"]["executed_selectors"] == 1
    assert receipt["trusted_proof"] is False
    assert metric["coverage_semantic_state"] == "unproven"
    if scenario == "natural":
        # Natural timing is genuinely measured; the small fixture is not
        # required to meet a 2% allowance. No overrun can yield a complete claim.
        assert metric["overhead_seconds_upper_bound"] >= 0
        if not metric["budget_met"]:
            assert metric["coverage_consumer_state"] == "incomplete"
        elif metric["coverage_consumer_state"] == "execution_witness_complete":
            assert decoded == [raw]
        print("natural coverage consumer witness:", json.dumps(metric, sort_keys=True))
    elif scenario == "valid":
        assert decoded == [raw]
        assert metric["receipt_sha256"] == hashlib.sha256(raw).hexdigest()
        assert metric["coverage_consumer_state"] == "execution_witness_complete"
        assert metric["budget_met"] is True
    else:
        assert metric["coverage_consumer_state"] == "incomplete"
        if scenario != "missing":
            assert decoded == [raw]
        else:
            assert decoded == []
        if scenario in ("tampered", "missing", "stale"):
            assert metric["observation_state"] == "incomplete"
        if scenario == "consumer_overrun":
            assert metric["budget_met"] is False
            assert metric["coverage_consumer_reason"] == "time_budget"
        if scenario == "unknown":
            assert receipt["coverage_observation"]["unknown_dependency_count"] > 0


def test_unified_definitive_failure_preserves_pending_and_bounded_diagnostic(tmp_path, capsys):
    import hunter_ci_impact as impact

    (tmp_path / "tests").mkdir()
    (tmp_path / "tests/test_alpha.py").write_text("def test_bad(): assert False\n")
    (tmp_path / "tests/test_beta.py").write_text("def test_other_bad(): assert False\n")
    (tmp_path / "tests/test_gamma.py").write_text("def test_good(): assert True\n")
    _init_obligation_repo(tmp_path)
    failed = "tests/test_alpha.py::test_bad"
    other_failed = "tests/test_beta.py::test_other_bad"
    good = "tests/test_gamma.py::test_good"
    record, code = impact.execute_obligations(tmp_path, ({"id": "PO-FAIL", "selectors": (failed, other_failed, good)},))
    assert code == 2 and record["outcome"] == "blocked"
    assert record["execution"]["invocations"] == 3
    assert record["execution"]["required_selectors"] == 3
    inputs = {item["selector"]: item for item in record["test_inputs"]}
    assert inputs[failed]["failures"] == inputs[other_failed]["failures"] == 1
    assert inputs[good]["outcome"] == "executed"
    log = capsys.readouterr().out
    assert failed in log and other_failed in log and "shared_checkpoint_refusal" not in log


def _environment_fixture_repo(
    tmp_path,
    *,
    marker='os.environ.get("HUNTER_RUN_REAL_SAMPLE_E2E") != "1"',
    owner_condition="github.actor == github.repository_owner",
):
    """An actual immutable base with an owner-restricted opt-in proof lane."""
    import subprocess

    (tmp_path / "tests").mkdir()
    path = tmp_path / "tests/test_environment.py"
    path.write_text(
        "import os\nimport pytest\nimport sys\n"
        "def test_local(): pass\n"
        f"@pytest.mark.skipif({marker}, reason='environment-specific proof')\n"
        "def test_environment():\n    raise AssertionError('must never run in local lane')\n"
    )
    workflows = tmp_path / ".github/workflows"
    workflows.mkdir(parents=True)
    (workflows / "canary.yml").write_text(
        "name: existing canary\non: workflow_dispatch\njobs:\n"
        f"  canary:\n    if: {owner_condition}\n"
        "    runs-on: ubuntu-latest\n    steps:\n"
        "      - env:\n          HUNTER_RUN_REAL_SAMPLE_E2E: '1'\n"
        "        run: python -m pytest -q tests/test_environment.py\n"
    )
    _init_obligation_repo(tmp_path)
    head = subprocess.check_output(("git", "rev-parse", "HEAD"), cwd=tmp_path, text=True).strip()
    return head, path


def test_532_environment_specific_focus_is_retained_without_local_dispatch(tmp_path, monkeypatch):
    import hunter_ci_impact as ci

    head, _path = _environment_fixture_repo(tmp_path)
    # A caller flag cannot authorize the distinct live proof lane.
    monkeypatch.setenv("HUNTER_RUN_REAL_SAMPLE_E2E", "1")
    local = "tests/test_environment.py::test_local"
    special = "tests/test_environment.py::test_environment"
    trace = ci.SelectionTrace(head, head, started=0, clock=lambda: 10.0)
    record, code = ci.execute_obligations(
        tmp_path,
        ({"id": "PO-LOCAL", "selectors": (local,)},),
        focused_nodes=(local, special),
        trace=trace,
    )
    assert code == 0, record
    assert record["execution"]["invocations"] == 1
    assert record["execution"]["batches"][0]["tests"] == 1
    deferred = record["execution"]["environment_deferred"]
    assert [row["selector"] for row in deferred] == [special]
    assert deferred[0]["state"] == "not_executed"
    assert deferred[0]["base"] == deferred[0]["head"] == head
    assert record["trusted_proof"] is False
    assert [r["selector"] for r in record["test_inputs"]] == [local]


def test_532_mixed_focused_skip_is_not_covered_by_another_green_case(tmp_path):
    import hunter_ci_impact as ci

    (tmp_path / "tests").mkdir()
    (tmp_path / "tests/test_mixed.py").write_text(
        "import pytest\ndef test_ok(): pass\ndef test_missing(): pytest.skip('required proof missing')\n"
    )
    _init_obligation_repo(tmp_path)
    record, code = ci.execute_obligations(
        tmp_path, (), focused_nodes=("tests/test_mixed.py::test_ok", "tests/test_mixed.py::test_missing")
    )
    assert code == 2, record
    assert not record["execution"]["batches"][0]["focused_file_passed"]


@pytest.mark.parametrize(
    "scenario", ["registered", "changed_marker", "changed_workflow", "foreign_head", "unknown_guard", "missing_lane"]
)
def test_532_environment_deferral_refuses_untrusted_or_mandatory_evidence(tmp_path, monkeypatch, scenario):
    import subprocess

    import hunter_ci_impact as ci

    marker = (
        'not os.environ.get("REQUIRED_ASSET")'
        if scenario == "unknown_guard"
        else 'os.environ.get("HUNTER_RUN_REAL_SAMPLE_E2E") != "1"'
    )
    base, path = _environment_fixture_repo(tmp_path, marker=marker)
    head = base
    workflow = tmp_path / ".github/workflows/canary.yml"
    if scenario == "changed_marker":
        path.write_text(path.read_text().replace("environment-specific proof", "changed by candidate"))
    if scenario == "changed_workflow":
        workflow.write_text(workflow.read_text().replace("github.repository_owner", "'anyone'"))
    if scenario == "missing_lane":
        workflow.unlink()
    if scenario in {"changed_marker", "changed_workflow", "missing_lane"}:
        subprocess.run(["git", "add", "-A"], cwd=tmp_path, check=True)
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
                "delta",
            ],
            cwd=tmp_path,
            check=True,
        )
        head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=tmp_path, text=True).strip()
    if scenario == "foreign_head":
        head = "b" * 40
    monkeypatch.delenv("REQUIRED_ASSET", raising=False)
    monkeypatch.setenv("HUNTER_RUN_REAL_SAMPLE_E2E", "1")
    local = "tests/test_environment.py::test_local"
    special = "tests/test_environment.py::test_environment"
    assert "HUNTER_RUN_REAL_SAMPLE_E2E" not in ci.preventive_environment()
    mandatory = (local, special) if scenario == "registered" else (local,)
    trace = ci.SelectionTrace(base, head, started=0, clock=lambda: 10.0)
    record, code = ci.execute_obligations(
        tmp_path,
        ({"id": "PO-LOCAL", "selectors": mandatory},),
        focused_nodes=(local, special),
        trace=trace,
    )
    assert code == 2, record
    assert not record["execution"].get("environment_deferred")
    assert record["execution"]["batches"][0]["failed_cases"][0]["status"] == "skipped"
    assert record["trusted_proof"] is False


def test_532_environment_deferral_keeps_coverage_incomplete_at_decoder(tmp_path, capsys):
    import hashlib
    import json

    import hunter_ci_impact as ci

    head, _path = _environment_fixture_repo(tmp_path)
    local = "tests/test_environment.py::test_local"
    special = "tests/test_environment.py::test_environment"
    trace = ci.SelectionTrace(head, head, started=0, clock=lambda: 10.0)
    trace.coverage_inventory = {
        "base": head,
        "head": head,
        "registry_sha256": {},
        "scope_sha256": "test-inventory",
        "families": {
            "DFF-A": {
                "required_selectors": [local],
                "mapped_selectors": [local],
                "removed": False,
                "lifecycle": "regression-tested",
            }
        },
        "obligations": {"PO-LOCAL": {"required_selectors": [local], "current_selectors": [local], "removed": False}},
    }
    trace.register({"id": "PO-LOCAL", "families": ["DFF-A"], "selectors": (local,)}, "explicit_obligation")
    trace.event("focused_changed", special, "tests/test_environment.py")
    record, code = ci.execute_obligations(
        tmp_path,
        ({"id": "PO-LOCAL", "selectors": (local,)},),
        focused_nodes=(local, special),
        trace=trace,
    )
    assert code == 0
    assert record["coverage_observation"]["state"] == "incomplete"
    raw = json.dumps(record, sort_keys=True).encode()
    observed = ci.decode_coverage_observation(
        raw,
        expected_digest=record["evidence_digest"],
        expected_receipt_sha256=hashlib.sha256(raw).hexdigest(),
        expected_budget_met=True,
        expected_inventory=trace.coverage_inventory,
        expected_unknown_paths=(),
        base=head,
        head=head,
        content_identity=record["content_identity"],
        workspace=tmp_path,
    )
    assert observed["state"] == "incomplete" and observed["semantic_coverage"] == "unproven"
    assert record["execution"]["environment_deferred"][0]["selector"] == special
    ci._emit_preventive_record(record, code, trace=trace, workspace=tmp_path)
    assert "coverage_consumer_state" in capsys.readouterr().out


def test_532_protected_environment_declarations_cover_module_and_platform(tmp_path, monkeypatch):
    import subprocess

    import hunter_ci_impact as ci

    (tmp_path / "tests").mkdir()
    (tmp_path / "tests/test_module_canary.py").write_text(
        'import os\nimport pytest\npytestmark = pytest.mark.skipif(os.environ.get("HUNTER_RUN_REAL_BROKER_E2E") != "1", reason="broker")\ndef test_broker(): pass\n'
    )
    (tmp_path / "tests/test_platform.py").write_text(
        "import sys\nimport pytest\ndef test_local(): pass\n"
        '@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="linux")\n'
        'def test_linux(): raise AssertionError("Linux-only proof must not dispatch in the Mac lane")\n'
    )
    pinned_path = "tests/test_pinned.py"
    (tmp_path / pinned_path).write_text(
        'import os\nimport pytest\n_PINNED = os.environ.get("HUNTER_TEST_OPENCODE_EXECUTABLE", "")\n'
        '@pytest.mark.skipif(not _PINNED, reason="pinned runtime")\ndef test_pinned(): pass\n'
    )
    image = "sha256:" + "a" * 64
    (tmp_path / "docs").mkdir()
    receipt = (
        "### Local image build receipt (2026-11-23)\n\n"
        f"The observed **local image ID** is `{image}`; the offline version probe returned `1.18.30`.\n"
    )
    (tmp_path / "docs/WORKSPACE_AUTHORITY_575.md").write_text(receipt)
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts/install_opencode_runtime.py").write_text('OPENCODE_VERSION = "1.18.30"\n')
    (tmp_path / "docker/macos-opencode").mkdir(parents=True)
    (tmp_path / "docker/macos-opencode/Dockerfile").write_text("FROM reviewed\n")
    workflows = tmp_path / ".github/workflows"
    workflows.mkdir(parents=True)
    (workflows / "broker.yml").write_text(
        "jobs:\n  canary:\n    if: github.actor == github.repository_owner\n    steps:\n"
        "      - env:\n          HUNTER_RUN_REAL_BROKER_E2E: '1'\n        run: python -m pytest -q tests/test_module_canary.py\n"
    )
    (workflows / "hunter-pre-pr-preflight.yml").write_text(
        "jobs:\n  other:\n    runs-on: ubuntu-latest\n    steps:\n"
        "      - run: |\n          python -m pip install " + chr(92) + "\n            pytest\n"
        "  native:\n    runs-on: ubuntu-latest\n    steps:\n"
        "      - run: python scripts/hunter_pr_preflight.py --mode normal\n"
    )
    _init_obligation_repo(tmp_path)
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=tmp_path, text=True).strip()
    trace = ci.SelectionTrace(head, head, started=0, clock=lambda: 10.0)
    broker = "tests/test_module_canary.py::test_broker"
    linux = "tests/test_platform.py::test_linux"
    monkeypatch.setattr(ci.sys, "platform", "darwin")
    rows = ci._environment_deferred_focus(tmp_path, (), (), (broker, linux), trace)
    assert {row["selector"] for row in rows} == {broker, linux}
    assert all(row["state"] == "not_executed" for row in rows)
    pinned = pinned_path + "::test_pinned"
    blob = subprocess.check_output(["git", "rev-parse", f"{head}:{pinned_path}"], cwd=tmp_path, text=True).strip()
    observation = {
        "a"
        * 64: {
            "test_path": pinned_path,
            "cases": ["test_pinned"],
            "test_blob": blob,
            "runtime_version": "1.18.30",
            "runtime_image": image,
            "head": head,
        }
    }
    assert not ci._environment_deferred_focus(tmp_path, (), (), (pinned,), trace)
    witnessed = ci._environment_deferred_focus(tmp_path, (), (), (pinned,), trace, observation)
    assert len(witnessed) == 1 and witnessed[0]["state"] == "not_executed" and witnessed[0]["proof_state"] == "unproven"
    assert witnessed[0]["observation_sha256"] == "a" * 64
    assert not ci._environment_deferred_focus(tmp_path, (pinned,), (), (pinned,), trace, observation)
    # A new build recipe cannot change the already-reviewed content-addressed
    # image. It remains a DPM build/test input, not an authority for this
    # historical independent observation. Do not confuse image reuse with
    # permission to run a different runtime or skip a mandatory selector.
    installer = tmp_path / "scripts/install_opencode_runtime.py"
    installer.write_text('OPENCODE_VERSION = "9.9.9"\n')
    assert ci._environment_deferred_focus(tmp_path, (), (), (pinned,), trace, observation) == witnessed
    installer.write_text('OPENCODE_VERSION = "1.18.30"\n')
    key = "a" * 64
    for change in ({"runtime_version": "9.9.9"}, {"runtime_image": "sha256:" + "b" * 64}):
        incompatible = {key: {**observation[key], **change}}
        assert not ci._environment_deferred_focus(tmp_path, (), (), (pinned,), trace, incompatible)
    contract = tmp_path / "docs/WORKSPACE_AUTHORITY_575.md"
    contract.write_text(receipt.replace("1.18.30", "9.9.9"))
    assert not ci._environment_deferred_focus(tmp_path, (), (), (pinned,), trace, observation)
    contract.write_text(receipt)
    # The already authenticated observation only reaches the second,
    # post-collection call. A node-focused file must not miss that route.
    original_defer = ci._environment_deferred_focus
    with monkeypatch.context() as native:

        def observed(*args):
            return original_defer(*args[:5], observation) if len(args) == 6 else original_defer(*args)

        native.setattr(ci, "_environment_deferred_focus", observed)
        record, code = ci.execute_obligations(
            tmp_path, (), focused_nodes=(pinned, "tests/test_platform.py::test_local"), trace=trace
        )
        assert code == 0, record
        assert [row["selector"] for row in record["execution"]["environment_deferred"]] == [pinned]
        assert record["execution"]["batches"][0]["tests"] == 1
        assert record["trusted_proof"] is False
    # Native collection of an automatically selected entire file keeps
    # every case in the inventory, but executes only the applicable local
    # cases; a protected environment declaration is not a PASS.
    record, code = ci.execute_obligations(
        tmp_path, (), focused_files=("tests/test_platform.py", "tests/test_module_canary.py"), trace=trace
    )
    assert code == 0, record
    assert {row["selector"] for row in record["execution"]["environment_deferred"]} == {broker, linux}
    assert record["execution"]["invocations"] == 1
    assert record["execution"]["batches"][0]["tests"] == 1
    assert record["trusted_proof"] is False
    assert not ci._environment_deferred_focus(tmp_path, ("tests/test_platform.py",), (), (linux,), trace)
    # Platform-native execution remains due in its actual environment.
    monkeypatch.setattr(ci.sys, "platform", "linux")
    assert [row["selector"] for row in ci._environment_deferred_focus(tmp_path, (), (), (broker, linux), trace)] == [
        broker
    ]


@pytest.mark.parametrize(
    "condition,allowed",
    [
        ("github.actor == github.repository_owner || true", False),
        ("(github.actor == github.repository_owner && x) || y", False),
        ("!(github.actor == github.repository_owner)", False),
        ("(github.actor == github.repository_owner && x) || (y && github.actor == github.repository_owner)", True),
    ],
)
def test_532_environment_owner_gate_must_hold_on_every_branch(tmp_path, condition, allowed):
    import hunter_ci_impact as ci

    head, _path = _environment_fixture_repo(tmp_path, owner_condition=condition)
    trace = ci.SelectionTrace(head, head, started=0, clock=lambda: 10.0)
    node = "tests/test_environment.py::test_environment"
    rows = ci._environment_deferred_focus(tmp_path, (), (), (node,), trace)
    assert bool(rows) is allowed
    if allowed:
        assert rows[0]["proof_state"] == "unproven"
        assert rows[0]["route_authority"] == "declaration_only"


@pytest.mark.parametrize(
    "command,allowed",
    [
        ("echo python scripts/hunter_pr_preflight.py", False),
        ("python scripts/hunter_pr_preflight.py --mode normal", True),
    ],
)
def test_532_native_environment_route_is_declaration_not_collection(tmp_path, monkeypatch, command, allowed):
    import subprocess

    import hunter_ci_impact as ci

    (tmp_path / "tests").mkdir()
    (tmp_path / "tests/test_linux.py").write_text(
        'import sys\nimport pytest\n@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="linux")\ndef test_native(): pass\n'
    )
    workflows = tmp_path / ".github/workflows"
    workflows.mkdir(parents=True)
    (workflows / "hunter-pre-pr-preflight.yml").write_text(
        f"jobs:\n  native:\n    runs-on: ubuntu-latest\n    steps:\n      - run: {command}\n"
    )
    _init_obligation_repo(tmp_path)
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=tmp_path, text=True).strip()
    trace = ci.SelectionTrace(head, head, started=0, clock=lambda: 10.0)
    monkeypatch.setattr(ci.sys, "platform", "darwin")
    rows = ci._environment_deferred_focus(tmp_path, (), (), ("tests/test_linux.py::test_native",), trace)
    assert bool(rows) is allowed
    if allowed:
        assert rows[0]["route_authority"] == "declaration_only"
        assert rows[0]["proof_state"] == "unproven"
        assert rows[0]["state"] == "not_executed"


@pytest.mark.parametrize("problem", ["import_error", "missing_node"])
def test_532_collection_refusal_precedes_all_test_bodies(tmp_path, problem):
    """A local collection refusal blocks final acceptance, not independent collected bodies."""
    import hunter_ci_impact as ci

    tests = tmp_path / "tests"
    tests.mkdir()
    marker = tmp_path.parent / f"body-executed-{problem}"
    (tests / "test_a_expensive.py").write_text(
        f"from pathlib import Path\ndef test_expensive(): Path({str(marker)!r}).touch()\n"
    )
    (tests / "test_z_contract.py").write_text(
        "raise ImportError('broken selected consumer')\ndef test_contract(): pass\n"
        if problem == "import_error"
        else "def test_different(): pass\n"
    )
    _init_obligation_repo(tmp_path)
    early = "tests/test_a_expensive.py::test_expensive"
    broken = "tests/test_z_contract.py::test_contract"
    record, code = ci.execute_obligations(tmp_path, ({"id": "PO-TEST", "selectors": (early, broken)},))
    assert code == 2, record
    assert marker.exists(), "independent exact native collection must still execute"
    assert record["execution"]["invocations"] == 1
    inputs = {item["selector"]: item for item in record["test_inputs"]}
    assert inputs[early]["outcome"] == "executed"
    assert inputs[broken]["outcome"] == "blocked"
    assert record["execution"]["collection"]["state"] == "blocked"
    assert record["execution"]["collection"]["failed_files"] == ["tests/test_z_contract.py"]
    assert record["trusted_proof"] is False


def test_532_collection_uses_actual_parameterized_batch_and_preserves_execution(tmp_path):
    import hunter_ci_impact as ci

    tests = tmp_path / "tests"
    tests.mkdir()
    (tests / "test_a.py").write_text("def test_one(): pass\n")
    (tests / "test_b.py").write_text("import pytest\n@pytest.mark.parametrize('x', [1, 2])\ndef test_two(x): pass\n")
    _init_obligation_repo(tmp_path)
    selectors = ("tests/test_a.py::test_one", "tests/test_b.py::test_two[2]")
    record, code = ci.execute_obligations(tmp_path, ({"id": "PO-TEST", "selectors": selectors},))
    assert code == 0, record
    assert record["execution"]["collection"]["state"] == "collectable_not_executed"
    assert record["execution"]["collection"]["failed_files"] == []
    assert record["execution"]["invocations"] == 2
    assert record["execution"]["executed_selectors"] == 2
    assert all(row["tests"] == 1 for row in record["test_inputs"])


@pytest.mark.parametrize("history", ["missing", "available", "shallow"])
def test_532_workspace_history_availability_precedes_test_bodies(tmp_path, history):
    """Collection can succeed while a committed historical fixture blob is absent."""
    import subprocess

    import hunter_ci_impact as ci

    def git(*args):
        return subprocess.check_output(["git", *args], cwd=tmp_path, text=True).strip()

    fixture = tmp_path / "historical.txt"
    fixture.write_text("historic fixture\n")
    _init_obligation_repo(tmp_path)
    original = git("rev-parse", "HEAD")
    oid = git("rev-parse", f"{original}:historical.txt")
    fixture.write_text("current fixture\n")
    tests = tmp_path / "tests"
    tests.mkdir()
    marker = tmp_path.parent / f"history-body-executed-{history}"
    (tests / "test_a_expensive.py").write_text(
        f"from pathlib import Path\ndef test_expensive(): Path({str(marker)!r}).touch()\n"
    )
    (tests / "test_z_history.py").write_text(
        "import subprocess\n"
        "def test_history():\n"
        f"    assert subprocess.check_output(['git', 'show', {f'{original}:historical.txt'!r}]) == b'historic fixture\\n'\n"
    )
    git("add", ".")
    git(
        "-c",
        "user.name=Fixture",
        "-c",
        "user.email=fixture@example.invalid",
        "-c",
        "commit.gpgsign=false",
        "commit",
        "-qm",
        "candidate",
    )
    workspace = tmp_path
    if history == "missing":
        (tmp_path / ".git" / "objects" / oid[:2] / oid[2:]).unlink()
    elif history == "shallow":
        workspace = tmp_path.parent / "shallow-history"
        subprocess.run(["git", "clone", "-q", "--depth", "1", tmp_path.as_uri(), str(workspace)], check=True)
    assert git("status", "--porcelain") == ""
    selectors = ("tests/test_a_expensive.py::test_expensive", "tests/test_z_history.py::test_history")
    record, code = ci.execute_obligations(workspace, ({"id": "PO-HISTORY", "selectors": selectors},))
    assert record["execution"]["workspace_history"]["head"] == git("rev-parse", "HEAD")
    if history != "available":
        assert code == 2, record
        assert not marker.exists(), "unavailable historic inputs were discovered only after expensive test execution"
        assert record["execution"]["invocations"] == 0
        state = record["execution"]["workspace_history"]
        assert state["state"] == "blocked"
        assert state["reason"] == (
            "missing_reachable_objects" if history == "missing" else "shallow_history_unavailable"
        )
        assert state["missing_count"] == (1 if history == "missing" else None)
        assert record["trusted_proof"] is False
    else:
        assert code == 0, record
        assert marker.exists()
        assert record["execution"]["workspace_history"]["state"] == "available_not_executed"
        assert record["execution"]["executed_selectors"] == 2


@pytest.mark.parametrize("contract_valid", [False, True])
def test_532_small_contract_batch_precedes_heavy_batch(tmp_path, contract_valid):
    """Real collection cardinality prioritizes affected small contract batches, without replay."""
    import hunter_ci_impact as ci

    tests = tmp_path / "tests"
    tests.mkdir()
    witness = tmp_path.parent / f"contract-order-{contract_valid}"
    record_body = (
        "from pathlib import Path\n"
        f"def record(name):\n    with Path({str(witness)!r}).open('a') as f: f.write(name + '\\n')\n"
    )
    (tests / "test_a_heavy.py").write_text(
        record_body
        + "import pytest\n@pytest.mark.parametrize('case', range(4))\n"
        + "def test_heavy(case): record('heavy-' + str(case))\n"
    )
    (tests / "test_z_contract.py").write_text(
        record_body + f"def test_contract():\n    record('contract')\n    assert {contract_valid!r}\n"
    )
    _init_obligation_repo(tmp_path)
    heavy = "tests/test_a_heavy.py::test_heavy"
    contract = "tests/test_z_contract.py::test_contract"
    record, code = ci.execute_obligations(
        tmp_path,
        (
            {"id": "PO-PRIMARY", "selectors": (heavy, contract)},
            {"id": "PO-CONSUMER", "selectors": (contract,)},
        ),
        focused_nodes=(heavy, contract),
    )
    assert record["execution"]["collection"]["state"] == "collectable_not_executed"
    assert record["execution"]["required_selectors"] == 2
    assert record["execution"]["deduplicated_selectors"] == 1
    assert record["execution"]["batches"][0]["selector_file"] == "tests/test_z_contract.py"
    if contract_valid:
        assert code == 0, record
        assert witness.read_text().splitlines() == ["contract", "heavy-0", "heavy-1", "heavy-2", "heavy-3"]
        assert record["execution"]["invocations"] == 2
        assert record["execution"]["executed_selectors"] == 2
    else:
        assert code == 2, record
        assert witness.read_text().splitlines() == ["contract", "heavy-0", "heavy-1", "heavy-2", "heavy-3"]
        assert record["execution"]["invocations"] == 2
        assert record["trusted_proof"] is False
        assert any(row["outcome"] == "blocked" for row in record["test_inputs"])


@pytest.mark.parametrize("legacy_loader", [True, False])
def test_532_lifecycle_loader_contract_selected_and_runs_before_broad_batch(tmp_path, legacy_loader):
    """Dependency-selected runtime loaders get real early execution, not collection-only credit."""
    import hunter_ci_impact as ci

    from hunter.evidence_intelligence.engineering_context_authority import dependency_impact, related_test_nodes

    tests = tmp_path / "tests"
    tests.mkdir()
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    (scripts / "lifecycle.py").write_text(
        "from __future__ import annotations\nfrom dataclasses import dataclass\n"
        "@dataclass(frozen=True)\nclass Target:\n    number: int\n"
    )
    witness = tmp_path.parent / f"loader-order-{legacy_loader}"
    (tests / "test_a_broad.py").write_text(
        "from pathlib import Path\nimport pytest\nfrom scripts.lifecycle import Target\n"
        f"@pytest.mark.parametrize('case', range(4))\ndef test_broad(case):\n"
        f"    assert Target(case).number == case\n"
        f"    with Path({str(witness)!r}).open('a') as f: f.write('broad\\n')\n"
    )
    loader = (
        "import importlib.util\nfrom pathlib import Path\n"
        "def make_target():\n"
        "    path = Path(__file__).resolve().parents[1] / 'scripts' / 'lifecycle.py'\n"
        "    spec = importlib.util.spec_from_file_location('legacy_lifecycle', path)\n"
        "    assert spec and spec.loader\n"
        "    module = importlib.util.module_from_spec(spec)\n"
        "    spec.loader.exec_module(module)\n"
        "    return module.Target(1)\n"
        if legacy_loader
        else "from scripts import lifecycle\ndef make_target(): return lifecycle.Target(1)\n"
    )
    (tests / "test_z_runtime_loader.py").write_text(
        loader + "def test_loader(): assert make_target().number == 1\ndef test_unrelated(): assert False\n"
    )
    _init_obligation_repo(tmp_path)
    changed = ("scripts/lifecycle.py",)
    impact = dependency_impact(tmp_path, changed)
    nodes, unknown = related_test_nodes(tmp_path, changed, impact, changed_symbols={changed[0]: frozenset({"Target"})})
    heavy = "tests/test_a_broad.py::test_broad"
    contract = "tests/test_z_runtime_loader.py::test_loader"
    assert set(nodes) == {heavy, contract}
    assert "tests/test_z_runtime_loader.py" in unknown  # Other unclassified tests remain due in hosted proof.
    if legacy_loader:
        assert impact.full_required
        assert "tests/test_z_runtime_loader.py" in impact.unknown_paths
    record, code = ci.execute_obligations(tmp_path, ({"id": "PO-PRIMARY", "selectors": (heavy,)},), focused_nodes=nodes)
    assert record["execution"]["collection"]["state"] == "collectable_not_executed"
    batches = record["execution"]["batches"]
    assert batches[0]["selector_file"] == "tests/test_z_runtime_loader.py"
    assert batches[0]["tests"] == 1
    if legacy_loader:
        assert code == 2, record
        assert witness.read_text().splitlines() == ["broad"] * 4
        assert len(batches) == 2
        assert batches[0]["failed_cases"][0]["node"] == contract
        assert record["test_inputs"][0]["outcome"] == "executed"
        assert record["trusted_proof"] is False
    else:
        assert code == 0, record
        assert witness.read_text().splitlines() == ["broad"] * 4
        assert len(batches) == 2
        assert batches[1]["tests"] == 4


def test_532_functional_package_partition_preserves_contract_and_parameter_overlap():
    import hunter_ci_impact as impact

    file = "tests/test_contract.py"
    nodes = tuple(f"{file}::{name}" for name in ("test_a[1]", "test_a[2]", "test_b", "test_c", "test_unregistered"))
    obligations = (
        {"id": "PO-A", "families": ["DFF-A"], "selectors": [f"{file}::test_a"], "consumer_selectors": []},
        {
            "id": "PO-B",
            "families": ["DFF-B"],
            "selectors": [f"{file}::test_b"],
            "consumer_selectors": [f"{file}::test_a[2]"],
        },
        {"id": "PO-C", "families": ["DFF-C"], "selectors": [f"{file}::test_c"], "consumer_selectors": []},
    )
    plan = impact._functional_package_partition(file, nodes, obligations)
    assert {node for package in plan for node in package["collection"]} == set(nodes)
    assert sum(len(package["collection"]) for package in plan) == len(nodes)
    families = {tuple(package["contract_ids"]): tuple(package["collection"]) for package in plan}
    assert families[("PO-A", "PO-B")] == nodes[:3]
    assert families[("PO-C",)] == (nodes[3],)
    assert families[()] == (nodes[4],)
    assert plan == impact._functional_package_partition(file, tuple(reversed(nodes)), tuple(reversed(obligations)))
    partial = impact._functional_package_partition(file, nodes, (obligations[1],))
    group = next(v for v in partial if v["contract_ids"] == ["PO-B"])
    assert tuple(group["collection"]) == nodes[:3]
    assert all(nodes[-1] not in v["collection"] for v in partial if v["contract_ids"])
    import pytest

    with pytest.raises(impact.receipts.ValidationEvidenceUnavailable):
        impact._functional_package_partition(file, nodes, ({"id": "missing", "selectors": [f"{file}::test_absent"]},))


def test_532_functional_package_fixture_isolation_is_explicit(tmp_path):
    import hunter_ci_impact as impact

    from hunter.evidence_intelligence.engineering_context_authority import _capture_dependency_snapshot

    (tmp_path / "tests").mkdir()
    file = "tests/test_contract.py"
    conftest = "tests/conftest.py"
    (tmp_path / file).write_text(
        "import pytest\n@pytest.fixture\ndef local(): return 1\n"
        "def test_a(local): assert local\ndef test_b(): assert True\n"
    )
    (tmp_path / conftest).write_text("import pytest\n@pytest.fixture(autouse=True)\ndef clean(): yield\n")
    snap = _capture_dependency_snapshot(tmp_path, (file, conftest))
    assert impact._functional_fixture_independence(snap, file, {file, conftest})
    reporting = (
        "def pytest_terminal_summary(terminalreporter):\n"
        "    failure = getattr(terminalreporter.config, 'report_status', None)\n"
        "    if failure: terminalreporter.write_line(failure)\n"
    )
    for fixture_source, expected in (
        (reporting, True),
        (reporting + "def helper(request): return getattr(request.module, 'test_a')\n", False),
        (reporting + "def monkeypatch(): return None\n", False),
        ("getattr = custom\n" + reporting, False),
    ):
        (tmp_path / conftest).write_text(fixture_source)
        snap = _capture_dependency_snapshot(tmp_path, (file, conftest))
        assert (
            impact._functional_fixture_independence(snap, file, {file, conftest}, allow_shared_state=True) is expected
        )
    source_cache = {}
    other = "tests/test_other.py"
    support = "tests/support.py"
    sources = {
        file: "def test_a(): assert True\n",
        other: "def test_a(): assert True\n",
        support: "from test_contract import value\n",
        conftest: reporting,
    }
    assert not impact._functional_fixture_independence(
        sources, file, {file, support}, allow_shared_state=True, analysis_cache=source_cache
    )
    assert impact._functional_fixture_independence(
        sources, other, {other, support}, allow_shared_state=True, analysis_cache=source_cache
    )
    # Identical source facts are shared, receiver qualification is not.
    assert len(source_cache) == 3
    assert impact._functional_fixture_independence(
        sources, other, {other, support}, allow_shared_state=True, analysis_cache=source_cache
    )
    assert len(source_cache) == 3
    changed = {**sources, conftest: reporting + "def fixture(request): return request.module\n"}
    assert not impact._functional_fixture_independence(
        changed, other, {other, support}, allow_shared_state=True, analysis_cache=source_cache
    )
    assert len(source_cache) == 4
    (tmp_path / conftest).write_text(
        "import pytest\n@pytest.fixture(scope='module', autouse=True)\ndef shared(): yield\n"
    )
    snap = _capture_dependency_snapshot(tmp_path, (file, conftest))
    assert not impact._functional_fixture_independence(snap, file, {file, conftest})
    (tmp_path / conftest).write_text("import pytest\n@pytest.fixture(scope=get_scope())\ndef unknown(): yield\n")
    snap = _capture_dependency_snapshot(tmp_path, (file, conftest))
    assert not impact._functional_fixture_independence(snap, file, {file, conftest})
    (tmp_path / conftest).write_text("")
    (tmp_path / file).write_text("shared = []\ndef test_a(): shared.append(1)\ndef test_b(): assert shared == [1]\n")
    snap = _capture_dependency_snapshot(tmp_path, (file, conftest))
    assert not impact._functional_fixture_independence(snap, file, {file, conftest})
    (tmp_path / file).write_text("def test_a(): test_b()\ndef test_b(): assert True\n")
    snap = _capture_dependency_snapshot(tmp_path, (file, conftest))
    assert not impact._functional_fixture_independence(snap, file, {file, conftest})


def test_532_functional_source_projection_keeps_only_proved_independent_test_bodies():
    import hunter_ci_impact as impact

    file = "tests/test_contract.py"
    source = "def shared(): return 1\ndef test_a(): assert shared()\ndef test_b(): assert False\n"
    nodes = (f"{file}::test_a",)
    original = impact._functional_test_source_projection(file, source, nodes)
    assert original
    assert (
        impact._functional_test_source_projection(file, source.replace("assert False", "assert True"), nodes)
        == original
    )
    assert impact._functional_test_source_projection(file, source.replace("return 1", "return 2"), nodes) != original
    called = source.replace("assert shared()", "test_b()")
    assert impact._functional_test_source_projection(file, called, nodes) != impact._functional_test_source_projection(
        file, called.replace("assert False", "assert True"), nodes
    )
    assert (
        impact._functional_test_source_projection(
            file, source.replace("assert shared()", "assert open(__file__).read()"), nodes
        )
        is None
    )
    attribute = source.replace("assert shared()", "request.module.test_b()")
    assert impact._functional_test_source_projection(
        file, attribute, nodes
    ) != impact._functional_test_source_projection(file, attribute.replace("assert False", "assert True"), nodes)
    dynamic = source.replace("assert shared()", "request.module.__dict__['test_b']()")
    assert impact._functional_test_source_projection(file, dynamic, nodes) is None
    import ast

    private_helpers = (
        "def _unused(): return 1\n"
        "def _active(): return 2\n"
        "def test_a(): assert _active()\n"
        "def test_b(): assert _unused()\n"
    )

    def projection(text, fixed):
        result = impact._selected_test_source(file, text, nodes, allow_fixed_mutations=fixed)
        assert result is not None
        return ast.dump(result[0], include_attributes=False), result[1]

    assert projection(private_helpers, False) == projection(private_helpers, True)
    assert projection(private_helpers, False) == projection(private_helpers.replace("return 1", "return 3"), True)
    assert projection(private_helpers, False) != projection(private_helpers.replace("return 2", "return 3"), True)


def test_532_lazy_package_exports_preserve_actual_component_dependency_contract():
    from pathlib import Path

    from hunter.evidence_intelligence.engineering_context_authority import (
        _capture_dependency_snapshot,
        _lazy_export_contract,
        _prepared_graph,
        _projected_dependency_inputs,
    )

    root = Path(__file__).resolve().parents[1]
    snapshot = _capture_dependency_snapshot(root)
    graph = _prepared_graph(snapshot)
    automation = "src/hunter/automation/__init__.py"
    evidence = "src/hunter/evidence_intelligence/__init__.py"
    scheduler = "src/hunter/automation/scheduler.py"
    handoff = "src/hunter/automation/n8n_handoff.py"
    state = "src/hunter/automation/issue_agent_state.py"
    eca = "src/hunter/evidence_intelligence/engineering_context_authority.py"
    registry = "docs/DEFECT_REGISTRY.json"
    assert graph.facades[automation]["AutomationScheduler"] == "hunter.automation.scheduler"
    assert graph.facades[evidence]["SmartPromptMachine"] == "hunter.evidence_intelligence.smart_prompt_routing"
    plugins = "src/hunter/plugins/__init__.py"
    plugin_contracts = "src/hunter/plugins/contracts.py"
    plugin_manager = "src/hunter/plugins/manager.py"
    plugin_discovery = "src/hunter/plugins/discovery.py"
    assert graph.facades[plugins] == {
        "PipelineContext": "hunter.plugins.contracts",
        "Plugin": "hunter.plugins.contracts",
        "PluginMetadata": "hunter.plugins.contracts",
        "PluginManager": "hunter.plugins.manager",
        "PluginRegistry": "hunter.plugins.registry",
    }
    consumer = "tests/test_acquisition_engine_sources.py"

    def deps(source):
        result, opaque = _projected_dependency_inputs(graph, consumer, source)
        assert not opaque
        return set(result)

    assert {automation, scheduler} <= deps("from hunter.automation import AutomationScheduler\n")
    assert handoff not in deps("from hunter.automation import AutomationScheduler\n")
    assert {automation, state} <= deps("from hunter.automation.issue_agent_state import canonical_json\n")
    assert handoff not in deps("from hunter.automation.issue_agent_state import canonical_json\n")
    assert {automation, scheduler, handoff} <= deps("import hunter.automation\n")
    assert handoff in deps("import hunter.automation.issue_agent_state\nhunter.automation.N8nPromptAutomationWorker\n")
    assert handoff in deps("import hunter.automation.issue_agent_state\ngetattr(hunter.automation, name)\n")
    assert handoff in deps("from hunter.automation import *\n")
    # The DPM historical Git-source proof needs the parent initializer's
    # bytes, not its lazy runtime exports. Keep every real import above.
    impact_source = "scripts/hunter_ci_impact.py"
    assert graph.facade_requests[impact_source][automation] == frozenset()
    assert impact_source not in graph.reverse.get("src/hunter/automation/runner.py", ())
    assert impact_source not in graph.reverse.get(scheduler, ())
    assert {plugins, plugin_contracts} <= deps("from hunter.plugins.contracts import PipelineContext\n")
    assert plugin_manager not in deps("from hunter.plugins.contracts import PipelineContext\n")
    assert plugin_manager not in deps("from hunter.plugins import PipelineContext\n")
    assert {plugins, plugin_manager} <= deps("from hunter.plugins import PluginManager\n")
    assert plugin_manager in deps("from hunter.plugins import *\n")
    # The actual shared package source must qualify, arbitrary executable
    # initialization must not be interpreted as a lazy export facade.
    raw = dict(snapshot.sources)[automation]
    assert _lazy_export_contract(automation, raw) is not None
    assert _lazy_export_contract(automation, raw + "\nprint('side effect')\n") is None
    forward = {}
    for producer, consumers in graph.reverse.items():
        for path in consumers:
            forward.setdefault(path, set()).add(producer)

    def effective(path):
        seen, pending = {path}, [path]
        while pending:
            current = pending.pop()
            for dep in forward.get(current, ()):
                if dep not in seen:
                    seen.add(dep)
                    pending.append(dep)
        return seen

    assert not {eca, registry} & effective(consumer)
    assert {eca, registry} <= effective("tests/test_agent_fallback_runtime.py")
    # Real independent experimental consumers retain the dynamic Plugin route.
    # The owner-approved canonical ADR amendment removes only the unused call.
    assert plugin_discovery in effective(plugin_manager)
    assert plugin_discovery in effective("src/hunter/pipeline.py")
    # The injected executor is independent; only the default composition
    # in the scheduler consumes the real dynamic pipeline.
    assert plugin_discovery not in effective("src/hunter/automation/execution.py")
    assert plugin_discovery in effective(scheduler)
    assert plugin_discovery not in effective("src/hunter/market_validation/runner.py")
    import os
    import subprocess
    import sys

    subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; from hunter.plugins.contracts import PipelineContext, Plugin, PluginMetadata; "
            "from hunter.plugins.registry import PluginRegistry; "
            "assert 'hunter.plugins.discovery' not in sys.modules; "
            "assert 'hunter.plugins.manager' not in sys.modules; "
            "import hunter.plugins as p; from hunter.plugins import PluginManager; "
            "from hunter.plugins.manager import PluginManager as actual; "
            "assert (p.PipelineContext, p.Plugin, p.PluginMetadata, p.PluginRegistry, p.PluginManager) "
            "== (PipelineContext, Plugin, PluginMetadata, PluginRegistry, actual); "
            "assert 'hunter.plugins.discovery' not in sys.modules; "
            "assert all(name in dir(p) for name in p.__all__)",
        ],
        cwd=root,
        env={**os.environ, "PYTHONPATH": str(root / "src")},
        check=True,
    )


def test_532_canonicalization_transport_has_actual_independent_dependency_boundary():
    import json
    from pathlib import Path

    from hunter.evidence_intelligence.engineering_context_authority import dependency_impact

    root = Path(__file__).resolve().parents[1]
    # Resolve exact boundary identities from the existing registry contract,
    # not from a new path mapping duplicated in this test's source. Otherwise
    # the graph would treat this assertion's path literals as runtime inputs.
    registry = json.loads((root / "docs" / "DEFECT_REGISTRY.json").read_bytes())
    obligations = registry["preventive_obligations"]
    known_selectors = {
        selector for row in obligations for selector in (*row["selectors"], *row.get("consumer_selectors", ()))
    }

    def registered_file(name):
        (path,) = {selector.split("::", 1)[0] for selector in known_selectors if selector.endswith("::" + name)}
        return path

    heavy = registered_file("test_read_only_plan_without_writer_credentials")
    transport = registered_file("test_scoped_canonicalization_plan_is_pending_without_signed_receipt")
    contract = next(row for row in obligations if row["id"] == "PO-532-KNOWLEDGE-RECEIPT-TRANSPORT")
    (support,) = {path for path in contract["changed_paths"] if path.endswith("_test_support.py")}
    limited = dependency_impact(root, (transport,))
    assert transport in limited.affected_paths and heavy not in limited.affected_paths
    assert not limited.unknown_paths
    shared = dependency_impact(root, (support,))
    assert {heavy, transport} <= set(shared.affected_paths)


@pytest.fixture
def full_origin_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    # Only the actual DPM executable admission contracts need the entire
    # tracked candidate surface. They remain real full-tree obligations.
    tracked = tuple(filter(None, subprocess.check_output(["git", "ls-files", "-z"]).decode().split("\0")))
    return _seed_origin(tmp_path, monkeypatch, tracked)


def test_candidate_preventive_failure_diagnostic_is_bounded_and_attributed(tmp_path: Path) -> None:
    """The retired nested writer no longer reformats DPM's authoritative diagnostic."""
    report = tmp_path / "report.xml"
    report.write_text(
        '<testsuite tests="3" failures="2" skipped="1">'
        '<testcase classname="tests.test_contract" name="test_pending"><skipped/></testcase>'
        '<testcase classname="tests.test_contract" name="test_real"><failure message="untrusted raw detail">'
        "tests/test_contract.py:51: AssertionError</failure></testcase>"
        '<testcase classname="tests.test_contract" name="test_foreign"><failure>'
        "../foreign.py:19: AssertionError</failure></testcase></testsuite>"
    )
    outcomes = impact._junit_counts(report, "tests/test_contract.py")["outcomes"]
    rows = {row["name"]: row for row in outcomes}
    assert rows["test_real"]["status"] == "failed" and rows["test_real"]["failure_line"] == 51
    assert rows["test_pending"]["status"] == "skipped" and "failure_line" not in rows["test_pending"]
    assert rows["test_foreign"]["status"] == "failed" and "failure_line" not in rows["test_foreign"]
    wire = json.dumps(outcomes)
    assert len(wire) < 400 and all(value not in wire for value in ("untrusted", "raw detail", "../foreign.py"))


def test_candidate_refuses_missing_committed_preventive_selector(full_origin_repo, tmp_path):
    """The same real canonical DPM executor refuses a missing committed selector."""

    seed = tmp_path / "seed"
    obligations, error = impact.load_obligations(seed)
    assert not error
    selector = next(
        s
        for o in obligations
        for s in o["selectors"]
        if s.startswith("tests/test_issue_575_preventive_obligations.py::")
    )
    _git(["rm", selector.split("::")[0]], cwd=seed)
    _git(["commit", "-qm", "remove mandatory committed selector"], cwd=seed)
    record, code = impact.execute_obligations(
        seed, ({"id": "PO-MISSING", "selectors": (selector,)},), include_consumers=False
    )
    assert code != 0 and record["outcome"] == "blocked" and selector in record["selectors"]


def test_propose_accepts_registry_extension_sharing_preventive_family(full_origin_repo, tmp_path):
    """A second valid obligation in one family remains admitted by canonical DPM."""

    seed = tmp_path / "seed"
    path = seed / "docs/DEFECT_REGISTRY.json"
    registry = json.loads(path.read_text())
    original = next(o for o in registry["preventive_obligations"] if o["id"] == "PO-794-REGISTRY-EXTENSION")
    new_selector = "tests/test_hunter_ci_impact.py::test_consumer_selectors_require_safe_committed_family_evidence"
    registry["preventive_obligations"].append({**original, "id": "PO-900-SHARED-FAMILY", "selectors": [new_selector]})
    pre = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=seed, text=True).strip()
    path.write_text(json.dumps(registry))
    _git(["add", "."], cwd=seed)
    _git(["commit", "-qm", "valid shared-family obligation extension"], cwd=seed)
    post = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=seed, text=True).strip()
    _git(["push", "origin", "main"], cwd=seed)
    obligations, error = impact.load_obligations(seed)
    assert not error and {original["id"], "PO-900-SHARED-FAMILY"} <= {o["id"] for o in obligations}
    selected = impact.registry_contract_obligations(seed, pre, post)
    assert new_selector in {s for o in selected for s in o["selectors"]}
    recorder = ReadOnlyRun()
    result = _read_plan(full_origin_repo, seed, 991, [_observation(991)], recorder)
    assert result["state"] == "PENDING_DELTA"
    _assert_reader_only(recorder)


@pytest.mark.parametrize(
    "case",
    (
        "relocation",
        "supersession",
        "unmapped",
        "old_digest",
        "new_digest",
        "missing_source",
        "live_source",
        "unregistered",
        "lost_obligation",
        "changed_relocation",
    ),
)
def test_532_registry_selector_transition_requires_exact_registered_replacement(tmp_path, case):
    """Actual old/new immutable Git inventory, never a candidate's missing-name assertion."""
    import ast
    import hashlib
    import json
    import subprocess

    import hunter_ci_impact as ci

    def git(*args):
        return subprocess.check_output(
            ("git", *args), cwd=tmp_path, env=ci.repository_independent_environment(), text=True
        ).strip()

    def node_sha(raw):
        return hashlib.sha256(ast.dump(ast.parse(raw).body[0], include_attributes=False).encode()).hexdigest()

    old_file = "tests/test_old_contract.py"
    new_file = "tests/test_new_contract.py"
    old = old_file + "::test_case"
    new = new_file + "::test_case"
    old_source = b"def test_case():\n    assert 2 + 2 == 4\n"
    new_source = (
        b"def test_case():\n    assert 4 == 2 + 2\n" if case in {"supersession", "changed_relocation"} else old_source
    )
    registry = {
        "families": [
            {
                "id": "DFF-MOVE",
                "invariant": "exact original protection",
                "lifecycle": "regression-tested",
                "applicability": {"changed_paths": ["product.py"]},
                "regression_evidence": [old],
            }
        ],
        "preventive_obligations": [
            {
                "id": "PO-MOVE",
                "finding_ids": ["historical-finding"],
                "families": ["DFF-MOVE"],
                "changed_paths": ["product.py"],
                "selectors": [old],
                "consumer_selectors": [],
            }
        ],
    }
    (tmp_path / "docs").mkdir()
    (tmp_path / "tests").mkdir()
    registry_path = tmp_path / "docs/DEFECT_REGISTRY.json"
    registry_path.write_text(json.dumps(registry))
    (tmp_path / old_file).write_bytes(old_source)
    git("init", "-q")
    git("config", "user.name", "fixture")
    git("config", "user.email", "fixture@example.invalid")
    git("config", "commit.gpgsign", "false")
    git("add", ".")
    git("commit", "-qm", "base")
    base = git("rev-parse", "HEAD")
    if case != "live_source":
        (tmp_path / old_file).unlink()
    if case != "missing_source":
        (tmp_path / new_file).write_bytes(new_source)
    registry["families"][0]["regression_evidence"] = [new]
    registry["preventive_obligations"][0]["selectors"] = [new]
    if case == "unregistered":
        registry["families"][0]["regression_evidence"] = ["tests/test_other.py::test_other"]
        registry["preventive_obligations"][0]["selectors"] = ["tests/test_other.py::test_other"]
    if case == "lost_obligation":
        registry["preventive_obligations"][0]["id"] = "PO-DIFFERENT"
    if case != "unmapped":
        registry["selector_transitions"] = [
            {
                "source": old,
                "source_sha256": ["0" * 64 if case == "old_digest" else node_sha(old_source)],
                "kind": "supersession" if case == "supersession" else "relocation",
                "successors": {new: "0" * 64 if case == "new_digest" else node_sha(new_source)},
                "reason": "exact source transfer or reviewed contract supersession; successor execution required",
            }
        ]
    registry_path.write_text(json.dumps(registry))
    git("add", ".")
    git("commit", "-qm", "candidate transition")
    head = git("rev-parse", "HEAD")
    if case in {"relocation", "supersession", "unmapped"}:
        # A dirty working tree cannot substitute for either immutable source.
        (tmp_path / new_file).write_bytes(b"def test_case():\n    assert False\n")
        selected = ci.registry_contract_obligations(tmp_path, base, head)
        names = {name for row in selected for name in row["selectors"]}
        inventory = ci.exact_coverage_inventory(tmp_path, base, head, ("product.py",), ())
        assert new in names
        if case == "unmapped":
            assert old in names
            assert inventory["families"]["DFF-MOVE"]["removed"] is True
            assert "selector_transition_witness" not in inventory
        else:
            assert old not in names
            assert inventory["families"]["DFF-MOVE"]["required_selectors"] == [new]
            assert inventory["families"]["DFF-MOVE"]["removed"] is False
            assert inventory["obligations"]["PO-MOVE"]["removed"] is False
            assert inventory["selector_transition_witness"]["count"] == 1
            # Later identical registry generations retain historical knowledge,
            # without demanding the already retired test reappear.
            assert ci.registry_contract_obligations(tmp_path, head, head) == ()
    else:
        with pytest.raises(ValueError, match="selector transition|selector relocation"):
            ci.registry_contract_obligations(tmp_path, base, head)
        with pytest.raises(ValueError, match="selector transition|selector relocation"):
            ci.exact_coverage_inventory(tmp_path, base, head, ("product.py",), ())


def test_532_literal_command_projection_retains_parser_and_rejects_unknown_receivers():
    import ast

    selected = ast.parse("from demo import main\nmain(['rank'])")
    assert impact._literal_subcommand_calls(selected, "main") == ("rank",)
    assert impact._literal_subcommand_calls(ast.parse("main(argv)"), "main") is None
    source = """
import argparse
def main(argv):
    parser = argparse.ArgumentParser(prog='demo')
    sub = parser.add_subparsers(dest='command')
    sub.add_parser('rank')
    sub.add_parser('plugin')
    args = parser.parse_args(argv)
    if args.command == 'plugin':
        from demo_plugins import dynamic
        return dynamic()
    if args.command == 'rank':
        return 3
    return 0
"""
    tree = impact._functional_module_source(source, ["main"], literal_commands={"main": ["rank"]})
    assert tree is not None
    rendered = ast.unparse(tree)
    assert "sub.add_parser('plugin')" in rendered and "parser.parse_args(argv)" in rendered
    assert "demo_plugins" not in rendered and "return 3" in rendered
    independent_helper = source + "\ndef helper():\n    return 7\n"
    joint = impact._functional_module_source(
        independent_helper, ["main", "helper"], literal_commands={"main": ["rank"]}
    )
    assert joint is not None
    assert "return 7" in ast.unparse(joint) and "demo_plugins" not in ast.unparse(joint)
    assert (
        impact._functional_module_source(
            independent_helper.replace("return 7", "return main(['plugin'])"),
            ["main", "helper"],
            literal_commands={"main": ["rank"]},
        )
        is None
    )
    assert (
        impact._functional_module_source(
            source.replace("sub.add_parser('plugin')", "other.add_parser('plugin')"),
            ["main"],
            literal_commands={"main": ["rank"]},
        )
        is None
    )
    assert (
        impact._functional_module_source(
            source.replace("sub.add_parser('rank')", "sub.add_parser('rank', custom=callback)"),
            ["main"],
            literal_commands={"main": ["rank"]},
        )
        is None
    )


def test_532_management_reference_requires_positive_nonreading_contract(tmp_path):
    import ast

    path = ".hunter/pre-ready-hostile-review.json"
    assert impact._identifier_only_metadata_reference(ast.parse(f"REVIEW = {path!r}"), path) == {"REVIEW"}
    assert (
        impact._identifier_only_metadata_reference(ast.parse(f"assert observed == {{{path!r}}}"), path) == frozenset()
    )
    assert (
        impact._identifier_only_metadata_reference(
            ast.parse(f"assert observed == {{{path!r}}}\nopen({path!r}).read()"), path
        )
        is None
    )
    assert (
        impact._identifier_only_metadata_reference(ast.parse(f"REVIEW = {path!r}\nopen(REVIEW).read()"), path) is None
    )
    assert (
        impact._identifier_only_metadata_reference(
            ast.parse(f"REVIEW = {path!r}\nraw = Path(REVIEW).read_bytes()"), path
        )
        is None
    )

    from hunter.evidence_intelligence.engineering_context_authority import (
        _capture_dependency_snapshot,
        _prepared_graph,
    )

    # A real Registry change is not a body change for a proved identifier-only
    # consumer. Both full registries validate; a reader and malformed registry
    # remain fail closed. Signed manifest/coverage equality is separately
    # required by IncrementalValidation.reuse before this resolver is called.
    registry_path = "docs/DEFECT_REGISTRY.json"
    identifier = "tests/test_identifier.py"
    reader = "tests/test_reader.py"
    (tmp_path / "docs").mkdir()
    (tmp_path / "tests").mkdir()
    (tmp_path / identifier).write_text(
        f"def test_identifier():\n    assert {{'docs/DEFECT_REGISTRY.json'}} == {{{registry_path!r}}}\n"
    )
    (tmp_path / reader).write_text(
        f"from pathlib import Path\ndef test_reader():\n    assert Path({registry_path!r}).read_text()\n"
    )
    registry = tmp_path / registry_path
    registry.write_text(json.dumps({"families": [], "preventive_obligations": []}))
    _init_obligation_repo(tmp_path)

    def commit():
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
                "registry change",
            ],
            cwd=tmp_path,
            check=True,
        )
        return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=tmp_path, text=True).strip()

    source = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=tmp_path, text=True).strip()
    selector = identifier + "::test_identifier"
    valid = {
        "families": [
            {
                "id": "DFF-A",
                "invariant": "real invariant",
                "lifecycle": "regression-tested",
                "prevention": {"boundary": "review"},
                "applicability": {"changed_paths": [identifier]},
                "regression_evidence": [selector],
            }
        ],
        "preventive_obligations": [
            {
                "id": "PO-A",
                "finding_ids": ["one"],
                "families": ["DFF-A"],
                "changed_paths": [identifier],
                "selectors": [selector],
            }
        ],
    }
    registry.write_text(json.dumps(valid))
    head = commit()
    snapshot = _capture_dependency_snapshot(tmp_path)
    prepared = (snapshot, _prepared_graph(snapshot))
    cache = {}
    assert impact._local_metadata_equivalent(
        tmp_path,
        prepared,
        source,
        head,
        registry_path,
        {},
        {registry_path: "", identifier: ""},
        cache,
    )
    assert not impact._local_metadata_equivalent(
        tmp_path,
        prepared,
        source,
        head,
        registry_path,
        {},
        {registry_path: "", reader: ""},
        cache,
    )
    registry.write_text(json.dumps({"families": [], "preventive_obligations": valid["preventive_obligations"]}))
    invalid = commit()
    snapshot = _capture_dependency_snapshot(tmp_path)
    assert not impact._local_metadata_equivalent(
        tmp_path,
        (snapshot, _prepared_graph(snapshot)),
        head,
        invalid,
        registry_path,
        {},
        {registry_path: "", identifier: ""},
        cache,
    )


def test_532_exact_git_retirement_uses_signed_package_input_boundary(tmp_path):
    from hunter.evidence_intelligence.engineering_context_authority import (
        _build_dependency_graph,
        _capture_dependency_snapshot,
    )

    (tmp_path / "scripts").mkdir()
    (tmp_path / "tests").mkdir()
    obsolete = "scripts/obsolete.py"
    test = "tests/test_independent.py"
    (tmp_path / obsolete).write_text("value = 1\n")
    (tmp_path / test).write_text("def test_independent(): assert True\n")
    _init_obligation_repo(tmp_path)

    def git(*args):
        return subprocess.check_output(["git", *args], cwd=tmp_path, text=True).strip()

    source = git("rev-parse", "HEAD")
    old_test = git("ls-tree", source, test).split("\t")[0]
    old_obsolete = git("ls-tree", source, obsolete).split("\t")[0]
    git("rm", obsolete)
    git(
        "-c",
        "user.name=Fixture",
        "-c",
        "user.email=fixture@example.invalid",
        "-c",
        "commit.gpgsign=false",
        "commit",
        "-qm",
        "retire producer",
    )
    head = git("rev-parse", "HEAD")
    snap = _capture_dependency_snapshot(tmp_path)
    graph = _build_dependency_graph(snap)
    affected, unknown = impact._local_preventive_delta(tmp_path, (snap, graph), source, head)
    assert not unknown and test in affected
    current_inputs = {test: old_test}
    manifest = {
        "test_file": test,
        "collection": [test + "::test_independent"],
        "_prior_manifest": {},
        "_projection_cache": {},
        "_prior_inputs": current_inputs,
        "_current_inputs": current_inputs,
    }
    assert impact._local_functional_package_delta(tmp_path, (snap, graph), source, head, manifest)
    # An authentic removed producer in the prior input must refuse even with
    # a fabricated narrow projection descriptor or globally equal HEAD fields.
    manifest["_prior_inputs"] = {**current_inputs, obsolete: old_obsolete}
    manifest["source_projections"] = {test: {"kind": "selected-test", "sha256": "0" * 64}}
    assert not impact._local_functional_package_delta(tmp_path, (snap, graph), source, head, manifest)


def test_532_fixed_namespace_reads_do_not_hide_dynamic_object_access():
    source = """
import argparse
def main(argv):
    parser = argparse.ArgumentParser(prog='demo')
    sub = parser.add_subparsers(dest='command')
    info = sub.add_parser('status')
    info.add_argument('--detail')
    sub.add_parser('plugin')
    args = parser.parse_args(argv)
    if args.command == 'plugin':
        from demo_plugins import dynamic
        return dynamic()
    if args.command == 'status':
        return status(args)
    return 0
def status(args):
    return getattr(args, 'detail', None)
"""
    assert impact._functional_module_source(source, ["main"], literal_commands={"main": ["status"]}) is not None
    assert (
        impact._functional_module_source(
            source.replace("getattr(args, 'detail', None)", "getattr(args, name, None)"),
            ["main"],
            literal_commands={"main": ["status"]},
        )
        is None
    )
    assert (
        impact._functional_module_source(
            source.replace(
                "return getattr(args, 'detail', None)", "external(args)\n    return getattr(args, 'detail', None)"
            ),
            ["main"],
            literal_commands={"main": ["status"]},
        )
        is None
    )
    assert (
        impact._functional_module_source(
            source.replace(
                "return getattr(args, 'detail', None)", "args = foreign()\n    return getattr(args, 'detail', None)"
            ),
            ["main"],
            literal_commands={"main": ["status"]},
        )
        is None
    )


def test_532_record_signing_source_relocation_is_exact_and_fail_closed(tmp_path, monkeypatch):
    from hunter.evidence_intelligence.engineering_context_authority import _capture_dependency_snapshot, _prepared_graph

    old_module = "src/hunter/automation/issue_agent_state.py"
    neutral = "src/hunter/record_signing.py"
    consumer = "src/hunter/onchain/evidence.py"
    test = "tests/test_onchain_consumer.py"
    exact = (Path(impact.__file__).resolve().parents[1] / neutral).read_text()
    for path in (old_module, consumer, test):
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
    (tmp_path / old_module).write_text(exact + "\n\ndef unrelated_controller(): return 'controller'\n")
    peer = "src/hunter/onchain/repository.py"
    (tmp_path / peer).write_text(
        "def helper():\n    from hunter.automation.issue_agent_state import sign_record\n    return sign_record\nclass OnChainRepository: pass\n"
    )
    body = (
        "def encode(value):\n"
        "    from hunter.automation.issue_agent_state import canonical_json\n"
        "    from hunter.onchain.repository import OnChainRepository\n"
        "    return canonical_json(value)\n"
    )
    redirected = body.replace(
        "    from hunter.automation.issue_agent_state import canonical_json\n"
        "    from hunter.onchain.repository import OnChainRepository\n",
        "    from hunter.onchain.repository import OnChainRepository\n"
        "    from hunter.record_signing import canonical_json\n",
    )
    (tmp_path / consumer).write_text(body)
    (tmp_path / test).write_text(
        "from hunter.onchain.evidence import encode\ndef test_example(): assert encode({'x': 1}) == b'{\"x\":1}'\n"
    )
    _init_obligation_repo(tmp_path)

    def git(*args):
        return subprocess.check_output(["git", *args], cwd=tmp_path, text=True).strip()

    def entry(revision, path):
        return git("ls-tree", revision, "--", path).split("\t")[0]

    def commit(message):
        git("add", ".")
        git(
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-qm",
            message,
        )
        return git("rev-parse", "HEAD")

    source = git("rev-parse", "HEAD")
    old = {name: entry(source, name) for name in (old_module, consumer, peer, test)}
    monkeypatch.setattr(impact, "_RECORD_SIGNING_SOURCE_BLOB", old[old_module], raising=False)
    (tmp_path / neutral).write_text(exact)
    (tmp_path / consumer).write_text(redirected)
    (tmp_path / peer).write_text(
        (tmp_path / peer).read_text().replace("hunter.automation.issue_agent_state", "hunter.record_signing")
    )
    head = commit("exact relocation")

    def proof(head):
        snap = _capture_dependency_snapshot(tmp_path)
        graph = _prepared_graph(snap)
        new = {name: entry(head, name) for name in (neutral, consumer, peer, test)}
        manifest = {
            "test_file": test,
            "collection": [test + "::test_example"],
            "_prior_manifest": {},
            "_projection_cache": {},
            "_prior_inputs": old,
            "_current_inputs": new,
        }
        return impact._local_functional_package_delta(tmp_path, (snap, graph), source, head, manifest)

    assert proof(head)
    (tmp_path / neutral).write_text(exact.replace("sort_keys=True", "sort_keys=False"))
    assert not proof(commit("changed canonical signing data"))
    (tmp_path / neutral).write_text(exact)
    (tmp_path / consumer).write_text(
        body.replace("hunter.automation.issue_agent_state", "hunter.record_signing").replace(
            "canonical_json(value)", "canonical_json({})"
        )
    )
    assert not proof(commit("changed consumer behavior"))
