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
import tempfile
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
        # Keep the actual long hook execution outside the lifetime of the
        # publishing socket. Git still invokes its original bound pre-push
        # hook on the real transport; only its independently signed terminal
        # proof may eliminate repeated validation there.
        if len(argv) != 2 or not (argv[1] == "HEAD" or argv[1].startswith("HEAD:")):
            # Keep the existing canonical hook for non-splittable Git modes.
            return run_git(["git", "push", *argv], root, env)
        try:
            remote, update = publication_update(argv, root, env)
            if not update:
                # The advertised destination is already exact HEAD. Let real Git
                # invoke its bound hook if that fact changes before transport.
                return run_git(["git", "push", *argv], root, env)
            with tempfile.TemporaryDirectory(prefix="hunter-push-update-") as directory:
                updates = Path(directory) / "update"
                updates.write_text(update, encoding="utf-8")
                command = local_hook_command([remote, str(updates)], root, env)
                validated = run_git(command, root, {**env, "HUNTER_PUSH_PREVALIDATE": "1"})
            if validated == 75:
                # The hook refused to split before running any validation body.
                # Preserve the existing independently repairable full-hook path.
                return run_git(["git", "push", *argv], root, env)
            if validated:
                return validated
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            print(f"Hunter publication refused: {exc}", file=sys.stderr)
            return 70
        transport_env = {**env, "HUNTER_PUSH_TRANSPORT_PHASE": "1"}
        return run_git(["git", "push", *argv], root, transport_env)
    return run_git(command, root, env)


def publication_update(argv: list[str], root: Path, env: dict[str, str]) -> tuple[str, str]:
    """Obtain the exact single branch advertisement using a short read-only connection."""
    if len(argv) != 2 or not (argv[1] == "HEAD" or argv[1].startswith("HEAD:")):
        raise ValueError("use an exact single non-force update: <remote> HEAD:refs/heads/<branch>")
    remote = argv[0]
    if remote.startswith("-") or not remote:
        raise ValueError("invalid push remote")

    def read(*args: str) -> str:
        return subprocess.check_output(["git", *args], cwd=root, env=env, text=True, timeout=30).strip()

    target = read("symbolic-ref", "HEAD") if argv[1] == "HEAD" else argv[1].split(":", 1)[1]
    if not target.startswith("refs/"):
        target = "refs/heads/" + target
    if not target.startswith("refs/heads/"):
        raise ValueError("only a branch publication is permitted")
    read("check-ref-format", target)
    head = read("rev-parse", "HEAD")
    rows = read("ls-remote", "--refs", remote, target).splitlines()
    if len(rows) > 1:
        raise ValueError("ambiguous remote branch")
    remote_head = "0" * 40
    if rows:
        fields = rows[0].split()
        if len(fields) != 2 or fields[1] != target:
            raise ValueError("remote branch identity differs")
        remote_head = fields[0]
    if not all(re.fullmatch(r"[a-f0-9]{40}", sha) for sha in (head, remote_head)):
        raise ValueError("unavailable exact branch identity")
    return remote, "" if remote_head == head else f"HEAD {head} {target} {remote_head}\n"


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
    url = result.stdout.strip()
    if result.returncode or not url:
        # An explicit canonical Github URL is already a supported Git push
        # destination. Bind it to the same configured repository.
        def slug(value: str) -> str | None:
            match = re.fullmatch(
                r"(?:https://github\.com/|git@github\.com:)([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)\.git", value
            )
            return match.group(1) if match else None

        origin = subprocess.check_output(
            ["git", "remote", "get-url", "--push", "origin"], cwd=root, env=env, text=True, timeout=10
        ).strip()
        if slug(remote) is None or slug(remote) != slug(origin):
            raise ValueError("remote push URL unavailable or differs from canonical origin")
        url = remote
    return ["git", "hook", "run", f"--to-stdin={updates}", "pre-push", "--", remote, url]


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
