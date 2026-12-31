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


@pytest.mark.parametrize(
    "case", ["valid", "noninteractive", "unapproved", "wrong_key", "modified", "expired", "replay", "swapped_parent"]
)
def test_initial_owner_signing_is_separate_from_admission(tmp_path, monkeypatch, case):
    import sys

    from hunter.automation.workspace_provisioning import verify_initial_checkpoint

    now = datetime.now(UTC)
    owner = Ed25519PrivateKey.generate()
    _pin_owner_key(monkeypatch, tmp_path, _owner_public(owner))
    base = "b" * 40
    scope = {"base_sha": base, "allowed_paths": ["a.py"]}

    def canonical(value):
        return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")

    payload = {
        "version": 1,
        "repository": "fafa33/Project-Hunter",
        "issue": 797,
        "base_sha": base,
        "head_sha": base,
        "task_scope_sha256": hashlib.sha256(canonical(scope)).hexdigest(),
        "issued_at": (now - timedelta(minutes=5)).isoformat(),
        "expires_at": (now + timedelta(minutes=-1 if case == "expired" else 10)).isoformat(),
    }
    reference = hashlib.sha256(b"hunter-workspace-initial-checkpoint-v1\x00" + canonical(payload)).hexdigest()
    trusted = _authority_root(tmp_path)
    monkeypatch.setenv("HUNTER_WORKSPACE_RECOVERY_ROOT", str(trusted))
    staging = trusted / "incoming"
    staging.mkdir()
    external = tmp_path / "external"
    external.mkdir()
    source = staging / "checkpoint.UNSIGNED.json"
    output = staging / "checkpoint.signed.json"
    if case == "modified":
        payload["issue"] = 798
    source.write_bytes(canonical(payload))
    if case == "replay":
        output.write_text("unchanged", encoding="ascii")
    private = Ed25519PrivateKey.generate() if case == "wrong_key" else owner
    calls = []

    def sign_with_agent(key, payload):
        calls.append(True)
        return private.sign(payload)

    def unexpected_backend(*args, **kwargs):
        pytest.fail("signing must not open the authority backend")

    monkeypatch.setattr(server, "_sign_with_owner_agent", sign_with_agent, raising=False)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: case != "noninteractive")
    monkeypatch.setattr(sys.stderr, "isatty", lambda: case != "noninteractive")

    def approve(_):
        if case == "swapped_parent":
            staging.rename(trusted / "old")
            staging.symlink_to(external, target_is_directory=True)
        return "no" if case == "unapproved" else reference

    monkeypatch.setattr("builtins.input", approve)
    monkeypatch.setattr(server, "WorkspaceSQLiteBackend", unexpected_backend)
    monkeypatch.setattr(
        sys, "argv", ["authority", "--sign-initial-checkpoint", str(source), "--checkpoint-reference", reference]
    )
    if case != "valid":
        with pytest.raises(SystemExit) as exc:
            server.main()
        assert exc.value.code == 2
        if case == "replay":
            assert output.read_text(encoding="ascii") == "unchanged"
        else:
            assert not output.exists()
        assert bool(calls) == (case == "wrong_key")
        assert list(external.iterdir()) == []
        return

    server.main()
    proof = output.read_text(encoding="ascii")
    auth = "anchored-task"
    verify = dict(
        repository=payload["repository"],
        issue=797,
        base_sha=base,
        checkpoint=reference,
        authorization_id=auth,
        task_scope={**scope, "task_id": auth},
        owner_key=owner.public_key(),
        now=now,
    )
    verify_initial_checkpoint(proof, **verify)
    assert source.read_bytes() == canonical(payload)
    assert (output.stat().st_mode & 0o777) == 0o600
    forged = {**json.loads(proof), "signature": base64.b64encode(b"0" * 64).decode()}
    for invalid_proof, args in [
        (json.dumps(forged), verify),
        (proof, {**verify, "authorization_id": "other"}),
        (proof, {**verify, "now": now + timedelta(hours=1)}),
    ]:
        with pytest.raises(WorkspaceAuthorityMismatch, match="initial checkpoint"):
            verify_initial_checkpoint(invalid_proof, **args)


def test_initial_signing_uses_real_ssh_agent_with_fixture_identity(tmp_path, monkeypatch):
    import os
    import shutil
    import subprocess
    import tempfile
    import time

    from cryptography.hazmat.primitives.serialization import NoEncryption, PrivateFormat

    if not (shutil.which("ssh-agent") and shutil.which("ssh-add")):
        pytest.skip("OpenSSH agent tools unavailable")
    owner = Ed25519PrivateKey.generate()
    _pin_owner_key(monkeypatch, tmp_path, _owner_public(owner))
    key = Path.home() / ".ssh/id_ed25519_git_signing"
    with key.open("xb") as stream:
        key.chmod(0o600)
        stream.write(owner.private_bytes(Encoding.PEM, PrivateFormat.OpenSSH, NoEncryption()))
    with tempfile.TemporaryDirectory(dir="/tmp") as directory:
        socket_path = directory + "/agent.sock"
        agent = subprocess.Popen(
            ["ssh-agent", "-D", "-a", socket_path], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
        )
        try:
            for _ in range(50):
                if os.path.exists(socket_path) or agent.poll() is not None:
                    break
                time.sleep(0.02)
            monkeypatch.setenv("SSH_AUTH_SOCK", socket_path)
            with pytest.raises(ValueError, match="refused"):
                server._sign_with_owner_agent(owner.public_key(), b"fixture only")
            subprocess.run(
                ["ssh-add", str(key)],
                check=True,
                capture_output=True,
                timeout=5,
            )
            payload = b"fixture only"
            verified = server.load_workspace_owner_verifying_key(server._OWNER_KEY_FINGERPRINT)
            verified.verify(server._sign_with_owner_agent(verified, payload), payload)
        finally:
            agent.terminate()
            agent.wait(timeout=5)


@pytest.mark.parametrize("kind", ["outside", "parent", "directory_link", "file_link", "unconfigured"])
def test_initial_signing_rejects_untrusted_paths_before_read(tmp_path, monkeypatch, kind):
    trusted = _authority_root(tmp_path)
    monkeypatch.delenv("HUNTER_WORKSPACE_SQLITE_PATH", raising=False)
    monkeypatch.setenv("HUNTER_WORKSPACE_RECOVERY_ROOT", str(trusted))
    external = tmp_path.resolve() / "external"
    external.mkdir()
    payload = external / "checkpoint.UNSIGNED.json"
    payload.write_bytes(b"not JSON: the signer must not read this")
    if kind == "parent":
        payload = trusted / ".." / "external" / payload.name
    elif kind == "directory_link":
        link = trusted / "link"
        link.symlink_to(external, target_is_directory=True)
        payload = link / payload.name
    elif kind == "file_link":
        link = trusted / payload.name
        link.symlink_to(payload)
        payload = link
    elif kind == "unconfigured":
        monkeypatch.delenv("HUNTER_WORKSPACE_RECOVERY_ROOT")
        payload = trusted / payload.name
        payload.write_bytes(b"not JSON")
    with pytest.raises(ValueError, match="trusted recovery input boundary"):
        server._sign_initial_checkpoint(payload, "a" * 64)


def test_b4_wake_socket_owner_only_and_exact_reader_acl():
    import os
    import pwd
    import stat
    import subprocess
    import sys
    import tempfile

    # Native ls header is not an ACL; no row may borrow text across lines.
    assert server._wake_acl_entries("srw-------+ 1 owner staff 0 Jan 1 12:00 socket\n 0: user:reader allow read\n") == [
        "user:reader allow read"
    ]
    assert server._wake_acl_entries(" 0:\n 1: group:staff allow read\n") == ["", "group:staff allow read"]
    assert server._wake_acl_entries(" " * 10_000 + "not an ACL\n") == []

    with tempfile.TemporaryDirectory(prefix="hunter-wake-", dir="/tmp") as directory:
        path = Path(directory) / "wake" / "notify.sock"
        with server._wake_socket(path):
            assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
            assert stat.S_IMODE(path.stat().st_mode) == 0o600
            # The real macOS Reader is already provisioned on the owner machine;
            # verify exact named ACL without modifying the live wake directory.
            if sys.platform == "darwin":
                try:
                    reader = pwd.getpwnam(server._WAKE_READER_NAME)
                except KeyError:
                    return
                assert reader.pw_uid == server._WAKE_READER_UID
                server._wake_reader_acl(path.parent, "search")
                server._wake_reader_acl(path, "read,write")
                server._wake_reader_acl(path.parent, "search")
                for target, allowed in ((path.parent, "search"), (path, "read,write")):
                    listing = subprocess.check_output(["/bin/ls", "-lde", str(target)], text=True)
                    assert f"user:{server._WAKE_READER_NAME} allow {allowed}" in listing
                    assert stat.S_IMODE(os.stat(target).st_mode) & 0o077 == 0
                subprocess.run(["/bin/chmod", "+a", "group:staff allow read", str(path)], check=True)
                with pytest.raises(ValueError, match="unexpected ACL"):
                    server._wake_reader_acl(path, "read,write")


def test_b4_wake_durable_dedup_and_restart(tmp_path):
    backend = WorkspaceSQLiteBackend(tmp_path / "authority.sqlite", authority_key=b"k" * 32)
    queue = server.CanonicalizationWakeQueue(backend)
    hint = server.parse_wake_hint(b"7001 8002 1\n")
    assert queue.record(hint)
    assert not queue.record(hint)
    seen = []
    queue.drain(lambda value: seen.append(value) or "PENDING_DELTA")
    assert seen == [hint]
    recovered = server.CanonicalizationWakeQueue(backend)
    recovered.drain(lambda value: seen.append(value) or "CANONICALIZED")
    assert seen == [hint, hint]
    recovered.drain(lambda value: pytest.fail("completed wake repeated"))
    assert not recovered.record(hint)


@pytest.mark.parametrize("raw", [b"0 1 1\n", b"1 2 2\n", b"1 2 1 extra\n", b"1 2 1", b"1 2 1\n\n", b"1 -2 1\n"])
def test_b4_wake_rejects_noncanonical_hint(raw):
    with pytest.raises(ValueError):
        server.parse_wake_hint(raw)


def test_b4_startup_recovery_checkpoint_moves_only_after_persistence(tmp_path):
    backend = WorkspaceSQLiteBackend(tmp_path / "authority.sqlite", authority_key=b"k" * 32)
    queue = server.CanonicalizationWakeQueue(backend)
    hints = [(7001, 8002, 1), (7003, 8004, 1)]
    observed = []

    def interrupted(stamp):
        observed.append(stamp)
        raise OSError("network unavailable")

    with pytest.raises(OSError):
        queue.reconcile_startup(interrupted, "initial")

    def complete(stamp):
        observed.append(stamp)
        return hints, "next"

    server.CanonicalizationWakeQueue(backend).reconcile_startup(complete, "initial")
    assert server.CanonicalizationWakeQueue(backend).pending() == hints
    queue.reconcile_startup(complete, "initial")
    assert observed == ["initial", "initial", "next"]
    assert queue.pending() == hints


def test_b4_wake_bounded_before_network_and_no_type_coercion(tmp_path, monkeypatch):
    backend = WorkspaceSQLiteBackend(tmp_path / "authority.sqlite", authority_key=b"k" * 32)
    queue = server.CanonicalizationWakeQueue(backend)
    monkeypatch.setattr(server, "_WAKE_LIMIT", 1)
    with pytest.raises(ValueError):
        queue.record((1, 2, True))
    assert queue.record((1, 2, 1))
    with pytest.raises(ValueError, match="full"):
        queue.record((3, 4, 1))
    assert queue.pending() == [(1, 2, 1)]


def test_b4_queue_retains_pending_outcomes_without_false_terminal(tmp_path):
    backend = WorkspaceSQLiteBackend(tmp_path / "authority.sqlite", authority_key=b"k" * 32)
    queue = server.CanonicalizationWakeQueue(backend)
    hints = [(1, 10, 1), (2, 20, 1), (3, 30, 1), (4, 40, 1)]
    for hint in hints:
        queue.record(hint)
    states = ["PENDING_DELTA", "PENDING_ORPHAN", "PENDING_ADJUDICATION", "CANONICALIZED"]
    queue.drain(lambda hint: states[hints.index(hint)])
    recovered = server.CanonicalizationWakeQueue(backend)
    assert recovered.pending() == hints[:3]
    assert [recovered.outcome(hint) for hint in hints] == states
