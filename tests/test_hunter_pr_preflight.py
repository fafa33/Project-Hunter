from __future__ import annotations

import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import hunter_pr_preflight
import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
PREFLIGHT_COMMAND = "python scripts/hunter_pr_preflight.py"


def _load_workflow(path: Path) -> dict[str, Any]:
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert isinstance(data, dict), path
    return data


def _preflight_checkout_depths(workflow: dict[str, Any]) -> list[object]:
    depths: list[object] = []
    jobs = workflow.get("jobs", {})
    if not isinstance(jobs, dict):
        return depths

    for job in jobs.values():
        if not isinstance(job, dict):
            continue
        steps = job.get("steps", [])
        if not isinstance(steps, list):
            continue
        for index, step in enumerate(steps):
            if not isinstance(step, dict):
                continue
            run = step.get("run")
            if not isinstance(run, str) or PREFLIGHT_COMMAND not in run:
                continue

            checkout: dict[str, Any] | None = None
            for prior in reversed(steps[:index]):
                if not isinstance(prior, dict):
                    continue
                uses = prior.get("uses")
                if isinstance(uses, str) and uses.startswith("actions/checkout@"):
                    checkout = prior
                    break

            if checkout is None:
                depths.append(None)
                continue
            with_config = checkout.get("with", {})
            if not isinstance(with_config, dict):
                depths.append(None)
                continue
            depths.append(with_config.get("fetch-depth"))
    return depths


def test_normal_quality_gate_order_matches_ci_contract() -> None:
    assert hunter_pr_preflight.NORMAL_QUALITY_GATES == (
        ("Architecture Index Guard", ("python", "scripts/hunter_architecture_index_preflight.py")),
        ("Artifact Guard", ("python", "scripts/hunter_artifact_preflight.py")),
        ("Defect Prevention Guard", ("python", "scripts/hunter_defect_prevention_preflight.py")),
        ("Ruff", ("ruff", "check", ".")),
        ("Black", ("black", "--check", "--diff", ".")),
        ("Mypy", ("mypy",)),
        ("Pytest", ("pytest",)),
    )
    assert hunter_pr_preflight.QUALITY_GATES == hunter_pr_preflight.NORMAL_QUALITY_GATES


def test_tests_first_red_hygiene_gate_order_excludes_only_pytest() -> None:
    assert hunter_pr_preflight.TESTS_FIRST_HYGIENE_GATES == (
        ("Architecture Index Guard", ("python", "scripts/hunter_architecture_index_preflight.py")),
        ("Artifact Guard", ("python", "scripts/hunter_artifact_preflight.py")),
        ("Defect Prevention Guard", ("python", "scripts/hunter_defect_prevention_preflight.py")),
        ("Ruff", ("ruff", "check", ".")),
        ("Black", ("black", "--check", "--diff", ".")),
        ("Mypy", ("mypy",)),
    )


def test_preflight_fails_fast(monkeypatch) -> None:
    calls: list[tuple[str, ...]] = []
    return_codes = iter((0, 7, 0))

    def fake_run(command, *, check):
        assert check is False
        calls.append(tuple(command))
        return SimpleNamespace(returncode=next(return_codes))

    monkeypatch.setattr(hunter_pr_preflight.subprocess, "run", fake_run)

    result = hunter_pr_preflight.run_quality_gates(
        (
            ("first", ("one",)),
            ("second", ("two",)),
            ("third", ("three",)),
        )
    )

    assert result == 7
    assert calls == [("one",), ("two",)]


def test_preflight_returns_success_when_all_gates_pass(monkeypatch) -> None:
    calls: list[tuple[str, ...]] = []

    def fake_run(command, *, check):
        assert check is False
        calls.append(tuple(command))
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(hunter_pr_preflight.subprocess, "run", fake_run)

    result = hunter_pr_preflight.run_quality_gates((("first", ("one",)), ("second", ("two",))))

    assert result == 0
    assert calls == [("one",), ("two",)]


def test_tests_first_red_succeeds_only_for_clean_hygiene_and_red_pytest(monkeypatch) -> None:
    calls: list[tuple[str, ...]] = []
    return_codes = iter((0, 0, 0, 0, 0, 0, 1))

    def fake_run(command, *, check):
        assert check is False
        calls.append(tuple(command))
        return SimpleNamespace(returncode=next(return_codes))

    monkeypatch.setattr(hunter_pr_preflight.subprocess, "run", fake_run)

    result = hunter_pr_preflight.run_preflight(mode="tests-first-red")

    assert result == 0
    assert calls == [
        ("python", "scripts/hunter_architecture_index_preflight.py"),
        ("python", "scripts/hunter_artifact_preflight.py"),
        ("python", "scripts/hunter_defect_prevention_preflight.py"),
        ("ruff", "check", "."),
        ("black", "--check", "--diff", "."),
        ("mypy",),
        ("pytest",),
    ]


def test_tests_first_red_never_launders_architecture_index_failure(monkeypatch) -> None:
    calls: list[tuple[str, ...]] = []

    def fake_run(command, *, check):
        assert check is False
        calls.append(tuple(command))
        return SimpleNamespace(returncode=9)

    monkeypatch.setattr(hunter_pr_preflight.subprocess, "run", fake_run)

    result = hunter_pr_preflight.run_preflight(mode="tests-first-red")

    assert result == 9
    assert calls == [("python", "scripts/hunter_architecture_index_preflight.py")]


def test_tests_first_red_never_launders_artifact_failure(monkeypatch) -> None:
    calls: list[tuple[str, ...]] = []
    return_codes = iter((0, 9))

    def fake_run(command, *, check):
        assert check is False
        calls.append(tuple(command))
        return SimpleNamespace(returncode=next(return_codes))

    monkeypatch.setattr(hunter_pr_preflight.subprocess, "run", fake_run)

    result = hunter_pr_preflight.run_preflight(mode="tests-first-red")

    assert result == 9
    assert calls == [
        ("python", "scripts/hunter_architecture_index_preflight.py"),
        ("python", "scripts/hunter_artifact_preflight.py"),
    ]


def test_tests_first_red_never_launders_defect_prevention_failure(monkeypatch) -> None:
    calls: list[tuple[str, ...]] = []
    return_codes = iter((0, 0, 9))

    def fake_run(command, *, check):
        assert check is False
        calls.append(tuple(command))
        return SimpleNamespace(returncode=next(return_codes))

    monkeypatch.setattr(hunter_pr_preflight.subprocess, "run", fake_run)

    result = hunter_pr_preflight.run_preflight(mode="tests-first-red")

    assert result == 9
    assert calls == [
        ("python", "scripts/hunter_architecture_index_preflight.py"),
        ("python", "scripts/hunter_artifact_preflight.py"),
        ("python", "scripts/hunter_defect_prevention_preflight.py"),
    ]


def test_tests_first_red_never_launders_hygiene_failure(monkeypatch) -> None:
    calls: list[tuple[str, ...]] = []
    return_codes = iter((0, 0, 0, 0, 8, 0, 1))

    def fake_run(command, *, check):
        assert check is False
        calls.append(tuple(command))
        return SimpleNamespace(returncode=next(return_codes))

    monkeypatch.setattr(hunter_pr_preflight.subprocess, "run", fake_run)

    result = hunter_pr_preflight.run_preflight(mode="tests-first-red")

    assert result == 8
    assert calls == [
        ("python", "scripts/hunter_architecture_index_preflight.py"),
        ("python", "scripts/hunter_artifact_preflight.py"),
        ("python", "scripts/hunter_defect_prevention_preflight.py"),
        ("ruff", "check", "."),
        ("black", "--check", "--diff", "."),
    ]


def test_tests_first_red_fails_closed_when_pytest_is_unexpectedly_green(monkeypatch) -> None:
    calls: list[tuple[str, ...]] = []

    def fake_run(command, *, check):
        assert check is False
        calls.append(tuple(command))
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(hunter_pr_preflight.subprocess, "run", fake_run)

    assert hunter_pr_preflight.run_preflight(mode="tests-first-red") != 0
    assert calls[-1] == ("pytest",)


@pytest.mark.parametrize("pytest_exit", [2, 3, 4, 5])
def test_tests_first_red_rejects_non_test_failure_pytest_exits(monkeypatch, pytest_exit: int) -> None:
    return_codes = iter((0, 0, 0, 0, 0, 0, pytest_exit))

    def fake_run(command, *, check):
        assert check is False
        return SimpleNamespace(returncode=next(return_codes))

    monkeypatch.setattr(hunter_pr_preflight.subprocess, "run", fake_run)

    assert hunter_pr_preflight.run_preflight(mode="tests-first-red") == pytest_exit


def test_unknown_mode_fails_closed() -> None:
    with pytest.raises(ValueError, match="Unsupported preflight mode"):
        hunter_pr_preflight.run_preflight(mode="anything-else")


def test_pre_pr_workflow_reads_machine_readable_mode_marker() -> None:
    text = (ROOT / ".github" / "workflows" / "hunter-pre-pr-preflight.yml").read_text(encoding="utf-8")
    assert ".hunter-preflight-mode" in text
    assert "PREFLIGHT_MODE" in text
    assert "--mode" in text
    assert "tests-first-red" in text


def test_shared_preflight_workflows_fetch_full_history() -> None:
    workflow_dir = ROOT / ".github" / "workflows"
    workflow_paths = sorted((*workflow_dir.glob("*.yml"), *workflow_dir.glob("*.yaml")))
    matched: list[Path] = []
    for path in workflow_paths:
        depths = _preflight_checkout_depths(_load_workflow(path))
        if not depths:
            continue
        matched.append(path)
        assert all(str(depth) == "0" for depth in depths), (path, depths)
    assert matched


def test_full_history_must_belong_to_checkout_preceding_preflight() -> None:
    workflow = {
        "jobs": {
            "quality": {
                "steps": [
                    {"uses": "actions/checkout@v7", "with": {"fetch-depth": 1}},
                    {"name": "Unrelated", "with": {"fetch-depth": 0}},
                    {"run": "python scripts/hunter_pr_preflight.py --mode normal"},
                ]
            }
        }
    }
    assert _preflight_checkout_depths(workflow) == [1]


#: The action major each governed workflow must be on.
REQUIRED_ACTION_MAJORS = {"actions/checkout": 7, "actions/setup-python": 6}

#: Either the floating major tag, or an immutable commit pin whose trailing
#: comment names the release it points at. A SHA pin is the stronger form -- a
#: tag can be repointed and a commit cannot -- so the invariant is "on the
#: required major", not "spelled @vN".
_ACTION_REF = re.compile(
    r"uses:\s*(?P<action>[\w.-]+/[\w.-]+)@(?P<ref>\S+)(?:\s*#\s*v(?P<comment_major>\d+)(?:\.\d+)*)?\s*$"
)


def action_major(ref: str, comment_major: str | None) -> int | None:
    """The action major a `uses:` reference resolves to, or None if unreadable.

    A bare `@vN` carries its own major. A 40-hex commit carries none, so the
    version comment beside it is what names the release -- which is why a SHA
    pin without that comment is unreadable here and fails rather than passing
    silently.
    """

    if re.fullmatch(r"v(\d+)(?:\.\d+)*", ref):
        return int(ref[1:].split(".", 1)[0])
    if re.fullmatch(r"[0-9a-f]{40}", ref):
        return int(comment_major) if comment_major is not None else None
    return None


def test_workflows_use_current_node24_action_majors() -> None:
    workflow_dir = ROOT / ".github" / "workflows"
    workflow_paths = sorted((*workflow_dir.glob("*.yml"), *workflow_dir.glob("*.yaml")))
    for path in workflow_paths:
        text = path.read_text(encoding="utf-8")
        for line in text.splitlines():
            match = _ACTION_REF.search(line.strip())
            if match is None:
                continue
            required = REQUIRED_ACTION_MAJORS.get(match.group("action"))
            if required is None:
                continue
            resolved = action_major(match.group("ref"), match.group("comment_major"))
            assert resolved == required, f"{path}: {line.strip()}"


@pytest.mark.parametrize(
    ("ref", "comment_major", "expected"),
    [
        ("v6", None, 6),
        ("v6.3.0", None, 6),
        ("v5", None, 5),
        ("ece7cb06caefa5fff74198d8649806c4678c61a1", "6", 6),
        ("ece7cb06caefa5fff74198d8649806c4678c61a1", "5", 5),
        # A commit pin with no version comment names no release, so it is
        # unreadable rather than assumed current.
        ("ece7cb06caefa5fff74198d8649806c4678c61a1", None, None),
        ("main", None, None),
        ("", None, None),
    ],
)
def test_action_major_resolution(ref: str, comment_major: str | None, expected: int | None) -> None:
    assert action_major(ref, comment_major) == expected


def test_agent_instructions_reference_machine_contract_surfaces() -> None:
    paths = (
        ROOT / ".github" / "instructions" / "project-hunter.instructions.md",
        ROOT / "CLAUDE.md",
    )
    required = (
        "docs/DEFECT_REGISTRY.json",
        ".hunter-preflight-mode",
        "python scripts/hunter_pr_preflight.py --mode normal",
        "python scripts/install_hunter_git_hooks.py",
        ".githooks/pre-push",
    )
    for path in paths:
        text = path.read_text(encoding="utf-8")
        for contract_surface in required:
            assert contract_surface in text, (path, contract_surface)


def test_aggregate_mode_runs_all_independent_gates_on_failure(monkeypatch) -> None:
    calls: list[tuple[str, ...]] = []

    def fake_run(command, capture_output=False, text=False, check=False, timeout=None):
        cmd = tuple(command)
        calls.append(cmd)
        if "ruff" in cmd:
            return SimpleNamespace(returncode=1, stdout="", stderr="ruff error in src/hunter/app.py")
        if "black" in cmd:
            return SimpleNamespace(returncode=1, stdout="", stderr="black diff in src/hunter/app.py")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(hunter_pr_preflight.subprocess, "run", fake_run)

    exit_code, report = hunter_pr_preflight.run_aggregate_gates(
        gates=(
            ("Ruff", ("ruff", "check", ".")),
            ("Black", ("black", "--check", ".")),
            ("Mypy", ("mypy",)),
        ),
        dependencies={},
    )

    assert exit_code == 1
    assert len([cmd for cmd in calls if cmd[0] != "git"]) == 3
    assert report["overall_outcome"] == "failed"
    outcomes = {g["name"]: g["outcome"] for g in report["gates"]}
    assert outcomes == {"Ruff": "failed", "Black": "failed", "Mypy": "passed"}


def test_aggregate_mode_marks_dependent_gates_blocked(monkeypatch) -> None:
    calls: list[tuple[str, ...]] = []

    def fake_run(command, capture_output=False, text=False, check=False, timeout=None):
        cmd = tuple(command)
        calls.append(cmd)
        if "defect" in " ".join(cmd):
            return SimpleNamespace(returncode=1, stdout="", stderr="Defect prevention failure")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(hunter_pr_preflight.subprocess, "run", fake_run)

    exit_code, report = hunter_pr_preflight.run_aggregate_gates(
        gates=(
            ("Defect Prevention Guard", ("python", "scripts/hunter_defect_prevention_preflight.py")),
            ("Ruff", ("ruff", "check", ".")),
            ("Pytest", ("pytest",)),
        ),
        dependencies={"Pytest": ("Defect Prevention Guard",)},
    )

    assert exit_code == 1
    assert [cmd for cmd in calls if cmd[0] != "git"] == [
        ("python", "scripts/hunter_defect_prevention_preflight.py"),
        ("ruff", "check", "."),
    ]
    gate_dict = {g["name"]: g for g in report["gates"]}
    assert gate_dict["Defect Prevention Guard"]["outcome"] == "failed"
    assert gate_dict["Ruff"]["outcome"] == "passed"
    assert gate_dict["Pytest"]["outcome"] == "blocked"
    assert (
        "Blocked by failed or blocked dependent gate(s): Defect Prevention Guard"
        in gate_dict["Pytest"]["error_details"]
    )


def test_aggregate_mode_produces_json_report_file(monkeypatch) -> None:
    def fake_run(command, capture_output=False, text=False, check=False, timeout=None):
        return SimpleNamespace(returncode=0, stdout="pass", stderr="")

    monkeypatch.setattr(hunter_pr_preflight.subprocess, "run", fake_run)

    root = hunter_pr_preflight._repository_root()
    report_rel = "test_aggregate_report_file.json"
    expected_path = hunter_pr_preflight.validate_and_resolve_report_path(report_rel, root)
    if expected_path.exists():
        expected_path.unlink()

    try:
        exit_code = hunter_pr_preflight.run_preflight(
            mode="aggregate",
            report_path=report_rel,
        )

        assert exit_code == 0
        assert expected_path.is_file()

        import json

        data = json.loads(expected_path.read_text(encoding="utf-8"))
        assert data["schema"] == "hunter.preflight-report/1"
        assert data["mode"] == "aggregate"
        assert data["overall_outcome"] == "passed"
        assert len(data["gates"]) == 7
    finally:
        if expected_path.exists():
            expected_path.unlink()


def test_report_path_security_validation(tmp_path) -> None:
    root = hunter_pr_preflight._repository_root()

    # Relative path resolves inside approved root (.hunter/preflight-reports)
    dest = hunter_pr_preflight.validate_and_resolve_report_path("test_out.json", root)
    assert dest.is_relative_to((root / ".hunter" / "preflight-reports").resolve())

    # Rejects absolute path outside approved root
    with pytest.raises(ValueError, match="resolves outside approved report root"):
        hunter_pr_preflight.validate_and_resolve_report_path("/tmp/arbitrary_overwrite.json", root)

    # Rejects .. traversal
    with pytest.raises(ValueError, match="forbidden '..' traversal"):
        hunter_pr_preflight.validate_and_resolve_report_path("../outside.json", root)

    # Rejects target inside protected repository directories like .git or docs
    with pytest.raises(ValueError, match="resolves outside approved report root"):
        hunter_pr_preflight.validate_and_resolve_report_path("/app/docs/CODE_WRITE_POLICY.json", root)


def test_extract_relevant_file_paths_regex_performance_and_linear_time() -> None:
    root = hunter_pr_preflight._repository_root()
    import time

    # Adversarial input with 500,000 chars of nested/overlapping patterns
    adversarial_text = "a/b/c/d/e.f/g/h.i/" * 25000 + "\nscripts/hunter_pr_preflight.py:10\n"

    t0 = time.monotonic()
    extracted = hunter_pr_preflight._extract_relevant_file_paths(adversarial_text, root)
    elapsed = time.monotonic() - t0

    # Must complete in under 0.5s (demonstrably linear)
    assert elapsed < 0.5, f"Extraction took {elapsed:.2f}s, expected linear < 0.5s"
    assert "scripts/hunter_pr_preflight.py" in extracted


def test_generated_preflight_report_directory_is_gitignored() -> None:
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    ignored = (root / ".gitignore").read_text(encoding="utf-8").splitlines()
    assert ".hunter/preflight-reports/" in ignored


def test_expected_red_lane_timing_includes_pytest_duration(monkeypatch, capsys) -> None:
    """Historical PR #581 / finding 4224365171: lane timing must include expected-RED Pytest."""
    monkeypatch.setattr(hunter_pr_preflight, "run_quality_gates", lambda _gates: 0)
    monkeypatch.setattr(
        hunter_pr_preflight.subprocess,
        "run",
        lambda _command, *, check: SimpleNamespace(returncode=1),
    )
    moments = iter((10.0, 12.0, 17.0, 20.0))
    monkeypatch.setattr(hunter_pr_preflight.time, "monotonic", lambda: next(moments))
    assert hunter_pr_preflight.run_preflight(mode="tests-first-red") == 0
    output = capsys.readouterr().out
    assert "TIMING: Pytest (expected RED) 5.00s" in output
    assert "TIMING: tests-first-red lane 10.00s" in output


def test_parallel_aggregate_runs_independent_gates_concurrently(monkeypatch) -> None:
    """Independent gates overlap, but the report keeps canonical gate order."""
    import threading
    import time

    lock = threading.Lock()
    in_flight = 0
    peak = 0

    def fake_run(command, capture_output=False, text=False, check=False, timeout=None):
        nonlocal in_flight, peak
        with lock:
            in_flight += 1
            peak = max(peak, in_flight)
        time.sleep(0.05)
        with lock:
            in_flight -= 1
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    real_subprocess = hunter_pr_preflight.subprocess
    monkeypatch.setattr(
        hunter_pr_preflight,
        "subprocess",
        SimpleNamespace(run=fake_run, TimeoutExpired=real_subprocess.TimeoutExpired),
    )
    gates = (
        ("Ruff", ("ruff", "check", ".")),
        ("Black", ("black", "--check", ".")),
        ("Mypy", ("mypy",)),
    )
    exit_code, report = hunter_pr_preflight.run_aggregate_gates(gates=gates, dependencies={}, parallel_workers=3)
    assert exit_code == 0
    assert peak >= 2
    assert [gate["name"] for gate in report["gates"]] == ["Ruff", "Black", "Mypy"]
    assert all(gate["outcome"] == "passed" for gate in report["gates"])


def test_parallel_aggregate_never_starts_a_dependent_gate_before_its_guard(monkeypatch) -> None:
    import threading
    import time

    started: list[str] = []
    guard_finished = threading.Event()

    def fake_run(command, capture_output=False, text=False, check=False, timeout=None):
        name = str(command[-1]).removesuffix(".py")
        started.append(name)
        if name == "guard":
            time.sleep(0.05)
            guard_finished.set()
        elif name == "dependent":
            assert guard_finished.is_set(), "dependent gate started before its guard finished"
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    real_subprocess = hunter_pr_preflight.subprocess
    monkeypatch.setattr(
        hunter_pr_preflight,
        "subprocess",
        SimpleNamespace(run=fake_run, TimeoutExpired=real_subprocess.TimeoutExpired),
    )
    exit_code, report = hunter_pr_preflight.run_aggregate_gates(
        gates=(
            ("Guard", ("python", "guard.py")),
            ("Dependent", ("python", "dependent.py")),
            ("Independent", ("python", "independent.py")),
        ),
        dependencies={"Dependent": ("Guard",)},
        parallel_workers=2,
    )
    assert exit_code == 0
    assert started.count("guard") == 1 and started.count("dependent") == 1
    outcomes = {gate["name"]: gate["outcome"] for gate in report["gates"]}
    assert outcomes == {"Guard": "passed", "Dependent": "passed", "Independent": "passed"}


def test_parallel_aggregate_blocks_dependent_when_its_guard_fails(monkeypatch) -> None:
    calls: list[tuple[str, ...]] = []

    def fake_run(command, capture_output=False, text=False, check=False, timeout=None):
        calls.append(tuple(command))
        if "guard.py" in command:
            return SimpleNamespace(returncode=1, stdout="", stderr="guard failed")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    real_subprocess = hunter_pr_preflight.subprocess
    monkeypatch.setattr(
        hunter_pr_preflight,
        "subprocess",
        SimpleNamespace(run=fake_run, TimeoutExpired=real_subprocess.TimeoutExpired),
    )
    exit_code, report = hunter_pr_preflight.run_aggregate_gates(
        gates=(
            ("Guard", ("python", "guard.py")),
            ("Dependent", ("python", "dependent.py")),
            ("Independent", ("python", "independent.py")),
        ),
        dependencies={"Dependent": ("Guard",)},
        parallel_workers=3,
    )
    assert exit_code == 1
    assert ("python", "dependent.py") not in calls
    outcomes = {gate["name"]: gate["outcome"] for gate in report["gates"]}
    assert outcomes == {"Guard": "failed", "Dependent": "blocked", "Independent": "passed"}


def test_parallel_aggregate_preserves_sequential_semantics_with_one_worker(monkeypatch) -> None:
    order: list[str] = []

    def fake_run(command, capture_output=False, text=False, check=False, timeout=None):
        order.append(command[0])
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    real_subprocess = hunter_pr_preflight.subprocess
    monkeypatch.setattr(
        hunter_pr_preflight,
        "subprocess",
        SimpleNamespace(run=fake_run, TimeoutExpired=real_subprocess.TimeoutExpired),
    )
    exit_code, _report = hunter_pr_preflight.run_aggregate_gates(
        gates=(("A", ("a",)), ("B", ("b",)), ("C", ("c",))),
        dependencies={},
        parallel_workers=1,
    )
    assert exit_code == 0
    assert order == ["a", "b", "c"]


def test_bounded_gate_timeout_terminates_its_child_process(tmp_path: Path) -> None:
    import os
    import signal
    import sys
    import time

    fcntl = pytest.importorskip("fcntl")
    ready = tmp_path / "child.pid"
    lock_path = tmp_path / "child.lock"
    child_code = (
        "import fcntl, os, sys, time; "
        "from pathlib import Path; "
        "lock = open(sys.argv[1], 'w'); "
        "fcntl.flock(lock, fcntl.LOCK_EX); "
        "Path(sys.argv[2]).write_text(str(os.getpid())); time.sleep(60)"
    )
    parent_code = "import subprocess, sys; " "subprocess.Popen([sys.executable, '-c', *sys.argv[1:]]).wait()"
    child_released = False
    try:
        result = hunter_pr_preflight._execute_gate(
            "fixture",
            (sys.executable, "-c", parent_code, child_code, str(lock_path), str(ready)),
            5,
            tmp_path,
        )
        assert (result["outcome"], result["exit_code"]) == ("failed", 124)
        assert ready.is_file(), "fixture did not start its child before the deadline"
        with lock_path.open("r+") as lock:
            deadline = time.monotonic() + 1
            while True:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        pytest.fail("the timed-out gate left its child holding a lock")
                    time.sleep(0.02)
                else:
                    child_released = True
                    break
    finally:
        if not child_released and ready.is_file():
            try:
                os.kill(int(ready.read_text()), signal.SIGKILL)
            except ProcessLookupError:
                pass


def test_priority_order_is_single_suite_and_runs_changed_file_first(tmp_path, monkeypatch):
    import os
    import subprocess
    import sys

    tests = tmp_path / "tests"
    tests.mkdir()
    log = tmp_path / "order.txt"
    for filename, tag in (("test_a.py", "other"), ("test_z.py", "related")):
        (tests / filename).write_text(
            "from pathlib import Path\n"
            f"def test_once():\n    with Path({str(log)!r}).open('a') as f: f.write({tag!r}+'\\n')\n"
        )
    env = os.environ.copy()
    env.pop("PYTEST_ADDOPTS", None)
    env.pop("PYTEST_PLUGINS", None)
    with hunter_pr_preflight.prioritized_pytest_environment(env, ("tests/test_z.py",)) as ordered:
        result = subprocess.run(
            [sys.executable, "-m", "pytest", "-q"], cwd=tmp_path, env=ordered, capture_output=True, text=True
        )
    assert result.returncode == 0, result.stdout + result.stderr
    assert log.read_text().splitlines() == ["related", "other"]
    assert "HUNTER_EARLY_TEST_PATHS" not in env
    assert "PYTEST_PLUGINS" not in env


def test_priority_parallel_native_loadfile_preserves_collection_and_nested_env(tmp_path):
    import os
    import subprocess
    import sys

    tests = tmp_path / "tests"
    tests.mkdir()
    for name in ("test_a", "test_z", "test_m"):
        (tests / (name + ".py")).write_text(
            "import os\nfrom pathlib import Path\n"
            f"def test_once():\n    assert 'HUNTER_EARLY_TEST_PATHS' not in os.environ\n"
            f"    assert 'hunter_early_order_' not in os.environ.get('PYTEST_PLUGINS', '')\n"
            f"    Path({name!r}+'.ran').open('x').close()\n"
        )
    env = os.environ.copy()
    env["PYTEST_ADDOPTS"] = "-n 2 --dist loadfile"
    env.pop("PYTEST_PLUGINS", None)
    with hunter_pr_preflight.prioritized_pytest_environment(env, ("tests/test_z.py",)) as ordered:
        assert ordered["PYTEST_ADDOPTS"].endswith("--no-loadscope-reorder")
        result = subprocess.run(
            [sys.executable, "-m", "pytest", "-q"], cwd=tmp_path, env=ordered, capture_output=True, text=True
        )
    assert result.returncode == 0, result.stdout + result.stderr
    assert {p.name for p in tmp_path.glob("*.ran")} == {"test_a.ran", "test_m.ran", "test_z.ran"}
    assert env["PYTEST_ADDOPTS"] == "-n 2 --dist loadfile"


def test_532_shadow_observes_existing_full_parallel_execution_without_nested_leak(tmp_path):
    import json
    import os
    import subprocess
    import sys

    tests = tmp_path / "tests"
    tests.mkdir()
    for name in ("test_a", "test_b"):
        (tests / (name + ".py")).write_text(
            "import os\nfrom pathlib import Path\n"
            "def test_once():\n    assert 'HUNTER_INCREMENTAL_SHADOW_REPORT' not in os.environ\n"
            f"    Path({name!r}+'.ran').open('x').close()\n"
        )
    report = tmp_path / "shadow.json"
    env = os.environ.copy()
    env["PYTEST_ADDOPTS"] = "-n 2 --dist loadfile"
    env.pop("PYTEST_PLUGINS", None)
    env["HUNTER_INCREMENTAL_SHADOW_REPORT"] = str(report)
    with hunter_pr_preflight.prioritized_pytest_environment(env, ()) as ordered:
        result = subprocess.run(
            [sys.executable, "-m", "pytest", "-q"], cwd=tmp_path, env=ordered, capture_output=True, text=True
        )
    assert result.returncode == 0, result.stdout + result.stderr
    data = json.loads(report.read_text())
    assert data["authoritative"] is False and data["execution"] == "full"
    assert set(data["units"]) == {"tests/test_a.py::test_once", "tests/test_b.py::test_once"}
    assert {item["outcome"] for item in data["units"].values()} == {"passed"}
    assert data["collection_complete"] is True and set(data["collection"]) == set(data["units"])
    assert {p.name for p in tmp_path.glob("*.ran")} == {"test_a.ran", "test_b.ran"}


def test_532_shadow_observer_bad_report_is_bounded_and_never_raises(tmp_path, monkeypatch):
    import json
    from types import SimpleNamespace

    import hunter_pr_preflight as p

    monkeypatch.setattr(p, "_shadow_report", tmp_path / "report.json")
    monkeypatch.setattr(p, "_shadow_phases", {})
    monkeypatch.setattr(p, "_shadow_collection", ("tests/test_a.py::test_green",))
    monkeypatch.setattr(p, "_shadow_invalid", False)
    p.pytest_runtest_logreport(
        SimpleNamespace(nodeid="tests/test_a.py::test_green", when="call", outcome="passed", duration="not-a-number")
    )
    p.pytest_sessionfinish(SimpleNamespace(), 0)
    report = json.loads((tmp_path / "report.json").read_text())
    assert report["collection_complete"] is False
    assert report["exitstatus"] == 0
    assert report["authoritative"] is False


def test_532_shadow_observer_limits_and_worker_collection_conflict(tmp_path, monkeypatch):
    import json
    from types import SimpleNamespace

    import hunter_pr_preflight as p

    monkeypatch.setattr(p, "_shadow_report", tmp_path / "report.json")
    monkeypatch.setattr(p, "_shadow_phases", {})
    monkeypatch.setattr(p, "_shadow_collection", None)
    monkeypatch.setattr(p, "_shadow_invalid", False)
    monkeypatch.setattr(p, "_shadow_id_bytes", 0)
    monkeypatch.setattr(p, "_SHADOW_MAX_UNITS", 1)
    first = "tests/test_a.py::test_green"
    second = "tests/test_b.py::test_green"
    p._observe_shadow_collection([first])
    p.pytest_runtest_logreport(SimpleNamespace(nodeid=first, when="call", outcome="passed", duration=0.1))
    p.pytest_runtest_logreport(SimpleNamespace(nodeid=second, when="call", outcome="passed", duration=0.1))
    assert p._shadow_invalid is True and len(p._shadow_phases) == 1
    p.pytest_sessionfinish(SimpleNamespace(), 0)
    report = json.loads((tmp_path / "report.json").read_text())
    assert report["collection_complete"] is False and report["exitstatus"] == 0
    monkeypatch.setattr(p, "_shadow_invalid", False)
    p._observe_shadow_collection([second])
    assert p._shadow_invalid is True
