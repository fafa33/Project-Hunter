from __future__ import annotations

import os
import sys
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace

import hunter_pr_preflight
import hunter_pre_push
import pytest

ROOT = Path(__file__).resolve().parents[1]
HEAD_A = "a" * 40
HEAD_B = "b" * 40


def _update(
    sha: str = HEAD_A, *, local_ref: str = "refs/heads/feature", remote_ref: str = "refs/heads/feature"
) -> list[str]:
    return [f"{local_ref} {sha} {remote_ref} {hunter_pre_push.ZERO_SHA}\n"]


def _stub_issue_412_boundaries(monkeypatch) -> None:
    """Neutralise the Issue #412 provenance and receipt checks for this fixture.

    Both are enforced by ``enforce_pre_push`` and both have their own regressions
    in tests/test_issue_412_prevention_gate.py. Stubbing them here keeps each
    fixture below on the exact-head/clean-tree/preflight contract it was written
    for, instead of turning every one of them into an end-to-end git fixture.
    """

    monkeypatch.setattr(hunter_pre_push, "_repository_from_remotes", lambda: "fafa33/Project-Hunter")
    monkeypatch.setattr(
        hunter_pre_push, "_run_hgcc_contract_check", lambda _repo: SimpleNamespace(returncode=0, stderr="")
    )
    monkeypatch.setattr(hunter_pre_push, "_validate_writer_provenance", lambda _head: None)
    monkeypatch.setattr(hunter_pre_push.provenance, "check_publish_range", lambda *_args: None)
    monkeypatch.setattr(hunter_pre_push, "_validate_receipt_freshness", lambda _head: None)
    monkeypatch.setattr(hunter_pre_push, "_run_preventive_obligations", lambda _head, **_kwargs: 0)
    monkeypatch.setattr(hunter_pre_push, "report_pre_ready_review_state", lambda _head, _updates: None)
    monkeypatch.setattr(hunter_pre_push, "require_current_review_request_if_present", lambda _head, _updates: None)


def test_pre_push_blocks_known_deterministic_failure_before_network_push(monkeypatch, tmp_path) -> None:
    def fake_git(*args: str) -> str:
        if args == ("rev-parse", "--show-toplevel"):
            return str(tmp_path)
        if args == ("rev-parse", "HEAD"):
            return HEAD_A
        if args == ("status", "--porcelain=v1", "--untracked-files=normal"):
            return ""
        raise AssertionError(args)

    monkeypatch.setattr(hunter_pre_push, "_run_git", fake_git)
    monkeypatch.setattr(hunter_pre_push.os, "chdir", lambda _path: None)
    _stub_issue_412_boundaries(monkeypatch)
    monkeypatch.setattr(hunter_pre_push, "_select_preflight_mode", lambda _head: hunter_pre_push.NORMAL_MODE)
    monkeypatch.setattr(hunter_pre_push, "_run_push_safety_lane", lambda: 7)

    assert hunter_pre_push.enforce_pre_push(_update()) == 7


def test_pre_push_blocks_when_applicable_preventive_obligations_fail(monkeypatch, tmp_path) -> None:
    def fake_git(*args: str) -> str:
        if args == ("rev-parse", "--show-toplevel"):
            return str(tmp_path)
        if args == ("rev-parse", "HEAD"):
            return HEAD_A
        if args == ("status", "--porcelain=v1", "--untracked-files=normal"):
            return ""
        raise AssertionError(args)

    monkeypatch.setattr(hunter_pre_push, "_run_git", fake_git)
    monkeypatch.setattr(hunter_pre_push.os, "chdir", lambda _path: None)
    _stub_issue_412_boundaries(monkeypatch)
    monkeypatch.setattr(hunter_pre_push, "_select_preflight_mode", lambda _head: hunter_pre_push.NORMAL_MODE)
    monkeypatch.setattr(hunter_pre_push, "_run_preventive_obligations", lambda _head, **_kwargs: 9)
    monkeypatch.setattr(hunter_pre_push, "_run_push_safety_lane", lambda: 0)

    assert hunter_pre_push.enforce_pre_push(_update()) == 9


def test_pre_push_proof_for_commit_a_cannot_authorize_commit_b(monkeypatch, tmp_path) -> None:
    def fake_git(*args: str) -> str:
        if args == ("rev-parse", "--show-toplevel"):
            return str(tmp_path)
        if args == ("rev-parse", "HEAD"):
            return HEAD_A
        if args == ("status", "--porcelain=v1", "--untracked-files=normal"):
            return ""
        raise AssertionError(args)

    monkeypatch.setattr(hunter_pre_push, "_run_git", fake_git)
    monkeypatch.setattr(hunter_pre_push.os, "chdir", lambda _path: None)
    _stub_issue_412_boundaries(monkeypatch)

    with pytest.raises(RuntimeError, match="exact HEAD"):
        hunter_pre_push.enforce_pre_push(_update(HEAD_B))


def test_non_branch_source_refspec_targeting_remote_branch_cannot_bypass_exact_head(monkeypatch, tmp_path) -> None:
    def fake_git(*args: str) -> str:
        if args == ("rev-parse", "--show-toplevel"):
            return str(tmp_path)
        if args == ("rev-parse", "HEAD"):
            return HEAD_A
        if args == ("status", "--porcelain=v1", "--untracked-files=normal"):
            return ""
        raise AssertionError(args)

    monkeypatch.setattr(hunter_pre_push, "_run_git", fake_git)
    monkeypatch.setattr(hunter_pre_push.os, "chdir", lambda _path: None)
    _stub_issue_412_boundaries(monkeypatch)

    with pytest.raises(RuntimeError, match="exact HEAD"):
        hunter_pre_push.enforce_pre_push(_update(HEAD_B, local_ref=HEAD_B, remote_ref="refs/heads/feature"))


def test_pre_push_rejects_dirty_tree_before_preflight(monkeypatch, tmp_path) -> None:
    def fake_git(*args: str) -> str:
        if args == ("rev-parse", "--show-toplevel"):
            return str(tmp_path)
        if args == ("rev-parse", "HEAD"):
            return HEAD_A
        if args == ("status", "--porcelain=v1", "--untracked-files=normal"):
            return " M src/hunter/example.py"
        raise AssertionError(args)

    monkeypatch.setattr(hunter_pre_push, "_run_git", fake_git)
    monkeypatch.setattr(hunter_pre_push.os, "chdir", lambda _path: None)
    _stub_issue_412_boundaries(monkeypatch)

    with pytest.raises(RuntimeError, match="working tree must be clean"):
        hunter_pre_push.enforce_pre_push(_update())


def test_pre_push_rechecks_head_after_successful_preflight(monkeypatch, tmp_path) -> None:
    head_reads = iter((HEAD_A, HEAD_B))

    def fake_git(*args: str) -> str:
        if args == ("rev-parse", "--show-toplevel"):
            return str(tmp_path)
        if args == ("rev-parse", "HEAD"):
            return next(head_reads)
        if args == ("status", "--porcelain=v1", "--untracked-files=normal"):
            return ""
        raise AssertionError(args)

    monkeypatch.setattr(hunter_pre_push, "_run_git", fake_git)
    monkeypatch.setattr(hunter_pre_push.os, "chdir", lambda _path: None)
    _stub_issue_412_boundaries(monkeypatch)
    monkeypatch.setattr(hunter_pre_push, "_select_preflight_mode", lambda _head: hunter_pre_push.NORMAL_MODE)
    monkeypatch.setattr(hunter_pre_push, "_run_push_safety_lane", lambda: 0)

    assert hunter_pre_push.enforce_pre_push(_update()) == 2


def test_tests_first_marker_selects_same_supported_mode_as_hosted_preflight(monkeypatch) -> None:
    monkeypatch.setattr(hunter_pre_push, "_committed_marker", lambda _head: "tests-first-red\n")

    assert hunter_pre_push._select_preflight_mode(HEAD_A) == hunter_pre_push.TESTS_FIRST_RED_MODE
    assert hunter_pre_push._preflight_command(hunter_pre_push.TESTS_FIRST_RED_MODE) == (
        "python",
        "scripts/hunter_pr_preflight.py",
        "--mode",
        "tests-first-red",
    )


def test_invalid_tests_first_marker_fails_closed(monkeypatch) -> None:
    monkeypatch.setattr(hunter_pre_push, "_committed_marker", lambda _head: "normal\n")

    with pytest.raises(RuntimeError, match="exactly tests-first-red"):
        hunter_pre_push._select_preflight_mode(HEAD_A)


def test_local_only_ignored_mode_marker_cannot_authorize_tests_first_red(monkeypatch, tmp_path) -> None:
    marker = tmp_path / ".hunter-preflight-mode"
    marker.write_text("tests-first-red\n", encoding="utf-8")
    monkeypatch.setattr(hunter_pre_push, "MODE_MARKER", marker)
    monkeypatch.setattr(hunter_pre_push, "_committed_marker", lambda _head: None)

    assert hunter_pre_push._select_preflight_mode(HEAD_A) == hunter_pre_push.NORMAL_MODE


def test_repository_hook_is_executable_and_calls_canonical_enforcer() -> None:
    hook = ROOT / ".githooks" / "pre-push"
    assert os.access(hook, os.X_OK)
    text = hook.read_text(encoding="utf-8")
    assert "python scripts/hunter_pre_push.py" in text


def test_normal_mode_runs_the_push_safety_lane_rather_than_the_full_repository_suite() -> None:
    """Issue #415: the full lane is the hosted boundary's proof, not this one's.

    The canonical command spelling is unchanged -- normal mode still means the
    same seven gates wherever it is invoked. What changed is that the push
    boundary no longer invokes it, because re-proving the whole repository here
    established nothing candidate admission did not already require.
    """
    assert hunter_pre_push._preflight_command(hunter_pre_push.NORMAL_MODE) == (
        "python",
        "scripts/hunter_pr_preflight.py",
        "--mode",
        "normal",
    )
    assert hunter_pre_push._lane_label(hunter_pre_push.NORMAL_MODE) == "push-safety lane"
    assert hunter_pr_preflight.PYTEST_GATE not in hunter_pr_preflight.PUSH_SAFETY_GATES


def test_pre_push_still_blocks_every_pre_network_rewrite_defect(monkeypatch, tmp_path) -> None:
    """The checks that are only repairable by rewriting history all still run.

    Each one is stubbed to fire in turn, so this fails if any of them stops
    being reached from the boundary rather than merely stops failing.
    """
    order: list[str] = []

    def fake_git(*args: str) -> str:
        if args == ("rev-parse", "--show-toplevel"):
            return str(tmp_path)
        if args == ("rev-parse", "HEAD"):
            return HEAD_A
        if args == ("status", "--porcelain=v1", "--untracked-files=normal"):
            return ""
        raise AssertionError(args)

    monkeypatch.setattr(hunter_pre_push, "_run_git", fake_git)
    monkeypatch.setattr(hunter_pre_push.os, "chdir", lambda _path: None)

    def failing(name: str) -> Callable[[str], None]:
        def check(_head: str) -> None:
            order.append(name)
            raise RuntimeError(name)

        return check

    monkeypatch.setattr(
        hunter_pre_push.provenance,
        "check_publish_range",
        lambda *_args: (_ for _ in ()).throw(RuntimeError("publish provenance")),
    )
    with pytest.raises(RuntimeError, match="publish provenance"):
        hunter_pre_push.enforce_pre_push(_update())
    monkeypatch.setattr(hunter_pre_push.provenance, "check_publish_range", lambda *_args: None)
    monkeypatch.setattr(hunter_pre_push, "_validate_receipt_freshness", failing("_validate_receipt_freshness"))
    with pytest.raises(RuntimeError, match="_validate_receipt_freshness"):
        hunter_pre_push.enforce_pre_push(_update())

    assert order == ["_validate_receipt_freshness"]


def test_hook_installer_owns_repository_hooks_path() -> None:
    text = (ROOT / "scripts" / "install_hunter_git_hooks.py").read_text(encoding="utf-8")
    assert 'HOOKS_PATH = ".githooks"' in text
    assert '"git", "config", "core.hooksPath", HOOKS_PATH' in text


def test_require_current_review_request_if_present_is_intentionally_a_no_op() -> None:
    """DFF-031 correction: this function has never blocked a push, by design.

    Every other reference to this function in the test suite stubs it out, so
    nothing ever exercised its real body -- which is how DEFECT_REGISTRY.json
    carried a false "blocked at pre-push" claim for it since PR #485. Blocking
    here would also contradict this module's own stated boundary (module
    docstring: it owns only defects a history rewrite would be needed to fix
    after publication; a stale review request is always forward-fixable by an
    ordinary next commit, so it belongs to the downstream content-binding
    check in hunter_pre_ready_review.verify_review_request, not here). This
    locks the honest contract down so a future registry entry cannot silently
    overclaim it again.
    """
    hunter_pre_push.require_current_review_request_if_present("a" * 40, [])


def test_repository_derivation_prefers_canonical_upstream_over_the_fork(monkeypatch) -> None:
    """Fork workflow: origin names the fork, upstream the canonical base.

    Governing Issue criteria are read from the base repository the pull request
    targets (the one hosted Candidate Admission reads from). In a fork workflow
    that is the upstream remote, never the fork that happens to be ``origin``.
    """

    def fake_git(*args: str) -> str:
        if args == ("config", "--get", "remote.origin.url"):
            return "git@github.com:fafa33/Project-Hunter-Fork.git"
        if args == ("config", "--get", "remote.upstream.url"):
            return "https://github.com/fafa33/Project-Hunter.git"
        raise AssertionError(args)

    monkeypatch.setattr(hunter_pre_push, "_run_git", fake_git)

    assert hunter_pre_push._repository_from_remotes() == "fafa33/Project-Hunter"


def test_repository_derivation_falls_back_to_origin_in_a_direct_clone(monkeypatch) -> None:
    """No fork: origin names the canonical repository and is the only remote."""

    def fake_git(*args: str) -> str:
        if args == ("config", "--get", "remote.origin.url"):
            return "https://github.com/fafa33/Project-Hunter.git"
        raise RuntimeError("remote.upstream does not exist")

    monkeypatch.setattr(hunter_pre_push, "_run_git", fake_git)

    assert hunter_pre_push._repository_from_remotes() == "fafa33/Project-Hunter"


def test_pre_push_safety_lane_runs_aggregate_execution_and_reports_multiple_failures(monkeypatch, tmp_path) -> None:
    calls: list[tuple[str, ...]] = []

    def fake_git(*args: str) -> str:
        if args == ("rev-parse", "--show-toplevel"):
            return str(tmp_path)
        if args == ("rev-parse", "HEAD"):
            return HEAD_A
        if args == ("status", "--porcelain=v1", "--untracked-files=normal"):
            return ""
        raise AssertionError(args)

    def fake_run(command, capture_output=False, text=False, check=False, timeout=None):
        cmd = tuple(command)
        calls.append(cmd)
        if "ruff" in cmd:
            return SimpleNamespace(returncode=1, stdout="", stderr="ruff error")
        if "black" in cmd:
            return SimpleNamespace(returncode=1, stdout="", stderr="black diff")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(hunter_pre_push, "_run_git", fake_git)
    monkeypatch.setattr(hunter_pre_push.os, "chdir", lambda _path: None)
    _stub_issue_412_boundaries(monkeypatch)
    monkeypatch.setattr(hunter_pre_push, "_select_preflight_mode", lambda _head: hunter_pre_push.NORMAL_MODE)
    monkeypatch.setattr(hunter_pr_preflight.subprocess, "run", fake_run)
    monkeypatch.setattr(
        hunter_pr_preflight,
        "_run_bounded_posix_gate",
        lambda command, timeout_seconds: fake_run(command, timeout=timeout_seconds),
    )

    exit_code = hunter_pre_push.enforce_pre_push(_update())

    assert exit_code != 0
    # Every independent gate in PUSH_SAFETY_GATES was executed despite ruff failing
    assert len([cmd for cmd in calls if cmd[0] != "git"]) == len(hunter_pr_preflight.PUSH_SAFETY_GATES)
    # Full repository Pytest was NOT executed in push safety
    assert not any("pytest" in cmd for cmd in calls)


def test_unsigned_candidate_safety_keeps_exact_head_and_gates_without_publication_authority(
    monkeypatch, tmp_path
) -> None:
    calls: list[str] = []

    def git(*args: str) -> str:
        if args == ("rev-parse", "--show-toplevel"):
            return str(tmp_path)
        if args == ("rev-parse", "HEAD"):
            return HEAD_A
        if args == ("status", "--porcelain=v1", "--untracked-files=normal"):
            return ""
        raise AssertionError(args)

    monkeypatch.setattr(hunter_pre_push, "_run_git", git)
    monkeypatch.setattr(hunter_pre_push.os, "chdir", lambda _path: None)
    monkeypatch.setattr(hunter_pre_push, "_select_preflight_mode", lambda _head: hunter_pre_push.NORMAL_MODE)

    def successful_safety() -> int:
        calls.append("safety")
        return 0

    monkeypatch.setattr(hunter_pre_push, "_run_push_safety_lane", successful_safety)
    monkeypatch.setattr(hunter_pre_push, "_run_preventive_obligations", lambda _head, **_kwargs: 0)
    monkeypatch.setattr(
        hunter_pre_push, "_validate_writer_provenance", lambda _head: pytest.fail("unsigned provenance")
    )
    monkeypatch.setattr(hunter_pre_push, "_validate_receipt_freshness", lambda _head: pytest.fail("receipt"))
    monkeypatch.setattr(hunter_pre_push, "_run_hgcc_contract_check", lambda _repo: pytest.fail("GitHub API"))
    assert hunter_pre_push.enforce_credential_free_candidate_safety(_update()) == 0
    assert calls == ["safety"]
    with pytest.raises(RuntimeError, match="exact HEAD"):
        hunter_pre_push.enforce_credential_free_candidate_safety(_update(HEAD_B))
    with pytest.raises(RuntimeError, match="exactly one branch update"):
        hunter_pre_push.enforce_credential_free_candidate_safety(_update() + _update())
    monkeypatch.setattr(hunter_pre_push, "_select_preflight_mode", lambda _head: hunter_pre_push.TESTS_FIRST_RED_MODE)
    with pytest.raises(RuntimeError, match="tests-first-red"):
        hunter_pre_push.enforce_credential_free_candidate_safety(_update())


def test_unsigned_candidate_safety_fails_closed_on_gate_failure(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(
        hunter_pre_push,
        "_run_git",
        lambda *a: (
            str(tmp_path) if a == ("rev-parse", "--show-toplevel") else HEAD_A if a == ("rev-parse", "HEAD") else ""
        ),
    )
    monkeypatch.setattr(hunter_pre_push.os, "chdir", lambda _path: None)
    monkeypatch.setattr(hunter_pre_push, "_select_preflight_mode", lambda _head: hunter_pre_push.NORMAL_MODE)
    monkeypatch.setattr(hunter_pre_push, "_run_push_safety_lane", lambda: 7)
    assert hunter_pre_push.enforce_credential_free_candidate_safety(_update()) == 7


def test_push_safety_gates_are_bounded_and_black_matches_trusted_contract(monkeypatch: pytest.MonkeyPatch) -> None:
    observed = {}

    def capture(gates, **kwargs):
        observed["gates"] = gates
        observed["timeout"] = kwargs.get("timeout_seconds")
        observed["parallel_workers"] = kwargs.get("parallel_workers")
        return 0, {"overall_outcome": "passed", "gates": []}

    monkeypatch.setattr(hunter_pr_preflight, "run_aggregate_gates", capture)
    assert hunter_pre_push._run_push_safety_lane() == 0
    assert observed["timeout"] == 180
    black = dict(observed["gates"])["Black"]
    assert black == ("black", "--check", "--diff", "--workers", "4", ".")
    assert dict(hunter_pr_preflight.PUSH_SAFETY_GATES)["Black"] == ("black", "--check", "--diff", ".")


@pytest.fixture(autouse=True)
def _avoid_host_temp_in_mocked_push_tests(monkeypatch: pytest.MonkeyPatch) -> None:
    # Tests mock a repository under pytest's temporary directory; this is
    # intentionally not a production worktree.
    monkeypatch.setattr(hunter_pre_push, "_macos_temporary_roots", lambda: (Path("/private/tmp"),))


# --- Issue #577: never push from a worktree macOS may purge --------------------------------------------------


@pytest.fixture
def layout(tmp_path: Path) -> tuple[Path, Path, Path]:
    base = tmp_path.resolve()
    shared = base / "shared"
    shared.mkdir()
    shared.chmod(0o1777)  # what macOS's system temporary directory is: world-writable + sticky
    persistent = base / "home" / "hunter-wt-577"
    persistent.mkdir(parents=True)
    return base, shared, persistent


@pytest.mark.parametrize("depth", [(), ("wt",), ("a", "b", "wt")])
def test_a_darwin_worktree_under_a_shared_temporary_directory_is_refused(
    layout: tuple[Path, Path, Path], depth: tuple[str, ...]
) -> None:
    base, shared, _ = layout
    worktree = shared.joinpath(*depth)
    worktree.mkdir(parents=True, exist_ok=True)
    with pytest.raises(RuntimeError, match="purge-managed temporary directory"):
        hunter_pre_push._require_persistent_worktree(worktree, platform="darwin", temporary_roots=(shared,))


def test_a_persistent_darwin_worktree_is_accepted(layout: tuple[Path, Path, Path]) -> None:
    base, shared, persistent = layout
    hunter_pre_push._require_persistent_worktree(persistent, platform="darwin", temporary_roots=(shared,))


def test_persistent_shared_sticky_directory_is_accepted(layout: tuple[Path, Path, Path]) -> None:
    base, shared, _ = layout
    persistent_shared = base / "persistent-shared"
    persistent_shared.mkdir()
    persistent_shared.chmod(0o1777)
    hunter_pre_push._require_persistent_worktree(persistent_shared, platform="darwin", temporary_roots=(shared,))


def test_a_symlink_into_a_shared_temporary_directory_is_resolved_and_refused(layout: tuple[Path, Path, Path]) -> None:
    base, shared, persistent = layout
    (shared / "wt").mkdir()
    alias = persistent.parent / "looks-persistent"
    alias.symlink_to(shared / "wt", target_is_directory=True)
    with pytest.raises(RuntimeError, match="purge-managed temporary directory"):
        hunter_pre_push._require_persistent_worktree(alias, platform="darwin", temporary_roots=(shared,))


def test_a_symlink_out_of_a_shared_temporary_directory_is_accepted(layout: tuple[Path, Path, Path]) -> None:
    base, shared, persistent = layout
    alias = shared / "points-home"
    alias.symlink_to(persistent, target_is_directory=True)
    hunter_pre_push._require_persistent_worktree(alias, platform="darwin", temporary_roots=(shared,))


def test_linux_and_other_platforms_are_unaffected(layout: tuple[Path, Path, Path]) -> None:
    base, shared, _ = layout
    for platform in ("linux", "win32"):
        hunter_pre_push._require_persistent_worktree(shared, platform=platform, temporary_roots=(shared,))


def test_unrelated_sticky_shared_directory_does_not_imply_purge(layout: tuple[Path, Path, Path]) -> None:
    base, shared, persistent = layout
    shared.chmod(0o1777)
    hunter_pre_push._require_persistent_worktree(persistent, platform="darwin", temporary_roots=(shared,))


@pytest.mark.skipif(sys.platform != "darwin", reason="exercises the real macOS system temporary directory")
def test_the_real_macos_system_temporary_directory_is_refused() -> None:
    system_temporary = Path(os.path.realpath(os.sep + "tmp"))
    with pytest.raises(RuntimeError, match="purge-managed temporary directory"):
        hunter_pre_push._require_persistent_worktree(system_temporary, temporary_roots=(system_temporary,))


def test_the_persistent_worktree_check_runs_before_any_other_push_gate(monkeypatch: pytest.MonkeyPatch) -> None:
    order: list[str] = []
    monkeypatch.setattr(hunter_pre_push, "_run_git", lambda *a: "/any/wt" if a[0] == "rev-parse" else "")
    monkeypatch.setattr(hunter_pre_push.sys, "platform", "darwin")
    monkeypatch.setattr(hunter_pre_push, "_macos_temporary_roots", lambda: (Path("/any"),))
    monkeypatch.setattr(hunter_pre_push, "_require_clean_tree", lambda: order.append("clean"))
    with pytest.raises(RuntimeError, match="purge-managed temporary directory"):
        hunter_pre_push.enforce_pre_push(["refs/heads/x " + "a" * 40 + " refs/heads/x " + "0" * 40 + "\n"])
    assert order == []


def test_m2_mapped_regressions_bind_exact_head_and_governed_base(monkeypatch) -> None:
    observed = []
    monkeypatch.setattr(hunter_pre_push.provenance, "resolve_governed_base", lambda head: HEAD_B)

    def capture(base, head, **kwargs):
        observed.append((base, head, kwargs))
        return 0

    monkeypatch.setattr(hunter_pre_push.impact, "enforce_preventive_obligations", capture)
    assert hunter_pre_push._run_preventive_obligations(HEAD_A) == 0
    assert observed == [(HEAD_B, HEAD_A, {"include_local_stage_contracts": True})]


def test_m2_mapped_regression_failure_is_not_silenced(monkeypatch) -> None:
    monkeypatch.setattr(hunter_pre_push.provenance, "resolve_governed_base", lambda head: HEAD_B)
    monkeypatch.setattr(hunter_pre_push.impact, "enforce_preventive_obligations", lambda *_a, **_kw: 7)
    assert hunter_pre_push._run_preventive_obligations(HEAD_A) == 7


def _trigger_fixture_inventory():
    return (
        "tests/test_issue_agent_trigger_workflow_guard.py",
        "tests/test_issue_agent_workflows.py",
        "tests/test_hunter_review_orchestrator.py",
    )


def test_m2_workflow_contracts_check_renamed_source(monkeypatch, tmp_path) -> None:
    from hunter_ci_impact import _push_stage_focus

    files = _trigger_fixture_inventory()
    nodes = tuple(f"{path}::test_workflow" for path in files)
    calls = []

    def fake_run(args, **kwargs):
        calls.append(args)
        return SimpleNamespace(returncode=0, stdout="\n".join(nodes))

    monkeypatch.setattr(hunter_pre_push.subprocess, "run", fake_run)
    mapped, trigger = _push_stage_focus(
        tmp_path,
        (".github/workflows/old.yml", "docs/old.yml"),
        ("docs/old.yml",),
        (SimpleNamespace(paths=files), None),
    )
    assert mapped == () and trigger == tuple(sorted(nodes))
    assert len(calls) == 1 and "--collect-only" in calls[0]
    assert calls[0][-2:] == ("-k", "workflow or trigger")


def test_m2_workflow_contracts_reject_malformed_rename(monkeypatch, tmp_path) -> None:
    import hunter_ci_impact as impact

    monkeypatch.setattr(impact, "load_obligations", lambda *_a: ((), ""))

    def invalid(*_a, **_kw):
        raise ValueError("malformed canonical rename")

    monkeypatch.setattr(impact.review, "local_changes", invalid)
    assert impact.enforce_preventive_obligations(HEAD_B, HEAD_A, cwd=tmp_path, include_local_stage_contracts=True) == 2


def test_m2_workflow_contracts_skip_unchanged_workflows(monkeypatch, tmp_path) -> None:
    import hunter_ci_impact as impact

    monkeypatch.setattr(
        hunter_pre_push.subprocess, "run", lambda *_a, **_kw: pytest.fail("unneeded trigger collection")
    )
    assert impact._push_stage_focus(
        tmp_path, ("docs/other.txt",), ("docs/other.txt",), (SimpleNamespace(paths=_trigger_fixture_inventory()), None)
    ) == ((), ())


def test_m2_workflow_contracts_fail_closed_on_changed_workflow(monkeypatch, tmp_path) -> None:
    import hunter_ci_impact as impact

    monkeypatch.setattr(hunter_pre_push.subprocess, "run", lambda *_a, **_kw: SimpleNamespace(returncode=9, stdout=""))
    with pytest.raises(impact.receipts.ValidationEvidenceUnavailable, match="workflow trigger collection refused"):
        impact._push_stage_focus(
            tmp_path,
            (".github/workflows/changed.yml",),
            (".github/workflows/changed.yml",),
            (SimpleNamespace(paths=_trigger_fixture_inventory()), None),
        )


def test_532_unified_pre_push_executes_unique_workflow_coverage_once(tmp_path) -> None:
    import subprocess

    import hunter_ci_impact as impact

    from hunter.evidence_intelligence.engineering_context_authority import _capture_dependency_snapshot, _prepared_graph

    repo = tmp_path / "repo"
    (repo / "tests").mkdir(parents=True)
    marker = tmp_path / "test-body-witness"
    for path in _trigger_fixture_inventory():
        name = Path(path).stem
        body = (
            "from pathlib import Path\n"
            f"def test_workflow():\n    with Path({str(marker)!r}).open('a') as f: f.write({name!r} + '\\n')\n"
        )
        if path.endswith("review_orchestrator.py"):
            body += "def test_unrelated(): raise AssertionError('not selected by old workflow contract')\n"
        (repo / path).write_text(body)
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(repo),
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
        check=True,
    )
    snap = _capture_dependency_snapshot(repo)
    prepared = (snap, _prepared_graph(snap))
    mapped, nodes = impact._push_stage_focus(
        repo, (".github/workflows/changed.yml",), (".github/workflows/changed.yml",), prepared
    )
    assert not mapped and len(nodes) == 3
    # One overlapping mandatory DPM selector plus all three workflow cases
    # still yields three bodies, including the guard absent in the old plan.
    record, code = impact.execute_obligations(
        repo, ({"id": "PO-WORKFLOW", "selectors": (nodes[0],)},), focused_nodes=nodes
    )
    assert code == 0
    assert sorted(marker.read_text().splitlines()) == sorted(Path(path).stem for path in _trigger_fixture_inventory())
    assert record["execution"]["invocations"] == 3
    assert sum(batch["tests"] for batch in record["execution"]["batches"]) == 3
    mapped, nodes = impact._push_stage_focus(
        repo, (_trigger_fixture_inventory()[0],), (_trigger_fixture_inventory()[0],), prepared
    )
    assert _trigger_fixture_inventory()[0] in mapped
    assert not nodes


def test_m2_nested_test_git_environment_does_not_inherit_push_repository(monkeypatch) -> None:
    monkeypatch.setenv("GIT_DIR", "/foreign-repository/.git")
    monkeypatch.setenv("GIT_WORK_TREE", "/foreign-repository")
    monkeypatch.setenv("GIT_INDEX_FILE", "/foreign-repository/index")
    monkeypatch.setenv("HUNTER_TEST_MARKER", "preserved")
    environment = hunter_pre_push._test_subprocess_environment()
    assert "GIT_DIR" not in environment
    assert "GIT_WORK_TREE" not in environment
    assert "GIT_INDEX_FILE" not in environment
    assert environment["HUNTER_TEST_MARKER"] == "preserved"


def test_issue_545_publish_provenance_uses_actual_remote_sha(monkeypatch, tmp_path) -> None:
    """The remote SHA, not the old fork point, governs signed publication."""
    seen = []
    monkeypatch.setattr(
        hunter_pre_push,
        "_run_git",
        lambda *args: (
            str(tmp_path)
            if args == ("rev-parse", "--show-toplevel")
            else (HEAD_A if args == ("rev-parse", "HEAD") else "")
        ),
    )
    monkeypatch.setattr(hunter_pre_push, "_require_persistent_worktree", lambda *_: None)
    monkeypatch.setattr(hunter_pre_push.os, "chdir", lambda *_: None)
    _stub_issue_412_boundaries(monkeypatch)

    def record_publish_range(head: str, old: str) -> None:
        seen.append((head, old))

    monkeypatch.setattr(hunter_pre_push.provenance, "check_publish_range", record_publish_range)
    monkeypatch.setattr(hunter_pre_push, "_run_push_safety_lane", lambda: 0)
    monkeypatch.setattr(hunter_pre_push, "_select_preflight_mode", lambda *_: hunter_pre_push.NORMAL_MODE)
    monkeypatch.setattr(
        hunter_pre_push, "_run_hgcc_contract_check", lambda *_: SimpleNamespace(returncode=0, stderr="")
    )
    # Exact branch HEAD is fixed, but each remote ref has a different old SHA.
    updates = [f"refs/heads/feature {HEAD_A} refs/heads/feature {HEAD_B}\n"]
    try:
        hunter_pre_push.enforce_pre_push(updates)
    except (RuntimeError, AssertionError):
        pass
    assert seen == [(HEAD_A, HEAD_B)]


def test_issue_545_rejects_publish_range_failure_before_preflight(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(
        hunter_pre_push,
        "_run_git",
        lambda *args: (
            str(tmp_path)
            if args == ("rev-parse", "--show-toplevel")
            else (HEAD_A if args == ("rev-parse", "HEAD") else "")
        ),
    )
    monkeypatch.setattr(hunter_pre_push, "_require_persistent_worktree", lambda *_: None)
    monkeypatch.setattr(hunter_pre_push.os, "chdir", lambda *_: None)
    _stub_issue_412_boundaries(monkeypatch)
    monkeypatch.setattr(hunter_pre_push.provenance, "check_publish_range", lambda *_: "remote ref is not an ancestor")
    monkeypatch.setattr(hunter_pre_push, "_run_push_safety_lane", lambda: pytest.fail("must block before preflight"))
    with pytest.raises(RuntimeError, match="not an ancestor"):
        hunter_pre_push.enforce_pre_push([f"refs/heads/feature {HEAD_A} refs/heads/feature {HEAD_B}\n"])


def test_stale_review_request_is_diagnosed_before_expensive_push_checks(monkeypatch, tmp_path, capsys) -> None:
    def fake_git(*args: str) -> str:
        if args == ("rev-parse", "--show-toplevel"):
            return str(tmp_path)
        if args == ("rev-parse", "HEAD"):
            return HEAD_A
        if args == ("status", "--porcelain=v1", "--untracked-files=normal"):
            return ""
        raise AssertionError(args)

    monkeypatch.setattr(hunter_pre_push, "_run_git", fake_git)
    monkeypatch.setattr(hunter_pre_push.os, "chdir", lambda _path: None)
    report = hunter_pre_push.report_pre_ready_review_state
    _stub_issue_412_boundaries(monkeypatch)
    monkeypatch.setattr(hunter_pre_push, "report_pre_ready_review_state", report)
    monkeypatch.setattr(hunter_pre_push, "_select_preflight_mode", lambda _head: hunter_pre_push.NORMAL_MODE)
    monkeypatch.setattr(hunter_pre_push.provenance, "resolve_governed_base", lambda _head: HEAD_B)
    monkeypatch.setattr(hunter_pre_push, "_governing_issue_criteria", lambda _updates: ("844", (), ""))
    monkeypatch.setattr(
        hunter_pre_push.review,
        "verify_local",
        lambda *_args, **_kwargs: SimpleNamespace(
            ok=False, state="stale", reason="inherited request describes different content"
        ),
    )
    checked = []

    def costly_check() -> int:
        checked.append(True)
        assert "inherited request describes different content" in capsys.readouterr().out
        return 9

    monkeypatch.setattr(hunter_pre_push, "_run_push_safety_lane", costly_check)
    assert hunter_pre_push.enforce_pre_push(_update()) == 9
    assert checked == [True]
