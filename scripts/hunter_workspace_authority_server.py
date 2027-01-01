"""Start the private no-subscription Workspace Authority transport.

Expose only through an independently authenticated private tunnel; never
forward the writer credential to an agent or public workflow.
"""

from __future__ import annotations

import argparse
import base64
import fcntl
import hashlib
import json
import os
import pwd
import re
import secrets
import socket
import stat
import struct
import subprocess
import sys
import tempfile
import threading
from collections.abc import Callable
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

from cryptography.exceptions import InvalidSignature, UnsupportedAlgorithm
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from hunter.automation.workspace_authority import WorkspaceAuthorityMismatch, WorkspaceGrant
from hunter.automation.workspace_authority_http import WorkspaceAuthorityHTTPServer
from hunter.automation.workspace_provisioning import (
    _INITIAL_CHECKPOINT_FIELDS,
    WORKSPACE_OWNER_KEY_FINGERPRINT,
    _canonical_checkpoint_json,
    _checkpoint_fields,
    _initial_checkpoint_payload,
    _validate_initial_checkpoint_window,
    load_workspace_owner_verifying_key,
    verify_scope_transition_authorization,
)
from hunter.automation.workspace_sqlite_backend import WorkspaceSQLiteBackend

_OWNER_KEY_FINGERPRINT = WORKSPACE_OWNER_KEY_FINGERPRINT
_REPOSITORY = "fafa33/Project-Hunter"
_RECOVERY_ROOT_VARIABLE = "HUNTER_WORKSPACE_RECOVERY_ROOT"
_MAX_RECOVERY_INPUT_COMPONENTS = 64


def _recovery_roots(authority_path: Path | None) -> tuple[Path, ...]:
    """Trusted directories an operator may stage signed recovery inputs in.

    The authority database directory is provisioned by the trusted host, and an
    optional explicit recovery root may widen that boundary deliberately.  A
    caller-supplied CLI path never widens it.
    """

    candidates = [authority_path.parent] if authority_path is not None else []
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


def _recovery_git_environment() -> dict[str, str]:
    """Use the actual commit graph, never Writer-controlled ancestry overlays."""
    env = {name: value for name, value in os.environ.items() if not name.startswith("GIT_")}
    env.update(
        GIT_TERMINAL_PROMPT="0",
        GIT_OPTIONAL_LOCKS="0",
        GIT_NO_REPLACE_OBJECTS="1",
        GIT_GRAFT_FILE=os.devnull,
        GIT_SHALLOW_FILE=os.devnull,
        GIT_CONFIG_COUNT="1",
        GIT_CONFIG_KEY_0="core.commitGraph",
        GIT_CONFIG_VALUE_0="false",
    )
    return env


def _verify_manual_workspace(grant: WorkspaceGrant, checkpoint: Path, previous: WorkspaceGrant | None = None) -> None:
    workspace = Path(grant.workspace)
    if grant.repository != _REPOSITORY or checkpoint.resolve() != checkpoint:
        raise WorkspaceAuthorityMismatch("workspace recovery repository or checkpoint path")
    raw_checkpoint = checkpoint.read_bytes()
    if hashlib.sha256(raw_checkpoint).hexdigest() != grant.checkpoint:
        raise WorkspaceAuthorityMismatch("workspace recovery checkpoint digest")
    if previous is not None and (grant.head_sha, grant.checkpoint, grant.task_scope_digest) != (
        previous.head_sha,
        previous.checkpoint,
        previous.task_scope_digest,
    ):
        # The owner signature covers the new checkpoint digest. Bind its exact
        # successor claims and predecessor to the authenticated row, under the lock.
        record = json.loads(raw_checkpoint, object_pairs_hook=_checkpoint_fields)
        expected = {
            "repository": grant.repository,
            "issue": grant.issue,
            "base_sha": grant.base_sha,
            "head_sha": grant.head_sha,
            "task_scope_sha256": grant.task_scope_digest,
            "writer_principal": grant.lease_owner,
            "previous": {
                "head_sha": previous.head_sha,
                "checkpoint": previous.checkpoint,
                "task_scope_sha256": previous.task_scope_digest,
                "fencing": previous.fencing,
            },
        }
        if (
            not isinstance(record, dict)
            or any(record.get(key) != value for key, value in expected.items())
            or type(record["issue"]) is not int
            or type(record["previous"]["fencing"]) is not int
        ):
            raise WorkspaceAuthorityMismatch("workspace recovery checkpoint transition")
    env = _recovery_git_environment()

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
    if (
        not isinstance(main, str)
        or not isinstance(branch, str)
        or not re.fullmatch(r"[0-9a-f]{40}", main)
        or not re.fullmatch(r"[0-9a-f]{40}", branch)
        or (previous is None and branch != grant.head_sha)
    ):
        raise WorkspaceAuthorityMismatch("workspace recovery exact remote lineage")
    if previous is not None:
        # A local successor need not already be published; it must contain both
        # the previous authenticated HEAD and the independently read remote ref.
        git("merge-base", "--is-ancestor", previous.head_sha, grant.head_sha)
        git("merge-base", "--is-ancestor", branch, grant.head_sha)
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


def _authenticated_main(repository: str) -> str:
    """Read the exact signed main already deployed as the protected authority."""
    checkout = Path(__file__).resolve().parents[1]
    result = subprocess.run(
        ("/usr/local/Cellar/gh/2.104.0/bin/gh", "api", f"repos/{repository}/commits/main"),
        capture_output=True,
        text=True,
        check=True,
        timeout=10,
        env={k: v for k, v in os.environ.items() if k not in {"GH_TOKEN", "GITHUB_TOKEN"}},
    )
    facts = json.loads(result.stdout)
    main = facts.get("sha")
    if (
        not isinstance(main, str)
        or re.fullmatch(r"[a-f0-9]{40}", main) is None
        or facts.get("commit", {}).get("verification", {}).get("verified") is not True
        or main
        != subprocess.check_output(
            ("/usr/bin/git", "-C", str(checkout), "rev-parse", "HEAD"), text=True, timeout=10
        ).strip()
    ):
        raise WorkspaceAuthorityMismatch("workspace recovery protected main not authenticated")
    return main


def _clean_upstream_merge(
    git_bytes: Callable[..., bytes], base: str, writer: str, upstream: str, merged: str, path: str
) -> bool:
    """Recompute a clean textual merge without trusting candidate merge drivers."""

    def entry(revision: str) -> tuple[bytes, bytes] | None:
        raw = git_bytes("--literal-pathspecs", "ls-tree", "-z", revision, "--", path)
        records = [item for item in raw.split(b"\0") if item]
        if len(records) != 1:
            return None
        metadata, name = records[0].split(b"\t", 1)
        mode, kind, oid = metadata.split()
        if os.fsdecode(name) != path or kind != b"blob" or mode not in {b"100644", b"100755"}:
            return None
        return mode, oid

    original, local, remote, result = (entry(revision) for revision in (base, writer, upstream, merged))
    if original is None or local is None or remote is None or result is None:
        return False
    old_mode, local_mode, remote_mode, result_mode = original[0], local[0], remote[0], result[0]
    if local_mode != old_mode and remote_mode != old_mode and local_mode != remote_mode:
        return False
    expected_mode = remote_mode if local_mode == old_mode else local_mode
    if result_mode != expected_mode:
        return False
    with tempfile.TemporaryDirectory() as directory:
        files = [Path(directory) / name for name in ("local", "base", "main")]
        for destination, source in zip(files, (local, original, remote), strict=True):
            destination.write_bytes(git_bytes("cat-file", "blob", source[1].decode("ascii")))
        outcome = subprocess.run(
            ("/usr/bin/git", "merge-file", "-p", "--", *(str(file) for file in files)),
            capture_output=True,
            check=False,
            timeout=30,
            env={k: v for k, v in os.environ.items() if not k.startswith("GIT_")},
        )
    return outcome.returncode == 0 and outcome.stdout == git_bytes("cat-file", "blob", result[1].decode("ascii"))


def _verify_delegated_git_delta(
    git_bytes: Callable[..., bytes],
    previous_head: str,
    head: str,
    approved: set[str],
    authenticated_main: Callable[[], str],
) -> None:
    """Separate exact accepted-main integration from every Writer-authored change."""

    def paths(*args: str) -> set[str]:
        return {os.fsdecode(value) for value in git_bytes(*args).split(b"\0") if value}

    def changed(before: str, after: str) -> set[str]:
        return paths("diff", "--no-renames", "--name-only", "-z", before, after)

    # Working-tree and untracked changes are always attributed to the Writer.
    if (
        paths("diff", "--no-renames", "--name-only", "-z", "HEAD")
        | paths("ls-files", "--others", "--exclude-standard", "-z")
    ) - approved:
        raise WorkspaceAuthorityMismatch("delegated recovery changed path outside approved scope")

    # Read each new first-parent commit, not merely the terminal net diff:
    # a transient unauthorized edit cannot disappear behind a later merge.
    cursor = previous_head
    main: str | None = None
    for line in (
        git_bytes("rev-list", "--first-parent", "--reverse", "--parents", f"{previous_head}..{head}")
        .decode("ascii")
        .splitlines()
    ):
        commit, *parents = line.split()
        if not parents or parents[0] != cursor:
            raise WorkspaceAuthorityMismatch("delegated recovery writer lineage differs")
        outside = changed(cursor, commit) - approved
        if outside:
            if len(parents) != 2:
                raise WorkspaceAuthorityMismatch("delegated recovery changed path outside approved scope")
            if main is None:
                main = authenticated_main()
            upstream = parents[1]
            if upstream != main:
                # A formerly accepted main remains trusted if it lies on the
                # authenticated current main's exact first-parent lineage,
                # not merely on a merged side branch.
                ancestor = upstream
                for item in (
                    git_bytes("rev-list", "--first-parent", "--reverse", "--parents", f"{upstream}..{main}")
                    .decode("ascii")
                    .splitlines()
                ):
                    revision, *lineage = item.split()
                    if not lineage or lineage[0] != ancestor:
                        raise WorkspaceAuthorityMismatch("delegated recovery unverified Base transition")
                    ancestor = revision
                if ancestor != main:
                    raise WorkspaceAuthorityMismatch("delegated recovery unverified Base transition")
            bases = git_bytes("merge-base", "--all", cursor, upstream).decode("ascii").splitlines()
            if len(bases) != 1:
                raise WorkspaceAuthorityMismatch("delegated recovery ambiguous Base transition")
            base = bases[0]
            # An upstream change may also cleanly merge with already
            # authenticated Writer history. Recompute that exact three-way
            # result; a new local edit or conflict resolution outside scope
            # remains forbidden even if main touched the path.
            upstream_changes = changed(base, upstream)
            writer_history = changed(base, cursor)
            differs_from_upstream = changed(upstream, commit)
            for path in outside:
                if path not in upstream_changes:
                    raise WorkspaceAuthorityMismatch("delegated recovery changed path outside approved scope")
                if path not in writer_history and path not in differs_from_upstream:
                    continue
                if not _clean_upstream_merge(git_bytes, base, cursor, upstream, commit, path):
                    raise WorkspaceAuthorityMismatch("delegated recovery changed path outside approved scope")
        cursor = commit
    if cursor != head:
        raise WorkspaceAuthorityMismatch("delegated recovery writer lineage differs")


def _verify_delegated_scope(
    grant: WorkspaceGrant,
    previous: WorkspaceGrant | None,
    old_checkpoint: Path,
    scope_path: Path,
    checkpoint: Path,
    *,
    successor_scope: Path | None = None,
    authorization_document: Path | None = None,
    authorization_run_id: int | None = None,
) -> None:
    """Retain the prior scope unless the same Authorizer independently approved its exact successor."""
    from hunter.task_scope import TaskScopeContract, path_matches_scope_entry

    if previous is None:
        raise WorkspaceAuthorityMismatch("delegated recovery requires a previous grant")
    scope_bytes = scope_path.read_bytes()
    old_bytes = old_checkpoint.read_bytes()
    if (
        hashlib.sha256(scope_bytes).hexdigest() != previous.task_scope_digest
        or hashlib.sha256(old_bytes).hexdigest() != previous.checkpoint
    ):
        raise WorkspaceAuthorityMismatch("delegated recovery prior scope evidence")
    previous_record = json.loads(old_bytes, object_pairs_hook=_checkpoint_fields)
    current_record = json.loads(checkpoint.read_bytes(), object_pairs_hook=_checkpoint_fields)
    prior_scope = TaskScopeContract.from_dict(json.loads(scope_bytes, object_pairs_hook=_checkpoint_fields))
    before = previous_record.get("new_edit_paths")
    after = current_record.get("new_edit_paths")
    if (
        not isinstance(before, list)
        or not isinstance(after, list)
        or not all(isinstance(p, str) and p for p in before + after)
    ):
        raise WorkspaceAuthorityMismatch("delegated recovery edit scope differs")
    scope = prior_scope
    if len({successor_scope is None, authorization_document is None, authorization_run_id is None}) != 1:
        raise WorkspaceAuthorityMismatch("scope transition evidence incomplete")
    if successor_scope is not None and authorization_document is not None:
        from hunter.automation.issue_agent_control import load_configuration
        from hunter.automation.workspace_grant_transport import verify_github_run

        protected_checkout = Path(__file__).resolve().parents[1]
        configuration = load_configuration(protected_checkout)
        document = authorization_document.read_bytes()
        approval, signed_body = verify_scope_transition_authorization(
            document,
            repository=configuration.repository,
            owner_login=configuration.owner_login,
            verifying_key=configuration.authorization_verifying_key,
        )
        expected = {
            "version": 1,
            "repository": grant.repository,
            "issue": grant.issue,
            "branch": grant.branch,
            "base_sha": grant.base_sha,
            "head_sha": grant.head_sha,
            "control_sha": subprocess.check_output(
                ("/usr/bin/git", "-C", str(protected_checkout), "rev-parse", "HEAD"), text=True, timeout=10
            ).strip(),
            "previous_checkpoint": previous.checkpoint,
            "previous_scope_sha256": previous.task_scope_digest,
            "previous_fence": previous.fencing,
            "scope_task_id": prior_scope.task_id,
            "successor_scope_sha256": grant.task_scope_digest,
            "edit_paths": after,
        }
        new_bytes = successor_scope.read_bytes()
        if approval != expected or hashlib.sha256(new_bytes).hexdigest() != grant.task_scope_digest:
            raise WorkspaceAuthorityMismatch("scope transition predecessor or scope differs")
        scope = TaskScopeContract.from_dict(json.loads(new_bytes, object_pairs_hook=_checkpoint_fields))
        if scope.task_id != prior_scope.task_id or scope.branch_pattern != grant.branch:
            raise WorkspaceAuthorityMismatch("scope transition changed task or branch")
        # A signature by itself is insufficient: retrieve the exact public
        # envelope from the independently accepted protected Authorizer run.
        gh = "/usr/local/Cellar/gh/2.104.0/bin/gh"
        env = {k: v for k, v in os.environ.items() if k not in {"GH_TOKEN", "GITHUB_TOKEN"}}
        token = subprocess.check_output((gh, "auth", "token"), env=env, text=True, timeout=10).strip()
        assert authorization_run_id is not None
        run = verify_github_run(
            repository=grant.repository,
            run_id=authorization_run_id,
            token=token,
            head_sha=str(expected["control_sha"]),
            allowed_statuses=("completed",),
        )
        if (
            run.get("event") != "issues"
            or run.get("conclusion") != "success"
            or run.get("actor", {}).get("login") != configuration.owner_login
            or run.get("triggering_actor", {}).get("login") != configuration.owner_login
        ):
            raise WorkspaceAuthorityMismatch("scope transition protected Authorizer run differs")
        with tempfile.TemporaryDirectory() as directory:
            subprocess.run(
                (
                    gh,
                    "run",
                    "download",
                    str(authorization_run_id),
                    "--repo",
                    grant.repository,
                    "--name",
                    "hunter-workspace-scope-authorization",
                    "--dir",
                    directory,
                ),
                env=env,
                capture_output=True,
                check=True,
                timeout=30,
            )
            artifact = Path(directory) / "scope-authorization.json"
            if (
                artifact.is_symlink()
                or not artifact.is_file()
                or artifact.stat().st_size > 262144
                or artifact.read_bytes() != document
            ):
                raise WorkspaceAuthorityMismatch("scope transition Authorizer artifact differs")
        # A later owner edit/withdrawal invalidates an unconsumed receipt.
        # GitHub is read through the existing pinned local client, not candidate code.
        live = subprocess.run(
            ("/usr/local/Cellar/gh/2.104.0/bin/gh", "api", f"repos/{grant.repository}/issues/{grant.issue}"),
            capture_output=True,
            text=True,
            timeout=10,
            check=True,
            env={k: v for k, v in os.environ.items() if k not in {"GH_TOKEN", "GITHUB_TOKEN"}},
        )
        facts = json.loads(live.stdout)
        if (
            facts.get("body") != signed_body
            or facts.get("state") != "open"
            or facts.get("number") != grant.issue
            or "pull_request" in facts
            or not any(label.get("name") == "hunter-agent-execute" for label in facts.get("labels", []))
        ):
            raise WorkspaceAuthorityMismatch("owner scope transition withdrawn or changed")
    elif not set(after) <= set(before) or grant.task_scope_digest != previous.task_scope_digest:
        raise WorkspaceAuthorityMismatch("delegated recovery edit scope differs")
    if (
        scope.incompleteness()
        or scope.base_sha != grant.base_sha
        or any(
            not any(path_matches_scope_entry(p, a) for a in scope.allowed_paths)
            or any(path_matches_scope_entry(p, a) for a in scope.prohibited_paths)
            for p in after
        )
    ):
        raise WorkspaceAuthorityMismatch("delegated recovery edit scope differs")
    env = _recovery_git_environment()

    def git_bytes(*args: str) -> bytes:
        return subprocess.check_output(("/usr/bin/git", "-C", grant.workspace, *args), env=env, timeout=30)

    _verify_delegated_git_delta(
        git_bytes,
        previous.head_sha,
        grant.head_sha,
        set(after),
        lambda: _authenticated_main(grant.repository),
    )


def _recover(backend: WorkspaceSQLiteBackend, document: Path, checkpoint: Path) -> None:
    try:
        roots = _recovery_roots(backend.path)
        document_path = _recovery_input_path(document, "--recover", roots)
        checkpoint_path = _recovery_input_path(checkpoint, "--checkpoint", roots)
        if document_path.stat().st_size > 8192 or checkpoint_path.stat().st_size > 1048576:
            raise ValueError("oversized recovery input")
        envelope = json.loads(document_path.read_bytes())
        if not isinstance(envelope, dict):
            raise ValueError("recovery envelope fields")
        grant = WorkspaceGrant(**envelope["grant"])
        owner_key = load_workspace_owner_verifying_key(_OWNER_KEY_FINGERPRINT)
        if set(envelope) == {"grant", "signature"}:
            backend.recover_exclusive(
                grant,
                signature=base64.b64decode(envelope["signature"], validate=True),
                owner_key=owner_key,
                verify_workspace=lambda candidate, previous: _verify_manual_workspace(
                    candidate, checkpoint_path, previous
                ),
            )
        elif set(envelope) in (
            {"grant", "previous_lease_token_file", "previous_checkpoint_file", "scope_file"},
            {
                "grant",
                "previous_lease_token_file",
                "previous_checkpoint_file",
                "scope_file",
                "successor_scope_file",
                "scope_authorization_file",
                "scope_authorization_run_id",
            },
        ):
            token = _recovery_input_path(envelope["previous_lease_token_file"], "previous lease token", roots)
            previous_checkpoint = _recovery_input_path(
                envelope["previous_checkpoint_file"], "previous checkpoint", roots
            )
            scope = _recovery_input_path(envelope["scope_file"], "scope", roots)
            token_stat = token.stat()
            if (
                token_stat.st_uid != os.getuid()
                or token_stat.st_mode & 0o077
                or token_stat.st_size > 8192
                or any(p.stat().st_size > 1048576 for p in (scope, previous_checkpoint))
            ):
                raise ValueError("delegated recovery evidence containment")

            successor_scope = authorization_document = None
            authorization_run_id = None
            if "scope_authorization_file" in envelope:
                authorization_run_id = envelope["scope_authorization_run_id"]
                if type(authorization_run_id) is not int or authorization_run_id <= 0:
                    raise ValueError("invalid scope Authorizer run")
                successor_scope = _recovery_input_path(envelope["successor_scope_file"], "successor scope", roots)
                authorization_document = _recovery_input_path(
                    envelope["scope_authorization_file"], "scope Authorizer receipt", roots
                )
                if successor_scope.stat().st_size > 1048576 or authorization_document.stat().st_size > 262144:
                    raise ValueError("oversized scope transition evidence")

            def verify(candidate: WorkspaceGrant, previous: WorkspaceGrant | None) -> None:
                _verify_manual_workspace(candidate, checkpoint_path, previous)
                if authorization_document is None:
                    _verify_delegated_scope(candidate, previous, previous_checkpoint, scope, checkpoint_path)

            def verify_transition(candidate: WorkspaceGrant, previous: WorkspaceGrant) -> None:
                _verify_delegated_scope(
                    candidate,
                    previous,
                    previous_checkpoint,
                    scope,
                    checkpoint_path,
                    successor_scope=successor_scope,
                    authorization_document=authorization_document,
                    authorization_run_id=authorization_run_id,
                )

            backend.recover_exclusive(
                grant,
                signature=None,
                owner_key=owner_key,
                previous_lease_token=token.read_text(),
                verify_workspace=verify,
                verify_scope_transition=verify_transition if authorization_document is not None else None,
            )
        else:
            raise ValueError("recovery envelope fields")
    except WorkspaceAuthorityMismatch:
        raise
    except (OSError, ValueError, TypeError, KeyError, IndexError, subprocess.SubprocessError):
        raise WorkspaceAuthorityMismatch("workspace recovery evidence unavailable") from None


def _sign_with_owner_agent(owner: Ed25519PublicKey, payload: bytes) -> bytes:
    """Ask the existing owner SSH agent to sign the raw Ed25519 checkpoint payload."""
    agent_path = os.environ.get("SSH_AUTH_SOCK")
    if not agent_path or not os.path.isabs(agent_path):
        raise ValueError("local owner SSH agent unavailable")
    metadata = os.lstat(agent_path)
    if not stat.S_ISSOCK(metadata.st_mode) or metadata.st_uid != os.getuid():
        raise ValueError("invalid owner SSH agent socket")

    def ssh_string(data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + data

    key_blob = base64.b64decode(owner.public_bytes(Encoding.OpenSSH, PublicFormat.OpenSSH).split()[1], validate=True)
    # OpenSSH agent protocol: SSH_AGENTC_SIGN_REQUEST, public key, data, flags.
    request = bytes([13]) + ssh_string(key_blob) + ssh_string(payload) + bytes(4)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as agent:
        agent.settimeout(5)
        agent.connect(agent_path)
        agent.sendall(ssh_string(request))
        with agent.makefile("rb") as response:
            prefix = response.read(4)
            if len(prefix) != 4:
                raise ValueError("truncated owner SSH agent response")
            size = int.from_bytes(prefix, "big")
            # SSH_AGENT_SIGN_RESPONSE with precisely one Ed25519 signature blob.
            expected = bytes([14]) + struct.pack(">I", 83) + ssh_string(b"ssh-ed25519") + struct.pack(">I", 64)
            if size != len(expected) + 64:
                raise ValueError("owner SSH agent refused or returned an unexpected response")
            reply = response.read(size)
    if len(reply) != size or not reply.startswith(expected):
        raise ValueError("malformed owner SSH agent signature")
    return reply[len(expected) :]


@contextmanager
def _checkpoint_parent(path: Path):
    """Pin each absolute component without following symlinks."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    descriptor = os.open(path.anchor, flags)
    try:
        for component in path.parts[1:]:
            child = os.open(component, flags, dir_fd=descriptor)
            os.close(descriptor)
            descriptor = child
        metadata = os.fstat(descriptor)
        if metadata.st_uid != os.getuid() or metadata.st_mode & 0o022:
            raise ValueError("checkpoint directory is not owner-controlled")
        yield descriptor
    finally:
        os.close(descriptor)


def _publish_initial_checkpoint(parent: int, name: str, proof: bytes) -> None:
    temporary = ".initial-checkpoint-" + secrets.token_hex(16)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    descriptor = os.open(temporary, flags, 0o600, dir_fd=parent)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(proof + b"\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.link(temporary, name, src_dir_fd=parent, dst_dir_fd=parent, follow_symlinks=False)
    finally:
        os.unlink(temporary, dir_fd=parent)


def _sign_initial_checkpoint(source: Path, reference: str) -> Path:
    suffix = ".UNSIGNED.json"
    if not source.name.endswith(suffix) or not re.fullmatch(r"[a-f0-9]{64}", reference):
        raise ValueError("expected an unsigned checkpoint and exact SHA-256 reference")
    configured_db = os.environ.get("HUNTER_WORKSPACE_SQLITE_PATH")
    roots = _recovery_roots(Path(configured_db) if configured_db else None)
    source = _recovery_input_path(source, "--sign-initial-checkpoint", roots)
    with _checkpoint_parent(source.parent) as parent:
        return _sign_contained_initial_checkpoint(source, reference, suffix, parent)


def _sign_contained_initial_checkpoint(source: Path, reference: str, suffix: str, parent: int) -> Path:
    # Read a bounded regular file; do not follow a symlink or block on a FIFO.
    with os.fdopen(os.open(source.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent), "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError("checkpoint is not a regular file")
        data = stream.read(8193)
    if len(data) > 8192:
        raise ValueError("oversized checkpoint")
    body = json.loads(data, object_pairs_hook=_checkpoint_fields)
    if not isinstance(body, dict) or set(body) != _INITIAL_CHECKPOINT_FIELDS:
        raise ValueError("invalid unsigned checkpoint fields")
    base, scope = body["base_sha"], body["task_scope_sha256"]
    if (
        type(body["version"]) is not int
        or body["version"] != 1
        or type(body["issue"]) is not int
        or body["issue"] < 1
        or body["repository"] != _REPOSITORY
        or not isinstance(base, str)
        or not re.fullmatch(r"[a-f0-9]{40}", base)
        or body["head_sha"] != base
        or not isinstance(scope, str)
        or not re.fullmatch(r"[a-f0-9]{64}", scope)
    ):
        raise ValueError("invalid initial checkpoint lineage or scope")
    _validate_initial_checkpoint_window(body, datetime.now(UTC))
    payload = _initial_checkpoint_payload(body)
    if hashlib.sha256(payload).hexdigest() != reference:
        raise ValueError("checkpoint reference mismatch")
    output = source.with_name(source.name[: -len(suffix)] + ".signed.json")
    try:
        os.stat(output.name, dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError:
        pass
    else:
        raise ValueError("signed checkpoint already exists")
    if not (sys.stdin.isatty() and sys.stderr.isatty()):
        raise ValueError("an interactive owner terminal is required")
    print(_canonical_checkpoint_json(body).decode("ascii"), file=sys.stderr)
    print(f"Checkpoint SHA-256: {reference}", file=sys.stderr)
    if input("Type the full SHA-256 to authorize signing only: ") != reference:
        raise ValueError("owner did not authorize signing")
    with _checkpoint_parent(source.parent) as current:
        if not os.path.samestat(os.fstat(parent), os.fstat(current)):
            raise ValueError("checkpoint directory changed during authorization")
    owner = load_workspace_owner_verifying_key(_OWNER_KEY_FINGERPRINT)
    _validate_initial_checkpoint_window(body, datetime.now(UTC))
    signature = _sign_with_owner_agent(owner, payload)
    owner.verify(signature, payload)
    _validate_initial_checkpoint_window(body, datetime.now(UTC))
    proof = _canonical_checkpoint_json({**body, "signature": base64.b64encode(signature).decode("ascii")})
    with _checkpoint_parent(source.parent) as current:
        if not os.path.samestat(os.fstat(parent), os.fstat(current)):
            raise ValueError("checkpoint directory changed during signing")
        _publish_initial_checkpoint(parent, output.name, proof)
    return output


# Notification-only ingress on the existing private Authority process.
# The macOS rendezvous root must be root-owned and sticky; the private child
# grants only the already-authorized Reader named ACL access.
_WAKE_SHARED_ROOT = Path("/Users") / "Shared"
_WAKE_PATH = _WAKE_SHARED_ROOT / "hunter-canonicalization-wake" / "notify.sock"
_WAKE_READER_NAME = "_hunter666_reviewer"
_WAKE_READER_UID = 652
_WAKE_LIMIT = 64
WakeHint = tuple[int, int, int]


def parse_wake_hint(raw: bytes) -> WakeHint:
    match = re.fullmatch(rb"([1-9][0-9]{0,17}) ([1-9][0-9]{0,17}) (1)\n", raw)
    if match is None:
        raise ValueError("invalid canonicalization wake identity")
    return int(match[1]), int(match[2]), int(match[3])


class CanonicalizationWakeQueue:
    """Untrusted wake references in the existing owner-private SQLite store.

    A row is neither source intake evidence nor a grant. Completion marks only
    a successfully verified terminal continuation; B1 owns actual source proof.
    """

    def __init__(self, backend: WorkspaceSQLiteBackend) -> None:
        self.backend = backend
        with backend._connect() as conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS canonicalization_wakes ("
                "source INTEGER NOT NULL, knowledge INTEGER NOT NULL, attempt INTEGER NOT NULL,"
                "done INTEGER NOT NULL DEFAULT 0, outcome TEXT NOT NULL DEFAULT 'UNVERIFIED', PRIMARY KEY(source, knowledge, attempt))"
            )

    def record(self, hint: WakeHint) -> bool:
        if any(type(part) is not int for part in hint) or parse_wake_hint("{} {} {}\n".format(*hint).encode()) != hint:
            raise ValueError("invalid canonicalization wake identity")
        with self.backend._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if conn.execute(
                "SELECT 1 FROM canonicalization_wakes WHERE source=? AND knowledge=? AND attempt=?", hint
            ).fetchone():
                return False
            if conn.execute("SELECT COUNT(*) FROM canonicalization_wakes WHERE done=0").fetchone()[0] >= _WAKE_LIMIT:
                raise ValueError("canonicalization wake queue is full")
            conn.execute("INSERT INTO canonicalization_wakes(source, knowledge, attempt) VALUES(?,?,?)", hint)
            return True

    def pending(self) -> list[WakeHint]:
        with self.backend._connect() as conn:
            rows = conn.execute(
                "SELECT source, knowledge, attempt FROM canonicalization_wakes WHERE done=0 "
                "ORDER BY knowledge, source LIMIT ?",
                (_WAKE_LIMIT,),
            ).fetchall()
        return [(int(a), int(b), int(c)) for a, b, c in rows]

    def outcome(self, hint: WakeHint) -> str:
        with self.backend._connect() as conn:
            row = conn.execute(
                "SELECT outcome FROM canonicalization_wakes WHERE source=? AND knowledge=? AND attempt=?", hint
            ).fetchone()
        if row is None:
            raise ValueError("unregistered wake")
        return str(row[0])

    def drain(self, process: Callable[[WakeHint], str]) -> None:
        # One bounded batch on startup or a new native event, never a polling loop.
        for hint in self.pending():
            try:
                outcome = process(hint)
                if outcome not in {
                    "PENDING_DELTA",
                    "PENDING_ORPHAN",
                    "PENDING_ADJUDICATION",
                    "PREPARED",
                    "ALREADY_REPRESENTED",
                    "AWAITING_REVALIDATION",
                    "CANONICALIZED",
                    "NO-OP",
                    "BLOCKED",
                }:
                    raise ValueError("unknown continuation outcome")
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
                print(f"Canonicalization wake remains pending: {hint[1]} ({type(error).__name__})", file=sys.stderr)
                outcome = "BLOCKED"
            # This is delivery progress only, never signed knowledge or authority.
            with self.backend._connect() as conn:
                conn.execute(
                    "UPDATE canonicalization_wakes SET done=?, outcome=? WHERE source=? AND knowledge=? AND attempt=?",
                    (int(outcome in {"CANONICALIZED", "NO-OP"}), outcome, *hint),
                )

    def reconcile_startup(self, discover: Callable[[str], tuple[list[WakeHint], str]], initial: str) -> None:
        with self.backend._connect() as conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS canonicalization_wake_cursor (id INTEGER PRIMARY KEY CHECK(id=1), stamp TEXT NOT NULL)"
            )
            row = conn.execute("SELECT stamp FROM canonicalization_wake_cursor WHERE id=1").fetchone()
        stamp = row[0] if row else initial
        hints, end = discover(stamp)
        for hint in hints:
            self.record(hint)
        # Advance only after a complete bounded inventory and durable insertions.
        with self.backend._connect() as conn:
            conn.execute(
                "INSERT INTO canonicalization_wake_cursor VALUES(1,?) ON CONFLICT(id) DO UPDATE SET stamp=excluded.stamp",
                (end,),
            )


def _wake_peer_uid(connection: socket.socket) -> int:
    if sys.platform == "darwin":
        # Darwin xucred: version, uid, ngroups and supplementary groups.
        version, uid = struct.unpack_from("=II", connection.getsockopt(0, socket.LOCAL_PEERCRED, 256))
        if version != 0:
            raise ValueError("unsupported Unix peer credential version")
        return uid
    if sys.platform.startswith("linux") and hasattr(socket, "SO_PEERCRED"):
        _, uid, _ = struct.unpack("=iII", connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
        return uid
    raise ValueError("native Unix peer credentials unavailable")


def accept_wake(connection: socket.socket, queue: CanonicalizationWakeQueue, *, reader_uid: int) -> bool:
    try:
        # No reads, network calls or persistent work for a different peer.
        if _wake_peer_uid(connection) != reader_uid:
            return False
        connection.settimeout(2)
        raw = bytearray()
        while len(raw) <= 64:
            block = connection.recv(65 - len(raw))
            if not block:
                break
            raw.extend(block)
        hint = parse_wake_hint(bytes(raw))
        added = queue.record(hint)
        try:
            connection.sendall(b"ACCEPTED\n")
        except OSError:
            # Lost ACK after durable write does not lose the event.
            pass
        return added
    except (OSError, ValueError):
        return False


def _wake_acl_entries(listing: str) -> list[str]:
    """Parse native ACL rows one line at a time; never cross a line boundary."""
    entries = []
    for line in listing.splitlines():
        index, separator, entry = line.lstrip(" \t").partition(":")
        if separator and index.isascii() and index.isdecimal():
            entries.append(entry.lstrip(" \t"))
    return entries


def _wake_reader_acl(path: Path, permissions: str) -> None:
    """Grant only the existing isolated Reader, never all local users."""
    if sys.platform != "darwin" or pwd.getpwnam(_WAKE_READER_NAME).pw_uid != _WAKE_READER_UID:
        raise ValueError("approved isolated Reader identity or native ACL is unavailable")
    expected = f"user:{_WAKE_READER_NAME} allow {permissions}"

    def entries() -> list[str]:
        listing = subprocess.run(["/bin/ls", "-lde", str(path)], check=True, capture_output=True, text=True).stdout
        return _wake_acl_entries(listing)

    current = entries()
    if current not in ([], [expected]):
        raise ValueError("wake socket has an unexpected ACL")
    if not current:
        subprocess.run(["/bin/chmod", "+a", expected, str(path)], check=True)
    if entries() != [expected]:
        raise ValueError("wake socket Reader ACL differs from the approved principal")


def _wake_socket(path: Path) -> socket.socket:
    parent = path.parent
    production = path == _WAKE_PATH
    if production:
        shared = _WAKE_SHARED_ROOT.lstat()
        if not stat.S_ISDIR(shared.st_mode) or shared.st_uid != 0 or not shared.st_mode & stat.S_ISVTX:
            raise ValueError("wake socket shared parent is not protected")
    parent.mkdir(mode=0o700, exist_ok=True)
    info = parent.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o022:
        raise ValueError("wake socket directory is not owner controlled")
    if production:
        _wake_reader_acl(parent, "search")
    # Owner-only POSIX access; the Reader gets only the existing named ACL.
    os.chmod(parent, 0o700)
    if production:
        _wake_reader_acl(parent, "search")
    if path.exists() or path.is_symlink():
        previous = path.lstat()
        if not stat.S_ISSOCK(previous.st_mode) or previous.st_uid != os.geteuid():
            raise ValueError("wake socket path is not a prior owner socket")
        path.unlink()
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        listener.bind(str(path))
        os.chmod(path, 0o600)
        if production:
            _wake_reader_acl(path, "read,write")
        listener.listen(8)
        return listener
    except BaseException:
        listener.close()
        raise


def _run_wake_service(backend: WorkspaceSQLiteBackend, stop: threading.Event) -> None:
    # Production registration remains deliberately opt-in (separate installation
    # and activation approval). The identity is never chosen by the wake caller.
    from hunter_canonicalization_candidate_pr import discover_knowledge_wakes, process_knowledge_wake

    if pwd.getpwnam(_WAKE_READER_NAME).pw_uid != _WAKE_READER_UID:
        raise ValueError("approved isolated Reader identity changed")
    root = Path(__file__).resolve().parents[1]
    queue = CanonicalizationWakeQueue(backend)
    # Serialize instances even after lost sockets/restart, using existing private state.
    lock_path = backend.path.with_name("canonicalization-wake.lock")
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "rb") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        with _wake_socket(_WAKE_PATH) as listener:
            try:
                try:
                    queue.reconcile_startup(discover_knowledge_wakes, os.environ["HUNTER_CANONICALIZATION_WAKE_SINCE"])
                except (KeyError, OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
                    print(
                        f"Canonicalization wake startup reconciliation pending ({type(error).__name__})",
                        file=sys.stderr,
                    )

                def process(hint: WakeHint) -> str:
                    return process_knowledge_wake(hint, root=root, backend=backend)

                queue.drain(process)
                while not stop.is_set():
                    connection, _ = listener.accept()
                    with connection:
                        added = accept_wake(connection, queue, reader_uid=_WAKE_READER_UID)
                    if added:
                        queue.drain(process)
            finally:
                _WAKE_PATH.unlink(missing_ok=True)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--recover", type=Path)
    parser.add_argument("--checkpoint", type=Path)
    parser.add_argument("--sign-initial-checkpoint", type=Path)
    parser.add_argument("--checkpoint-reference")
    args = parser.parse_args()
    if args.sign_initial_checkpoint is not None or args.checkpoint_reference is not None:
        if not (args.sign_initial_checkpoint and args.checkpoint_reference) or args.recover or args.checkpoint:
            parser.error("initial signing needs both signing arguments and cannot be combined with recovery")
        try:
            output = _sign_initial_checkpoint(args.sign_initial_checkpoint, args.checkpoint_reference)
        except (
            OSError,
            EOFError,
            ValueError,
            TypeError,
            InvalidSignature,
            UnsupportedAlgorithm,
            WorkspaceAuthorityMismatch,
        ):
            parser.error("initial checkpoint signing refused; no Grant or workspace was issued")
        print(output)
        return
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
    backend = WorkspaceSQLiteBackend(Path(path), authority_key=key, owner_key=load_workspace_owner_verifying_key())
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
    stop = threading.Event()
    wake_worker = None
    if os.environ.get("HUNTER_CANONICALIZATION_WAKE_ENABLED") == "1":
        wake_worker = threading.Thread(target=_run_wake_service, args=(backend, stop), daemon=True)
        wake_worker.start()
    try:
        # Local loopback-only HTTP; remote access requires a separately authenticated encrypted tunnel.
        server.serve_forever()  # NOSONAR python:S5332 - never bound to a network interface
    finally:
        stop.set()
        server.server_close()
        if wake_worker is not None:
            wake_worker.join(timeout=3)


if __name__ == "__main__":
    main()
