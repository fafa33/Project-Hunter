"""Portable push launcher contract tests."""

import importlib.util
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
        patch.object(module.subprocess, "call", return_value=0) as call,
    ):
        assert module.main(["origin", "HEAD:refs/heads/test"]) == 0
    args, kwargs = call.call_args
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
        patch.object(module.subprocess, "call", return_value=124) as call,
    ):
        assert module.main(["origin", "HEAD:refs/heads/test"]) == 124
    bound.assert_called_once_with()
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
