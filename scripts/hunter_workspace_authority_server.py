"""Start the private no-subscription Workspace Authority transport.

Expose only through an independently authenticated private tunnel; never
forward the writer credential to an agent or public workflow.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import subprocess
from pathlib import Path

from hunter.automation.workspace_authority import WorkspaceAuthorityMismatch, WorkspaceGrant
from hunter.automation.workspace_authority_http import WorkspaceAuthorityHTTPServer
from hunter.automation.workspace_provisioning import (
    WORKSPACE_OWNER_KEY_FINGERPRINT,
    load_workspace_owner_verifying_key,
)
from hunter.automation.workspace_sqlite_backend import WorkspaceSQLiteBackend

_OWNER_KEY_FINGERPRINT = WORKSPACE_OWNER_KEY_FINGERPRINT
_REPOSITORY = "fafa33/Project-Hunter"
_RECOVERY_ROOT_VARIABLE = "HUNTER_WORKSPACE_RECOVERY_ROOT"
_MAX_RECOVERY_INPUT_COMPONENTS = 64


def _recovery_roots(authority_path: Path) -> tuple[Path, ...]:
    """Trusted directories an operator may stage signed recovery inputs in.

    The authority database directory is provisioned by the trusted host, and an
    optional explicit recovery root may widen that boundary deliberately.  A
    caller-supplied CLI path never widens it.
    """

    candidates = [authority_path.parent]
    extra = os.environ.get(_RECOVERY_ROOT_VARIABLE, "")
    if extra:
        candidates.append(Path(extra))
    roots: list[Path] = []
    for candidate in candidates:
        try:
            root = candidate.resolve(strict=True)
        except OSError:
            continue
        if root.is_dir():
            roots.append(root)
    if not roots:
        raise ValueError("no trusted recovery input boundary is available")
    return tuple(roots)


def _recovery_input_path(raw: object, option: str, roots: tuple[Path, ...]) -> Path:
    """Resolve one recovery input inside a trusted root, never through a symlink."""

    candidate = Path(str(raw))
    if ".." in candidate.parts or len(candidate.parts) > _MAX_RECOVERY_INPUT_COMPONENTS:
        raise ValueError(f"{option} is outside the trusted recovery input boundary")
    absolute = candidate if candidate.is_absolute() else Path.cwd() / candidate
    for root in roots:
        if not absolute.is_relative_to(root):
            continue
        current = root
        for part in absolute.relative_to(root).parts:
            current = current / part
            if current.is_symlink():
                raise ValueError(f"{option} escapes the trusted recovery input boundary through a symlink")
        try:
            resolved = absolute.resolve(strict=True)
        except OSError as error:
            raise ValueError(f"{option} is unreadable ({type(error).__name__})") from error
        if not resolved.is_relative_to(root) or not resolved.is_file():
            raise ValueError(f"{option} is outside the trusted recovery input boundary")
        return resolved
    raise ValueError(f"{option} is outside the trusted recovery input boundary")


def _verify_head_progression(previous: WorkspaceGrant, current: WorkspaceGrant) -> None:
    """Verify signed forward history without accepting candidate execution or flags."""
    previous.validate()
    current.validate()
    workspace = Path(current.workspace)
    if previous.workspace != current.workspace or workspace.resolve(strict=True) != workspace:
        raise WorkspaceAuthorityMismatch("workspace recovery HEAD progression workspace")
    env = {name: value for name, value in os.environ.items() if not name.startswith("GIT_")}
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_OPTIONAL_LOCKS"] = "0"

    def git(*args: str) -> str:
        result = subprocess.run(
            ("/usr/bin/git", "-C", str(workspace), *args),
            capture_output=True,
            text=True,
            env=env,
            timeout=10,
            check=True,
        )
        return result.stdout.strip()

    try:
        if git("rev-parse", "--show-toplevel") != str(workspace):
            raise WorkspaceAuthorityMismatch("workspace recovery HEAD progression workspace")
        git("merge-base", "--is-ancestor", previous.head_sha, current.head_sha)
        git("verify-commit", current.head_sha)
        if git("rev-parse", "HEAD") != current.head_sha:
            raise WorkspaceAuthorityMismatch("workspace recovery HEAD moved")
    except (OSError, subprocess.SubprocessError):
        raise WorkspaceAuthorityMismatch("workspace recovery signed HEAD progression unverified") from None


def _verify_manual_workspace(grant: WorkspaceGrant, checkpoint: Path) -> None:
    workspace = Path(grant.workspace)
    if grant.repository != _REPOSITORY or checkpoint.resolve() != checkpoint:
        raise WorkspaceAuthorityMismatch("workspace recovery repository or checkpoint path")
    if hashlib.sha256(checkpoint.read_bytes()).hexdigest() != grant.checkpoint:
        raise WorkspaceAuthorityMismatch("workspace recovery checkpoint digest")
    env = {name: value for name, value in os.environ.items() if not name.startswith("GIT_")}
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_OPTIONAL_LOCKS"] = "0"

    def git(*args: str) -> str:
        result = subprocess.run(
            ("/usr/bin/git", "-C", str(workspace), *args),
            capture_output=True,
            text=True,
            env=env,
            timeout=10,
            check=True,
        )
        return result.stdout.strip()

    if (
        git("rev-parse", "--show-toplevel") != str(workspace)
        or git("rev-parse", "HEAD") != grant.head_sha
        or git("symbolic-ref", "HEAD") != f"refs/heads/{grant.branch}"
    ):
        raise WorkspaceAuthorityMismatch("workspace recovery exact local lineage")
    remote = f"https://github.com/{grant.repository}.git"
    if git("remote", "get-url", "origin") not in {remote, f"git@github.com:{grant.repository}.git"}:
        raise WorkspaceAuthorityMismatch("workspace recovery origin")
    git("check-ref-format", f"refs/heads/{grant.branch}")

    def github(path: str) -> dict:
        result = subprocess.run(
            ("/usr/local/Cellar/gh/2.104.0/bin/gh", "api", path),
            capture_output=True,
            text=True,
            env={name: value for name, value in env.items() if name not in {"GH_TOKEN", "GITHUB_TOKEN"}},
            timeout=10,
            check=True,
        )
        return json.loads(result.stdout)

    prefix = f"repos/{grant.repository}"
    main = github(f"{prefix}/git/ref/heads/main")["object"]["sha"]
    branch = github(f"{prefix}/git/ref/heads/{grant.branch}")["object"]["sha"]
    if branch != grant.head_sha or not isinstance(main, str):
        raise WorkspaceAuthorityMismatch("workspace recovery exact remote lineage")
    git("merge-base", "--is-ancestor", grant.base_sha, main)
    git("merge-base", "--is-ancestor", grant.base_sha, grant.head_sha)
    facts = github(f"{prefix}/issues/{grant.issue}")
    if facts.get("number") != grant.issue or facts.get("state") != "open" or "pull_request" in facts:
        raise WorkspaceAuthorityMismatch("workspace recovery governing issue")
    for marker in ("index.lock", "rebase-merge", "rebase-apply", "MERGE_HEAD", "CHERRY_PICK_HEAD"):
        if (Path(git("rev-parse", "--absolute-git-dir")) / marker).exists():
            raise WorkspaceAuthorityMismatch("workspace recovery Git operation is active")
    handles = subprocess.run(
        ("/usr/sbin/lsof", "-a", "-d", "cwd", "+D", str(workspace), "-Fp"),
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    if handles.returncode != 1 or handles.stdout or handles.stderr:
        raise WorkspaceAuthorityMismatch("workspace recovery exclusive handoff unverified")
    if git("rev-parse", "HEAD") != grant.head_sha:
        raise WorkspaceAuthorityMismatch("workspace recovery HEAD moved")


def _recover(backend: WorkspaceSQLiteBackend, document: Path, checkpoint: Path) -> None:
    try:
        roots = _recovery_roots(backend.path)
        document_path = _recovery_input_path(document, "--recover", roots)
        checkpoint_path = _recovery_input_path(checkpoint, "--checkpoint", roots)
        if document_path.stat().st_size > 8192 or checkpoint_path.stat().st_size > 1048576:
            raise ValueError("oversized recovery input")
        envelope = json.loads(document_path.read_bytes())
        if set(envelope) != {"grant", "signature"}:
            raise ValueError("recovery envelope fields")
        grant = WorkspaceGrant(**envelope["grant"])
        signature = base64.b64decode(envelope["signature"], validate=True)
        owner_key = load_workspace_owner_verifying_key(_OWNER_KEY_FINGERPRINT)
        backend.recover_exclusive(
            grant,
            signature=signature,
            owner_key=owner_key,
            verify_workspace=lambda candidate: _verify_manual_workspace(candidate, checkpoint_path),
            verify_head_progression=_verify_head_progression,
        )
    except WorkspaceAuthorityMismatch:
        raise
    except (OSError, ValueError, TypeError, KeyError, IndexError, subprocess.SubprocessError):
        raise WorkspaceAuthorityMismatch("workspace recovery evidence unavailable") from None


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--recover", type=Path)
    parser.add_argument("--checkpoint", type=Path)
    args = parser.parse_args()
    if bool(args.recover) != bool(args.checkpoint):
        parser.error("--recover and --checkpoint must be supplied together")
    # Restrict newly created SQLite files and journals to the trusted user.
    os.umask(0o077)
    path = os.environ.get("HUNTER_WORKSPACE_SQLITE_PATH", "")
    key_hex = os.environ.get("HUNTER_WORKSPACE_AUTHORITY_KEY_HEX", "")
    reader = os.environ.get("HUNTER_WORKSPACE_READER_TOKEN", "")
    writer = os.environ.get("HUNTER_WORKSPACE_WRITER_TOKEN", "")
    try:
        key = bytes.fromhex(key_hex)
    except ValueError:
        raise WorkspaceAuthorityMismatch("invalid authority key") from None
    backend = WorkspaceSQLiteBackend(Path(path), authority_key=key)
    if args.recover and args.checkpoint:
        _recover(backend, args.recover, args.checkpoint)
        return
    server = WorkspaceAuthorityHTTPServer(
        (
            "127.0.0.1",
            (
                0
                if os.environ.get("HUNTER_WORKSPACE_PORT") == "0"
                else int(os.environ.get("HUNTER_WORKSPACE_PORT", "8765"))
            ),
        ),
        backend=backend,
        reader_token=reader,
        writer_token=writer,
    )
    try:
        # Local loopback-only HTTP; remote access requires a separately authenticated encrypted tunnel.
        server.serve_forever()  # NOSONAR python:S5332 - never bound to a network interface
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
