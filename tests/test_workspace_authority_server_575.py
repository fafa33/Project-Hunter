"""Recovery input containment regressions for the Issue #575 authority server.

SonarCloud pythonsecurity:S8707 flagged the local ``--recover`` document path
reaching ``read_bytes`` without a trusted-root or symlink boundary.  These tests
pin the containment of both recovery inputs to the trusted authority directory
while proving that signature, checkpoint digest and fencing controls are intact.
"""

from __future__ import annotations

import base64
import hashlib
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import hunter_workspace_authority_server as server
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from hunter.automation.workspace_authority import (
    WorkspaceAuthorityMismatch,
    WorkspaceGrant,
    vars_grant,
)
from hunter.automation.workspace_sqlite_backend import WorkspaceSQLiteBackend, recovery_payload

_ISSUE = 587


def _authority_root(tmp_path: Path) -> Path:
    root = tmp_path / "authority"
    root.mkdir()
    return root.resolve()


def _owner_public(owner: Ed25519PrivateKey) -> bytes:
    return owner.public_key().public_bytes(Encoding.OpenSSH, PublicFormat.OpenSSH) + b" test\n"


def _pin_owner_key(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, owner_public: bytes) -> None:
    encoded = owner_public.split()[1]
    digest = hashlib.sha256(base64.b64decode(encoded, validate=True)).digest()
    fingerprint = "SHA256:" + base64.b64encode(digest).decode("ascii").rstrip("=")
    monkeypatch.setattr(server, "_OWNER_KEY_FINGERPRINT", fingerprint)
    home = tmp_path / "home"
    (home / ".ssh").mkdir(parents=True)
    (home / ".ssh" / "id_ed25519_git_signing.pub").write_bytes(owner_public)

    def fake_home(cls: type[Path]) -> Path:
        return home

    monkeypatch.setattr(Path, "home", classmethod(fake_home))


def _grant(tmp_path: Path, checkpoint: str) -> WorkspaceGrant:
    workspace = tmp_path / "workspace"
    workspace.mkdir(exist_ok=True)
    return WorkspaceGrant(
        repository="fafa33/Project-Hunter",
        issue=_ISSUE,
        task_scope_digest="a" * 64,
        workspace=str(workspace.resolve()),
        branch="issue-587-recovery",
        base_sha="b" * 40,
        head_sha="c" * 40,
        checkpoint=checkpoint,
        lease_owner="verified-owner",
        lease_token_digest=hashlib.sha256(b"lease").hexdigest(),
        lease_expiry=(datetime.now(UTC) + timedelta(minutes=5)).isoformat(),
        fencing=1,
        next_action="recover",
    )


def _signed_document(grant: WorkspaceGrant, owner: Ed25519PrivateKey) -> dict[str, object]:
    return {
        "grant": vars_grant(grant),
        "signature": base64.b64encode(owner.sign(recovery_payload(grant))).decode("ascii"),
    }


def test_recovery_input_rejects_parent_traversal(tmp_path: Path) -> None:
    root = _authority_root(tmp_path)
    outside = tmp_path / "outside.json"
    outside.write_text("{}", encoding="utf-8")

    with pytest.raises(ValueError, match="trusted recovery input boundary"):
        server._recovery_input_path(root / ".." / "outside.json", "--recover", (root,))


def test_recovery_input_rejects_absolute_path_outside_trusted_root(tmp_path: Path) -> None:
    root = _authority_root(tmp_path)
    outside = tmp_path / "outside.json"
    outside.write_text("{}", encoding="utf-8")

    with pytest.raises(ValueError, match="trusted recovery input boundary"):
        server._recovery_input_path(outside, "--recover", (root,))


def test_recovery_input_rejects_symlink_escape(tmp_path: Path) -> None:
    root = _authority_root(tmp_path)
    outside = tmp_path / "outside.json"
    outside.write_text("{}", encoding="utf-8")
    link = root / "document.json"
    link.symlink_to(outside)

    with pytest.raises(ValueError, match="through a symlink"):
        server._recovery_input_path(link, "--recover", (root,))


def test_recovery_rejects_inputs_outside_the_authority_root(tmp_path: Path) -> None:
    root = _authority_root(tmp_path)
    backend = WorkspaceSQLiteBackend(root / "authority.sqlite", authority_key=b"x" * 32)
    outside = tmp_path / "recovery.json"
    outside.write_text("{}", encoding="utf-8")

    with pytest.raises(WorkspaceAuthorityMismatch):
        server._recover(backend, outside, outside)
    with pytest.raises(WorkspaceAuthorityMismatch, match="unregistered issue"):
        backend.read_grant(_ISSUE)


def test_recovery_accepts_contained_signed_inputs_and_keeps_controls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _authority_root(tmp_path)
    checkpoint = root / "checkpoint.json"
    checkpoint.write_bytes(b'{"checkpoint":"signed"}\n')
    grant = _grant(tmp_path, hashlib.sha256(checkpoint.read_bytes()).hexdigest())
    owner = Ed25519PrivateKey.generate()
    _pin_owner_key(monkeypatch, tmp_path, _owner_public(owner))
    document = root / "recovery.json"
    document.write_text(json.dumps(_signed_document(grant, owner)), encoding="utf-8")
    verified: list[WorkspaceGrant] = []

    def verify(candidate: WorkspaceGrant, staged: Path) -> None:
        assert staged == checkpoint.resolve()
        assert hashlib.sha256(staged.read_bytes()).hexdigest() == candidate.checkpoint
        verified.append(candidate)

    monkeypatch.setattr(server, "_verify_manual_workspace", verify)
    backend = WorkspaceSQLiteBackend(root / "authority.sqlite", authority_key=b"x" * 32)

    server._recover(backend, document, checkpoint)

    assert backend.read_grant(_ISSUE) == grant
    assert verified == [grant]


def test_recovery_rejects_a_contained_document_with_a_foreign_signature(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _authority_root(tmp_path)
    checkpoint = root / "checkpoint.json"
    checkpoint.write_bytes(b'{"checkpoint":"signed"}\n')
    grant = _grant(tmp_path, hashlib.sha256(checkpoint.read_bytes()).hexdigest())
    owner = Ed25519PrivateKey.generate()
    attacker = Ed25519PrivateKey.generate()
    _pin_owner_key(monkeypatch, tmp_path, _owner_public(owner))
    document = root / "recovery.json"
    document.write_text(json.dumps(_signed_document(grant, attacker)), encoding="utf-8")
    backend = WorkspaceSQLiteBackend(root / "authority.sqlite", authority_key=b"x" * 32)

    with pytest.raises(WorkspaceAuthorityMismatch):
        server._recover(backend, document, checkpoint)
    with pytest.raises(WorkspaceAuthorityMismatch, match="unregistered issue"):
        backend.read_grant(_ISSUE)


def test_recovery_rejects_a_contained_checkpoint_with_the_wrong_digest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _authority_root(tmp_path)
    checkpoint = root / "checkpoint.json"
    checkpoint.write_bytes(b'{"checkpoint":"tampered"}\n')
    grant = _grant(tmp_path, "d" * 64)
    owner = Ed25519PrivateKey.generate()
    _pin_owner_key(monkeypatch, tmp_path, _owner_public(owner))
    document = root / "recovery.json"
    document.write_text(json.dumps(_signed_document(grant, owner)), encoding="utf-8")
    backend = WorkspaceSQLiteBackend(root / "authority.sqlite", authority_key=b"x" * 32)

    with pytest.raises(WorkspaceAuthorityMismatch, match="checkpoint digest"):
        server._recover(backend, document, checkpoint)
    with pytest.raises(WorkspaceAuthorityMismatch, match="unregistered issue"):
        backend.read_grant(_ISSUE)


@pytest.fixture
def signed_head_progression(tmp_path):
    import subprocess

    from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat

    repository = tmp_path / "git-workspace"
    repository.mkdir()
    key = Ed25519PrivateKey.generate()
    private = tmp_path / "fixture-signing-key"
    private.write_bytes(key.private_bytes(Encoding.PEM, PrivateFormat.OpenSSH, NoEncryption()))
    private.chmod(0o600)
    allowed = tmp_path / "fixture-allowed-signers"
    allowed.write_bytes(b"fixture@example.invalid " + _owner_public(key))

    def git(*args):
        return subprocess.check_output(
            ("/usr/bin/git", "-C", str(repository), *args), text=True, stderr=subprocess.PIPE
        ).strip()

    git("init", "--initial-branch=main")
    for name, value in [
        ("user.name", "Recovery Fixture"),
        ("user.email", "fixture@example.invalid"),
        ("gpg.format", "ssh"),
        ("user.signingkey", str(private)),
        ("gpg.ssh.allowedSignersFile", str(allowed)),
        ("commit.gpgsign", "true"),
    ]:
        git("config", name, value)
    git("commit", "--allow-empty", "-m", "previous signed checkpoint")
    before = git("rev-parse", "HEAD")
    git("commit", "--allow-empty", "-m", "published signed successor")
    after = git("rev-parse", "HEAD")
    return repository, before, after, git


def test_native_head_progression_accepts_signed_forward_history(tmp_path, signed_head_progression):
    from dataclasses import replace

    repository, before, after, _git = signed_head_progression
    previous = replace(_grant(tmp_path, "d" * 64), workspace=str(repository.resolve()), head_sha=before)
    current = replace(previous, head_sha=after, fencing=2)
    server._verify_head_progression(previous, current)


def test_native_head_progression_rejects_signed_divergence(tmp_path, signed_head_progression):
    from dataclasses import replace

    repository, before, after, git = signed_head_progression
    git("checkout", "-b", "divergent", before)
    git("commit", "--allow-empty", "-m", "unrelated signed sibling")
    sibling = git("rev-parse", "HEAD")
    previous = replace(_grant(tmp_path, "d" * 64), workspace=str(repository.resolve()), head_sha=after)
    current = replace(previous, head_sha=sibling, fencing=2)
    with pytest.raises(WorkspaceAuthorityMismatch):
        server._verify_head_progression(previous, current)


def test_native_head_progression_rejects_unsigned_successor(tmp_path, signed_head_progression):
    from dataclasses import replace

    repository, _before, after, git = signed_head_progression
    git("-c", "commit.gpgsign=false", "commit", "--allow-empty", "-m", "unsigned successor")
    previous = replace(_grant(tmp_path, "d" * 64), workspace=str(repository.resolve()), head_sha=after)
    current = replace(previous, head_sha=git("rev-parse", "HEAD"), fencing=2)
    with pytest.raises(WorkspaceAuthorityMismatch):
        server._verify_head_progression(previous, current)


def test_native_head_progression_rejects_changed_live_head(tmp_path, signed_head_progression):
    from dataclasses import replace

    repository, before, after, git = signed_head_progression
    previous = replace(_grant(tmp_path, "d" * 64), workspace=str(repository.resolve()), head_sha=before)
    current = replace(previous, head_sha=after, fencing=2)
    git("commit", "--allow-empty", "-m", "later signed change")
    with pytest.raises(WorkspaceAuthorityMismatch):
        server._verify_head_progression(previous, current)


@pytest.mark.parametrize("remote_matches", [True, False])
def test_forward_recovery_entry_point_keeps_exact_remote_binding(
    tmp_path, monkeypatch, signed_head_progression, remote_matches
):
    import subprocess
    from dataclasses import replace

    repository, before, after, git = signed_head_progression
    git("remote", "add", "origin", "https://github.com/fafa33/Project-Hunter.git")
    root = _authority_root(tmp_path)
    checkpoint = root / "checkpoint.md"
    checkpoint.write_bytes(b"original owner checkpoint\n")
    previous = replace(
        _grant(tmp_path, hashlib.sha256(checkpoint.read_bytes()).hexdigest()),
        workspace=str(repository.resolve()),
        branch="main",
        base_sha=before,
        head_sha=before,
        lease_expiry=(datetime.now(UTC) - timedelta(minutes=1)).isoformat(),
    )
    current = replace(
        previous, head_sha=after, fencing=2, lease_expiry=(datetime.now(UTC) + timedelta(minutes=5)).isoformat()
    )
    owner = Ed25519PrivateKey.generate()
    _pin_owner_key(monkeypatch, tmp_path, _owner_public(owner))
    document = root / "recovery.json"
    document.write_text(json.dumps(_signed_document(current, owner)), encoding="utf-8")
    backend = WorkspaceSQLiteBackend(root / "authority.sqlite", authority_key=b"x" * 32)
    backend.issue_exclusive(previous)
    native_run = subprocess.run
    observed = []

    def run(command, **kwargs):
        if command[0] == "/usr/local/Cellar/gh/2.104.0/bin/gh":
            observed.append(command[-1])
            if command[-1].endswith(f"/issues/{_ISSUE}"):
                value = {"number": _ISSUE, "state": "open"}
            else:
                value = {"object": {"sha": after if remote_matches else before}}
            return subprocess.CompletedProcess(command, 0, json.dumps(value), "")
        if command[0] == "/usr/sbin/lsof":
            return subprocess.CompletedProcess(command, 1, "", "")
        return native_run(command, **kwargs)

    monkeypatch.setattr(server.subprocess, "run", run)
    if remote_matches:
        server._recover(backend, document, checkpoint)
        assert backend.read_grant(_ISSUE) == current
        assert any(path.endswith(f"/issues/{_ISSUE}") for path in observed)
    else:
        with pytest.raises(WorkspaceAuthorityMismatch, match="exact remote lineage"):
            server._recover(backend, document, checkpoint)
        assert backend.read_grant(_ISSUE) == previous
