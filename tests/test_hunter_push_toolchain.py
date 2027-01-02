"""Portable push launcher contract tests."""

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "hunter_push.py"
spec = importlib.util.spec_from_file_location("hunter_push", SCRIPT)
assert spec and spec.loader
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


def test_missing_toolchain_fails_closed(tmp_path, monkeypatch):
    monkeypatch.setenv("HUNTER_PUSH_VENV", str(tmp_path / "absent"))
    with patch.object(module.subprocess, "call") as call:
        assert module.main(["origin", "HEAD"]) == 70
        call.assert_not_called()


def test_push_preserves_git_hooks_and_injects_path(tmp_path, monkeypatch):
    monkeypatch.setattr(module.sys, "platform", "linux")
    monkeypatch.setenv("HUNTER_PUSH_VENV", str(tmp_path))
    monkeypatch.setenv("PATH", "/usr/bin")
    bindir = tmp_path / "bin"
    bindir.mkdir()
    for tool in module.TOOLS:
        (bindir / tool).touch()
    with (
        patch.object(module, "hook_bound", return_value=True),
        patch.object(
            module, "publication_update", return_value=("origin", f"HEAD {'a' * 40} refs/heads/test {'b' * 40}\n")
        ),
        patch.object(module, "local_hook_command", return_value=["git", "hook", "run", "pre-push"]),
        patch.object(module.subprocess, "call", side_effect=[0, 0]) as call,
    ):
        assert module.main(["origin", "HEAD:refs/heads/test"]) == 0
    assert call.call_count == 2
    assert call.call_args_list[0].args[0] == ["git", "hook", "run", "pre-push"]
    args, kwargs = call.call_args
    assert kwargs["env"]["HUNTER_PUSH_TRANSPORT_PHASE"] == "1"
    assert args[0] == ["git", "push", "origin", "HEAD:refs/heads/test"]
    assert kwargs["env"]["PATH"].startswith(str(bindir) + ":")


def test_missing_hook_binding_blocks_push(tmp_path, monkeypatch):
    monkeypatch.setenv("HUNTER_PUSH_VENV", str(tmp_path))
    bindir = tmp_path / "bin"
    bindir.mkdir()
    for tool in module.TOOLS:
        (bindir / tool).touch()
    with patch.object(module, "hook_bound", return_value=False), patch.object(module.subprocess, "call") as call:
        assert module.main(["origin", "HEAD"]) == 70
        call.assert_not_called()


def test_macos_push_uses_app_policy_with_exact_git_command(tmp_path, monkeypatch):
    monkeypatch.setattr(module.sys, "platform", "darwin")
    monkeypatch.setenv("HUNTER_PUSH_VENV", str(tmp_path))
    monkeypatch.setenv("PATH", "/usr/bin")
    bindir = tmp_path / "bin"
    bindir.mkdir()
    for tool in module.TOOLS:
        (bindir / tool).touch()
    with (
        patch.object(module, "hook_bound", return_value=True) as bound,
        patch.object(
            module, "publication_update", return_value=("origin", f"HEAD {'a' * 40} refs/heads/test {'b' * 40}\n")
        ),
        patch.object(module, "local_hook_command", return_value=["git", "hook", "run", "pre-push"]),
        patch.object(module.subprocess, "call", side_effect=[0, 124]) as call,
    ):
        assert module.main(["origin", "HEAD:refs/heads/test"]) == 124
    assert call.call_count == 2
    bound.assert_called_once_with(
        {k: v for k, v in call.call_args_list[0].kwargs["env"].items() if k != "HUNTER_PUSH_PREVALIDATE"}
    )
    assert call.call_args_list[0].args[0][:5] == ["/usr/sbin/taskpolicy", "-a", "git", "hook", "run"]
    args, kwargs = call.call_args
    assert args[0] == ["/usr/sbin/taskpolicy", "-a", "git", "push", "origin", "HEAD:refs/heads/test"]
    assert kwargs["env"]["PATH"].startswith(str(bindir) + ":")


def test_macos_policy_launcher_failure_never_retries_direct_git(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(module.sys, "platform", "darwin")
    monkeypatch.setenv("HUNTER_PUSH_VENV", str(tmp_path))
    bindir = tmp_path / "bin"
    bindir.mkdir()
    for tool in module.TOOLS:
        (bindir / tool).touch()
    with (
        patch.object(module, "hook_bound", return_value=True),
        patch.object(
            module, "publication_update", return_value=("origin", f"HEAD {'a' * 40} refs/heads/test {'b' * 40}\n")
        ),
        patch.object(module, "local_hook_command", return_value=["git", "hook", "run", "pre-push"]),
        patch.object(module.subprocess, "call", side_effect=FileNotFoundError("taskpolicy")) as call,
    ):
        assert module.main(["origin", "HEAD"]) == 70
    call.assert_called_once()
    assert "macOS push launcher" in capsys.readouterr().err


def test_macos_application_policy_does_not_run_without_hook(tmp_path, monkeypatch):
    monkeypatch.setattr(module.sys, "platform", "darwin")
    monkeypatch.setenv("HUNTER_PUSH_VENV", str(tmp_path))
    bindir = tmp_path / "bin"
    bindir.mkdir()
    for tool in module.TOOLS:
        (bindir / tool).touch()
    with (
        patch.object(module, "hook_bound", return_value=False),
        patch.object(module.subprocess, "call") as call,
    ):
        assert module.main(["origin", "HEAD"]) == 70
    call.assert_not_called()


def test_toolchain_preparation_is_idempotent_and_preserves_execution_inputs(tmp_path, monkeypatch):
    bindir = tmp_path / "bin"
    localbin = Path.home() / ".local" / "bin"
    monkeypatch.setenv("PATH", f"{bindir}:{localbin}:/usr/bin:{bindir}:{localbin}:/bin")
    monkeypatch.setenv("SDKROOT", "/actual-sdk")
    monkeypatch.setenv("CPATH", "/actual-headers")
    first = module.toolchain_environment(tmp_path)
    monkeypatch.setenv("PATH", first["PATH"])
    assert module.toolchain_environment(tmp_path) == first
    assert first["PATH"] == f"{bindir}:{localbin}:/usr/bin:/bin"
    assert first["SDKROOT"] == "/actual-sdk"
    assert first["CPATH"] == "/actual-headers"


def test_local_validation_uses_same_git_launcher_and_real_hook(tmp_path, monkeypatch):
    monkeypatch.setattr(module.sys, "platform", "darwin")
    monkeypatch.setenv("HUNTER_PUSH_VENV", str(tmp_path))
    monkeypatch.setenv("PATH", "/usr/bin")
    bindir = tmp_path / "bin"
    bindir.mkdir()
    for tool in module.TOOLS:
        (bindir / tool).touch()
    updates = tmp_path / "updates"
    updates.write_text(f"HEAD {'a' * 40} refs/heads/test {'b' * 40}\n")
    with (
        patch.object(module, "hook_bound", return_value=True),
        patch.object(module.subprocess, "run") as run,
        patch.object(
            module, "publication_update", return_value=("origin", f"HEAD {'a' * 40} refs/heads/test {'b' * 40}\n")
        ),
        patch.object(module.subprocess, "call", return_value=23) as call,
    ):
        run.return_value.returncode = 0
        run.return_value.stdout = "https://example.invalid/repo.git\n"
        assert module.main(["--validate-local", "origin", str(updates)]) == 23
        local_args, local_kwargs = call.call_args
        assert local_args[0] == [
            "/usr/sbin/taskpolicy",
            "-a",
            "git",
            "hook",
            "run",
            f"--to-stdin={updates}",
            "pre-push",
            "--",
            "origin",
            "https://example.invalid/repo.git",
        ]
        call.side_effect = [0, 23]
        assert module.main(["origin", "HEAD:refs/heads/test"]) == 23
        push_args, push_kwargs = call.call_args
        assert push_args[0][:4] == ["/usr/sbin/taskpolicy", "-a", "git", "push"]
        assert local_kwargs["env"] == {
            k: v for k, v in push_kwargs["env"].items() if k != "HUNTER_PUSH_TRANSPORT_PHASE"
        }
        assert local_kwargs["cwd"] == push_kwargs["cwd"]
        updates.write_text("")
        call.reset_mock()
        assert module.main(["--validate-local", "origin", str(updates)]) == 70
        call.assert_not_called()


def test_native_local_hook_reuses_actual_toolchain_and_preserves_input_changes(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    root.mkdir()
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    subprocess.run(["git", "-C", str(root), "config", "core.hooksPath", ".githooks"], check=True)
    subprocess.run(
        ["git", "-C", str(root), "remote", "add", "origin", "https://example.invalid/repo.git"],
        check=True,
    )
    hook_dir = root / ".githooks"
    hook_dir.mkdir()
    hook = hook_dir / "pre-push"
    hook.write_bytes((SCRIPT.parents[1] / ".githooks" / "pre-push").read_bytes())
    hook.chmod(0o755)
    scripts = root / "scripts"
    scripts.mkdir()
    probe = scripts / "hunter_pre_push.py"
    probe.write_text(
        "import json, os, sys\n"
        "from pathlib import Path\n"
        "Path('observed.json').write_text(json.dumps({"
        "'python': sys.executable, 'path': os.environ['PATH'], "
        "'compiler': os.environ.get('CPATH'), 'sdk': os.environ.get('SDKROOT'), "
        "'update': sys.stdin.read()}))\n"
        "raise SystemExit(29)\n"
    )
    target = tmp_path / "toolchain"
    bindir = target / "bin"
    bindir.mkdir(parents=True)
    for tool in module.TOOLS:
        if tool == "python":
            (bindir / tool).symlink_to(sys.executable)
        else:
            (bindir / tool).touch()
    monkeypatch.setattr(module, "__file__", str(scripts / "hunter_push.py"))
    monkeypatch.setenv("HUNTER_PUSH_VENV", str(target))
    monkeypatch.setenv("CPATH", "/first-real-compiler-input")
    updates = tmp_path / "updates"
    line = f"HEAD {'a' * 40} refs/heads/test {'b' * 40}\n"
    updates.write_text(line)
    args = ["--validate-local", "origin", str(updates)]
    assert module.main(args) == 29
    first = json.loads((root / "observed.json").read_text())
    monkeypatch.setenv("PATH", module.toolchain_environment(target)["PATH"])
    assert module.main(args) == 29
    second = json.loads((root / "observed.json").read_text())
    assert first == second
    assert first["update"] == line
    assert str(bindir) in first["path"].split(os.pathsep)
    assert first["compiler"].split(os.pathsep)[0] == "/first-real-compiler-input"
    monkeypatch.setenv("CPATH", "/changed-real-compiler-input")
    assert module.main(args) == 29
    changed = json.loads((root / "observed.json").read_text())
    assert changed["compiler"].split(os.pathsep)[0] == "/changed-real-compiler-input"
    assert changed["compiler"].split(os.pathsep)[1:] == first["compiler"].split(os.pathsep)[1:]
    assert changed != first


def test_non_splittable_hook_preserves_full_original_path_without_repeating_body(tmp_path, monkeypatch):
    monkeypatch.setattr(module.sys, "platform", "linux")
    monkeypatch.setenv("HUNTER_PUSH_VENV", str(tmp_path))
    bindir = tmp_path / "bin"
    bindir.mkdir()
    for tool in module.TOOLS:
        (bindir / tool).touch()
    with (
        patch.object(module, "hook_bound", return_value=True),
        patch.object(
            module, "publication_update", return_value=("origin", f"HEAD {'a' * 40} refs/heads/test {'b' * 40}\n")
        ),
        patch.object(module, "local_hook_command", return_value=["git", "hook", "run", "pre-push"]),
        patch.object(module.subprocess, "call", side_effect=[75, 0]) as call,
    ):
        assert module.main(["origin", "HEAD:refs/heads/test"]) == 0
    assert call.call_count == 2
    assert call.call_args_list[0].kwargs["env"]["HUNTER_PUSH_PREVALIDATE"] == "1"
    assert "HUNTER_PUSH_TRANSPORT_PHASE" not in call.call_args_list[1].kwargs["env"]


def test_already_published_head_skips_synthetic_validation_and_uses_real_git(tmp_path, monkeypatch):
    monkeypatch.setattr(module.sys, "platform", "linux")
    monkeypatch.setenv("HUNTER_PUSH_VENV", str(tmp_path))
    bindir = tmp_path / "bin"
    bindir.mkdir()
    for tool in module.TOOLS:
        (bindir / tool).touch()
    head = "a" * 40
    ref = "refs/heads/test"
    with patch.object(module.subprocess, "check_output", side_effect=["", head, f"{head}\t{ref}\n"]):
        assert module.publication_update(["origin", f"HEAD:{ref}"], tmp_path, {}) == ("origin", "")
    with (
        patch.object(module, "hook_bound", return_value=True),
        patch.object(module, "publication_update", return_value=("origin", "")),
        patch.object(module, "local_hook_command") as synthetic,
        patch.object(module, "run_git", return_value=2) as real,
    ):
        assert module.main(["origin", f"HEAD:{ref}"]) == 2  # actual hook can refuse if remote moves
    synthetic.assert_not_called()
    real.assert_called_once()
    assert real.call_args.args[0] == ["git", "push", "origin", f"HEAD:{ref}"]
    assert "HUNTER_PUSH_PREVALIDATE" not in real.call_args.args[2]
