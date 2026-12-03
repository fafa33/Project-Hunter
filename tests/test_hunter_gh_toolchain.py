"""Executable provisioning contracts, not ambient command-name checks."""

from __future__ import annotations

import importlib
import os
from pathlib import Path

import pytest


def module():
    spec = importlib.util.find_spec("hunter_gh_toolchain")
    assert spec is not None, "required gh capability provisioning is missing"
    return importlib.import_module("hunter_gh_toolchain")


def cli(path: Path, *, valid: bool = True, missing: str = "") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "#!/bin/sh\n"
        'test -z "$GH_TOKEN$GITHUB_TOKEN$GH_ENTERPRISE_TOKEN" || exit 91\n'
        'test -n "$GH_CONFIG_DIR" || exit 92\n'
        + (
            'echo "gh shim: unsupported command" >&2; exit 2\n'
            if not valid
            else 'if [ "$1" = "--version" ]; then echo "gh version 2.104.0"; exit 0; fi\n'
            + f'echo "--repo --json --jq --head --base --draft --title --body-file --method --input --paginate {missing}"\n'
        )
    )
    path.chmod(0o755)
    return path


def test_incompatible_shim_is_a_provisioning_failure(tmp_path):
    m = module()
    cli(tmp_path / "gh", valid=False)
    with pytest.raises(m.ProvisioningFailure, match="INFRA_PROVISIONING_FAILURE"):
        m.resolve_cli(env={"PATH": str(tmp_path)}, system="Linux")


def test_missing_required_command_capability_is_rejected(tmp_path):
    m = module()
    executable = cli(tmp_path / "gh")
    executable.write_text(executable.read_text().replace("--json", ""))
    with pytest.raises(m.ProvisioningFailure, match="capability"):
        m.resolve_cli(env={"PATH": str(tmp_path)}, system="Linux")


@pytest.mark.parametrize("system", ["Linux", "Darwin"])
def test_trusted_provisioning_selects_capable_cli_and_preserves_auth(tmp_path, system):
    m = module()
    installed = cli(tmp_path / "managed" / "bin" / "gh")
    ambient = tmp_path / "ambient"
    cli(ambient / "gh", valid=False)
    env = {"PATH": str(installed.parent), "GH_TOKEN": "job-scoped-sentinel", "GITHUB_TOKEN": "other-sentinel"}
    if system == "Darwin":
        brew = ambient / "brew"
        brew.write_text(f'#!/bin/sh\nprintf "%s\\n" "{installed.parent.parent}"\n')
        brew.chmod(0o755)
        env["PATH"] = str(ambient)
    original = dict(env)
    assert m.resolve_cli(env=env, system=system) == installed.resolve()
    assert env == original


def test_missing_cli_fails_before_dependent_work(tmp_path):
    m = module()
    with pytest.raises(m.ProvisioningFailure):
        m.resolve_cli(env={"PATH": str(tmp_path)}, system="Linux")


def test_cli_activation_uses_github_path_without_global_shim_mutation(tmp_path, monkeypatch):
    m = module()
    installed = cli(tmp_path / "managed" / "gh")
    target = tmp_path / "github-path"
    target.touch()
    monkeypatch.setenv("GITHUB_PATH", str(target))
    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path))
    monkeypatch.setattr(m, "resolve_cli", lambda **_kwargs: installed)
    assert m.main(["--github-path"]) == 0
    assert target.read_text().splitlines() == [str(installed.parent)]
    assert os.access(installed, os.X_OK)


def test_workflow_executes_capability_contract_before_identity_consumer(tmp_path):
    import subprocess
    import sys

    import yaml

    m = module()
    root = Path(__file__).resolve().parents[1]
    workflow = yaml.safe_load((root / ".github/workflows/hunter-canonicalization-auto.yml").read_text())
    steps = workflow["jobs"]["canonicalize"]["steps"]
    indexes = {s["name"]: i for i, s in enumerate(steps) if "name" in s}
    assert "Provision and verify GitHub CLI capabilities" in indexes
    assert indexes["Provision and verify GitHub CLI capabilities"] < indexes["Resolve exact PR identity"]
    step = steps[indexes["Provision and verify GitHub CLI capabilities"]]
    installed = cli(tmp_path / "managed" / "bin" / "gh")
    brew = installed.parent / "brew"
    brew.write_text(f'#!/bin/sh\nprintf "%s\\n" "{installed.parent.parent}"\n')
    brew.chmod(0o755)
    github_path = tmp_path / "github-path"
    github_path.touch()
    env = {
        **os.environ,
        "PATH": str(installed.parent) + os.pathsep + os.environ["PATH"],
        "GITHUB_PATH": str(github_path),
        "RUNNER_TEMP": str(tmp_path),
        "GH_TOKEN": "read-only-workflow-token",
    }
    command = step["run"].replace("python3 ", f'"{sys.executable}" ')
    result = subprocess.run(["bash", "-c", command], cwd=root, env=env, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert github_path.read_text().splitlines() == [str(installed.parent)]
    assert m.CAPABILITIES


def test_runner_bootstrap_consumes_the_verified_executable():
    root = Path(__file__).resolve().parents[1]
    source = (root / "scripts/bootstrap_hunter_review_runner.sh").read_text()
    assert "hunter_gh_toolchain.py" in source
    # Every consumer uses the same validated executable rather than PATH lookup.
    assert source.index("hunter_gh_toolchain.py") < source.index("auth status")
    import re

    assert not re.search(r"(?m)^\s*(?:TOKEN=|RUNNER_OK=)?[^\n]*\bgh (?:auth|api)", source)


def test_bootstrap_executes_capable_cli_with_original_scoped_auth(tmp_path):
    import subprocess
    import sys

    root = Path(__file__).resolve().parents[1]
    tools = tmp_path / "tools"
    installed = cli(tmp_path / "formula/bin/gh")
    installed.write_text(
        installed.read_text().replace(
            'test -z "$GH_TOKEN$GITHUB_TOKEN$GH_ENTERPRISE_TOKEN" || exit 91',
            'if [ "$1" = auth ] || { [ "$1" = api ] && [ "$2" != --help ]; }; then\n'
            '  test "$GH_TOKEN" = scoped-consumer-token || exit 93\n'
            '  printf "%s\\n" "$1" >> "$TRACE"\n'
            "  echo 1; exit 0\nfi\n"
            'test -z "$GH_TOKEN$GITHUB_TOKEN$GH_ENTERPRISE_TOKEN" || exit 91',
        )
    )
    import platform

    if platform.system() == "Darwin":
        cli(tools / "gh", valid=False)
    else:
        (tools / "gh").parent.mkdir(parents=True, exist_ok=True)
        (tools / "gh").symlink_to(installed)
    (tools / "python3").symlink_to(sys.executable)
    for name, script in {
        "brew": f'printf "%s\\n" "{installed.parent.parent}"',
        "ollama": 'printf "NAME\\nqwen2.5-coder:7b\\n"',
        "curl": "exit 0",
    }.items():
        target = tools / name
        target.write_text("#!/bin/sh\n" + script + "\n")
        target.chmod(0o755)
    home = tmp_path / "home"
    runner = home / "actions-runner-hunter-reviewer"
    runner.mkdir(parents=True)
    (runner / ".runner").touch()
    for name in ("run.sh", "svc.sh"):
        target = runner / name
        target.write_text("#!/bin/sh\nexit 0\n")
        target.chmod(0o755)
    trace = tmp_path / "trace"
    env = {
        **os.environ,
        "HOME": str(home),
        "PATH": str(tools) + os.pathsep + "/usr/bin:/bin",
        "GH_TOKEN": "scoped-consumer-token",
        "TRACE": str(trace),
    }
    result = subprocess.run(
        ["bash", str(root / "scripts/bootstrap_hunter_review_runner.sh")], env=env, capture_output=True, text=True
    )
    assert result.returncode == 0, result.stderr
    assert trace.read_text().splitlines() == ["auth", "api"]


def test_cli_cannot_choose_arbitrary_github_path_file(tmp_path, monkeypatch):
    m = module()
    installed = cli(tmp_path / "managed/gh")
    victim = tmp_path / "victim"
    victim.write_text("unchanged")
    monkeypatch.setattr(m, "resolve_cli", lambda **_kwargs: installed)
    with pytest.raises(SystemExit) as stopped:
        m.main(["--github-path", str(victim)])
    assert stopped.value.code == 2
    assert victim.read_text() == "unchanged"


@pytest.mark.parametrize("kind", ["outside", "symlink", "missing-root"])
def test_github_path_environment_rejects_escape_as_provisioning_failure(tmp_path, monkeypatch, capsys, kind):
    m = module()
    installed = cli(tmp_path / "managed/gh")
    root = tmp_path / "runner-temp"
    root.mkdir()
    victim = tmp_path / "outside-output"
    victim.write_text("unchanged")
    target = victim
    if kind == "symlink":
        target = root / "path-link"
        target.symlink_to(victim)
    monkeypatch.setattr(m, "resolve_cli", lambda **_kwargs: installed)
    monkeypatch.setenv("GITHUB_PATH", str(target))
    monkeypatch.setenv("RUNNER_TEMP", str(root))
    monkeypatch.delenv("GITHUB_WORKSPACE", raising=False)
    if kind == "missing-root":
        monkeypatch.delenv("RUNNER_TEMP")
    assert m.main(["--github-path"]) == 86
    assert "INFRA_PROVISIONING_FAILURE" in capsys.readouterr().err
    assert victim.read_text() == "unchanged"
