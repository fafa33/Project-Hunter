#!/usr/bin/env python3
"""Portable, fail-closed Hunter Git push launcher with a persistent toolchain.

Usage: python3 scripts/hunter_push.py [git-push-arguments]
Local validation (no push): python3 scripts/hunter_push.py --validate-local <remote> <git-hook-update-file>
Provision once per host: python3 scripts/hunter_push.py --setup
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import venv
from pathlib import Path

TOOLS = ("python", "ruff", "black", "mypy")
DEFAULT_HOME = Path.home() / ".local" / "share" / "hunter" / "push-venv"


def environment_path() -> Path:
    return Path(os.environ.get("HUNTER_PUSH_VENV", str(DEFAULT_HOME))).expanduser()


def toolchain_environment(target: Path) -> dict[str, str]:
    env = os.environ.copy()
    prefix = [str(target / "bin"), str(Path.home() / ".local" / "bin")]
    existing = env.get("PATH", "").split(os.pathsep)
    env["PATH"] = os.pathsep.join([*prefix, *(entry for entry in existing if entry not in prefix)])
    return env


def hook_bound(env: dict[str, str]) -> bool:
    root = Path(__file__).resolve().parents[1]
    hook = root / ".githooks" / "pre-push"
    result = subprocess.run(
        ["git", "config", "--get", "core.hooksPath"],
        cwd=root,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    return (
        result.returncode == 0 and result.stdout.strip() == ".githooks" and hook.is_file() and os.access(hook, os.X_OK)
    )


def setup(target: Path) -> int:
    if not (target / "bin" / "python").is_file():
        venv.EnvBuilder(with_pip=True).create(target)
    root = Path(__file__).resolve().parents[1]
    result = subprocess.call([str(target / "bin" / "python"), "-m", "pip", "install", "-e", f"{root}[dev]"])
    if result != 0:
        return result
    return subprocess.call([sys.executable, str(root / "scripts" / "install_hunter_git_hooks.py")])


def main(argv: list[str]) -> int:
    target = environment_path()
    if argv == ["--setup"]:
        return setup(target)
    missing = [name for name in TOOLS if not (target / "bin" / name).exists()]
    if missing:
        print(
            "Hunter push toolchain missing: " + ", ".join(missing) + "\nRun: python3 scripts/hunter_push.py --setup",
            file=sys.stderr,
        )
        return 70
    env = toolchain_environment(target)
    root = Path(__file__).resolve().parents[1]
    if not hook_bound(env):
        print("Hunter pre-push hook is not bound; run: python3 scripts/hunter_push.py --setup", file=sys.stderr)
        return 70
    if argv and argv[0] == "--validate-local":
        try:
            command = local_hook_command(argv[1:], root, env)
        except (OSError, ValueError) as exc:
            print(f"Hunter local validation refused: {exc}", file=sys.stderr)
            return 70
    else:
        command = ["git", "push", *argv]
    return run_git(command, root, env)


def local_hook_command(argv: list[str], root: Path, env: dict[str, str]) -> list[str]:
    """Run the bound hook with an explicit, non-deletion Git update, never a push."""
    if len(argv) != 2:
        raise ValueError("expected remote and exact Git hook update file")
    remote, update_path = argv
    updates = Path(update_path).resolve(strict=True)
    fields = updates.read_text().split()
    if (
        len(fields) != 4
        or not fields[2].startswith("refs/heads/")
        or not all(re.fullmatch(r"[0-9a-f]{40}", fields[index]) for index in (1, 3))
        or fields[1] == "0" * 40
    ):
        raise ValueError("expected exactly one non-deletion branch update")
    result = subprocess.run(
        ["git", "remote", "get-url", "--push", "--", remote],
        cwd=root,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode or not result.stdout.strip():
        raise ValueError("remote push URL unavailable")
    return ["git", "hook", "run", f"--to-stdin={updates}", "pre-push", "--", remote, result.stdout.strip()]


def run_git(command: list[str], root: Path, env: dict[str, str]) -> int:
    # A macOS Background LaunchAgent can throttle every descendant even
    # when nice is 0 and the host has idle CPU. Scope the system application
    # policy to Git and its hooks; leave the calling agent unchanged.
    if sys.platform == "darwin":
        command = ["/usr/sbin/taskpolicy", "-a", *command]
    try:
        return subprocess.call(command, cwd=root, env=env)
    except OSError as exc:
        print(f"Hunter could not start the Git launcher (macOS push launcher on Darwin): {exc}", file=sys.stderr)
        return 70


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
