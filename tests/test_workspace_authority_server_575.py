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
