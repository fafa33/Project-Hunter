"""Durable transactional registry regressions for Issue #575."""

from __future__ import annotations

import hashlib
import sqlite3
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from hunter.automation.workspace_authority import WorkspaceAuthorityMismatch, WorkspaceGrant
from hunter.automation.workspace_sqlite_backend import WorkspaceSQLiteBackend


def test_durable_exclusive_issue_and_workspace_and_lease(tmp_path: Path) -> None:
    now = datetime(2026, 11, 22, tzinfo=UTC)
    token = "secret"
    grant = WorkspaceGrant(
        repository="fafa33/Project-Hunter",
        issue=575,
        task_scope_digest="a" * 64,
        workspace=str(tmp_path / "workspace"),
        branch="issue-575-aaaa",
        base_sha="b" * 40,
        head_sha="b" * 40,
        checkpoint="signed-1",
        lease_owner="issuer-1",
        lease_token_digest=hashlib.sha256(token.encode()).hexdigest(),
        lease_expiry=(now + timedelta(minutes=30)).isoformat(),
        fencing=1,
        next_action="dispatch",
    )
    path = tmp_path / "authority.sqlite"
    first = WorkspaceSQLiteBackend(path, authority_key=b"x" * 32)
    second = WorkspaceSQLiteBackend(path, authority_key=b"x" * 32)
    first.issue_exclusive(grant)
    assert second.read_grant(575) == grant
    with pytest.raises(WorkspaceAuthorityMismatch, match="existing issue"):
        second.issue_exclusive(grant)
    with pytest.raises(WorkspaceAuthorityMismatch, match="workspace"):
        second.issue_exclusive(replace(grant, issue=576))
    with pytest.raises(WorkspaceAuthorityMismatch, match="lease ownership"):
        second.renew_owned_lease(issue=575, owner="attacker", lease_token=token, now=now)
    second.renew_owned_lease(issue=575, owner="issuer-1", lease_token=token, now=now + timedelta(minutes=10))
    renewed = first.read_grant(575)
    assert replace(renewed, lease_expiry=grant.lease_expiry) == grant
    with pytest.raises(WorkspaceAuthorityMismatch, match="expired lease"):
        first.renew_owned_lease(issue=575, owner="issuer-1", lease_token=token, now=now + timedelta(hours=2))
    with sqlite3.connect(path) as conn:
        conn.execute("UPDATE workspace_grants SET body='{}' WHERE issue=575")
    with pytest.raises(WorkspaceAuthorityMismatch, match="integrity"):
        second.read_grant(575)


def test_signed_recovery_is_fenced_and_replay_safe(tmp_path: Path) -> None:
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    from hunter.automation.workspace_sqlite_backend import recovery_payload

    now = datetime.now(UTC)
    workspace = tmp_path / "existing"
    workspace.mkdir()
    grant = WorkspaceGrant(
        repository="fafa33/Project-Hunter",
        issue=587,
        task_scope_digest="a" * 64,
        workspace=str(workspace),
        branch="issue-587-market-evidence",
        base_sha="b" * 40,
        head_sha="c" * 40,
        checkpoint="d" * 64,
        lease_owner="verified-owner",
        lease_token_digest=hashlib.sha256(b"lease").hexdigest(),
        lease_expiry=(now + timedelta(minutes=5)).isoformat(),
        fencing=1,
        next_action="recover",
    )
    owner = Ed25519PrivateKey.generate()
    backend = WorkspaceSQLiteBackend(tmp_path / "authority.sqlite", authority_key=b"x" * 32)
    signature = owner.sign(recovery_payload(grant))
    with pytest.raises(WorkspaceAuthorityMismatch, match="signature"):
        backend.recover_exclusive(
            grant,
            signature=signature,
            owner_key=Ed25519PrivateKey.generate().public_key(),
            verify_workspace=lambda _: None,
        )
    backend.recover_exclusive(grant, signature=signature, owner_key=owner.public_key(), verify_workspace=lambda _: None)
    assert backend.read_grant(587) == grant
    with pytest.raises(WorkspaceAuthorityMismatch, match="fencing"):
        backend.recover_exclusive(
            grant, signature=signature, owner_key=owner.public_key(), verify_workspace=lambda _: None
        )


def _forward_recovery_case(tmp_path):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    workspace = (tmp_path / "forward-workspace").resolve()
    workspace.mkdir()
    now = datetime.now(UTC)
    previous = WorkspaceGrant(
        repository="fafa33/Project-Hunter",
        issue=575,
        task_scope_digest="a" * 64,
        workspace=str(workspace),
        branch="issue-575-forward",
        base_sha="b" * 40,
        head_sha="c" * 40,
        checkpoint="d" * 64,
        lease_owner="retired-writer",
        lease_token_digest=hashlib.sha256(b"fixture-lease").hexdigest(),
        lease_expiry=(now - timedelta(minutes=1)).isoformat(),
        fencing=1,
        next_action="recover",
    )
    current = replace(
        previous,
        head_sha="e" * 40,
        lease_owner="authorized-successor",
        lease_expiry=(now + timedelta(minutes=5)).isoformat(),
        fencing=2,
    )
    backend = WorkspaceSQLiteBackend(tmp_path / "forward.sqlite", authority_key=b"x" * 32)
    backend.issue_exclusive(previous)
    return backend, Ed25519PrivateKey.generate(), previous, current


def test_forward_recovery_requires_owner_signature_and_verified_previous_head(tmp_path):
    from hunter.automation.workspace_sqlite_backend import recovery_payload

    backend, owner, previous, current = _forward_recovery_case(tmp_path)
    calls = []
    backend.recover_exclusive(
        current,
        signature=owner.sign(recovery_payload(current)),
        owner_key=owner.public_key(),
        verify_head_progression=lambda old, new: calls.append((old, new)),
        verify_workspace=lambda new: calls.append(new),
    )
    assert calls == [(previous, current), current]
    assert backend.read_grant(575) == current


def test_forward_recovery_without_trusted_ancestry_verifier_stays_closed(tmp_path):
    from hunter.automation.workspace_sqlite_backend import recovery_payload

    backend, owner, previous, current = _forward_recovery_case(tmp_path)
    with pytest.raises(WorkspaceAuthorityMismatch, match="HEAD progression"):
        backend.recover_exclusive(
            current,
            signature=owner.sign(recovery_payload(current)),
            owner_key=owner.public_key(),
            verify_workspace=lambda _: None,
        )
    assert backend.read_grant(575) == previous


def test_forward_recovery_invalid_owner_signature_never_reaches_verifiers(tmp_path):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    from hunter.automation.workspace_sqlite_backend import recovery_payload

    backend, owner, previous, current = _forward_recovery_case(tmp_path)
    foreign = Ed25519PrivateKey.generate()
    calls = []
    with pytest.raises(WorkspaceAuthorityMismatch, match="signature"):
        backend.recover_exclusive(
            current,
            signature=foreign.sign(recovery_payload(current)),
            owner_key=owner.public_key(),
            verify_head_progression=lambda *args: calls.append(args),
            verify_workspace=lambda *args: calls.append(args),
        )
    assert calls == [] and backend.read_grant(575) == previous


@pytest.mark.parametrize(
    "field,value",
    [
        ("repository", "fafa33/Other"),
        ("issue", 576),
        ("branch", "issue-575-expanded"),
        ("base_sha", "f" * 40),
        ("checkpoint", "f" * 64),
        ("task_scope_digest", "f" * 64),
    ],
)
def test_forward_recovery_rejects_scope_or_lineage_expansion(tmp_path, field, value):
    from hunter.automation.workspace_sqlite_backend import recovery_payload

    backend, owner, previous, current = _forward_recovery_case(tmp_path)
    altered = replace(current, **{field: value})
    calls = []
    with pytest.raises(WorkspaceAuthorityMismatch):
        backend.recover_exclusive(
            altered,
            signature=owner.sign(recovery_payload(altered)),
            owner_key=owner.public_key(),
            verify_head_progression=lambda *args: calls.append(args),
            verify_workspace=lambda *args: calls.append(args),
        )
    assert calls == [] and backend.read_grant(575) == previous


def test_forward_recovery_rejects_workspace_rebinding(tmp_path):
    from hunter.automation.workspace_sqlite_backend import recovery_payload

    backend, owner, previous, current = _forward_recovery_case(tmp_path)
    other = tmp_path / "foreign-workspace"
    other.mkdir()
    altered = replace(current, workspace=str(other.resolve()))
    with pytest.raises(WorkspaceAuthorityMismatch, match="lineage"):
        backend.recover_exclusive(
            altered,
            signature=owner.sign(recovery_payload(altered)),
            owner_key=owner.public_key(),
            verify_head_progression=lambda *_: None,
            verify_workspace=lambda _: None,
        )
    assert backend.read_grant(575) == previous


@pytest.mark.parametrize("fence", [1, 3])
def test_forward_recovery_rejects_stale_or_skipped_fence(tmp_path, fence):
    from hunter.automation.workspace_sqlite_backend import recovery_payload

    backend, owner, previous, current = _forward_recovery_case(tmp_path)
    altered = replace(current, fencing=fence)
    with pytest.raises(WorkspaceAuthorityMismatch, match="fencing"):
        backend.recover_exclusive(
            altered,
            signature=owner.sign(recovery_payload(altered)),
            owner_key=owner.public_key(),
            verify_head_progression=lambda *_: None,
            verify_workspace=lambda _: None,
        )
    assert backend.read_grant(575) == previous


def test_forward_recovery_does_not_replace_active_ownership(tmp_path):
    from hunter.automation.workspace_sqlite_backend import recovery_payload

    backend, owner, previous, current = _forward_recovery_case(tmp_path)
    active = replace(previous, lease_expiry=current.lease_expiry)
    separate = WorkspaceSQLiteBackend(tmp_path / "active.sqlite", authority_key=b"x" * 32)
    separate.issue_exclusive(active)
    with pytest.raises(WorkspaceAuthorityMismatch, match="remains active"):
        separate.recover_exclusive(
            current,
            signature=owner.sign(recovery_payload(current)),
            owner_key=owner.public_key(),
            verify_head_progression=lambda *_: None,
            verify_workspace=lambda _: None,
        )
    assert separate.read_grant(575) == active


def test_forward_recovery_divergent_head_refusal_is_atomic(tmp_path):
    from hunter.automation.workspace_sqlite_backend import recovery_payload

    backend, owner, previous, current = _forward_recovery_case(tmp_path)

    def divergent(_old, _new):
        raise WorkspaceAuthorityMismatch("previous HEAD is not an ancestor")

    with pytest.raises(WorkspaceAuthorityMismatch, match="ancestor"):
        backend.recover_exclusive(
            current,
            signature=owner.sign(recovery_payload(current)),
            owner_key=owner.public_key(),
            verify_head_progression=divergent,
            verify_workspace=lambda _: pytest.fail("must not verify or write"),
        )
    assert backend.read_grant(575) == previous


@pytest.mark.parametrize("minutes", [-1, 31])
def test_forward_recovery_keeps_existing_validity_limits(tmp_path, minutes):
    from hunter.automation.workspace_sqlite_backend import recovery_payload

    backend, owner, previous, current = _forward_recovery_case(tmp_path)
    altered = replace(current, lease_expiry=(datetime.now(UTC) + timedelta(minutes=minutes)).isoformat())
    with pytest.raises(WorkspaceAuthorityMismatch, match="expiry"):
        backend.recover_exclusive(
            altered,
            signature=owner.sign(recovery_payload(altered)),
            owner_key=owner.public_key(),
            verify_head_progression=lambda *_: None,
            verify_workspace=lambda _: None,
        )
    assert backend.read_grant(575) == previous


def test_forward_recovery_replay_and_concurrent_claims_have_only_one_winner(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from hunter.automation.workspace_sqlite_backend import recovery_payload

    backend, owner, _previous, current = _forward_recovery_case(tmp_path)
    barrier = Barrier(2)

    def contend(name):
        candidate = replace(current, lease_owner=name)
        signature = owner.sign(recovery_payload(candidate))
        local = WorkspaceSQLiteBackend(backend.path, authority_key=b"x" * 32)
        barrier.wait(timeout=5)
        try:
            local.recover_exclusive(
                candidate,
                signature=signature,
                owner_key=owner.public_key(),
                verify_head_progression=lambda *_: None,
                verify_workspace=lambda _: None,
            )
            return "APPLIED"
        except WorkspaceAuthorityMismatch:
            return "REFUSED"

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(contend, ["successor-a", "successor-b"]))
    assert sorted(results) == ["APPLIED", "REFUSED"]
    winner = backend.read_grant(575)
    assert winner.fencing == 2 and winner.lease_owner in {"successor-a", "successor-b"}
    with pytest.raises(WorkspaceAuthorityMismatch, match="fencing"):
        backend.recover_exclusive(
            winner,
            signature=owner.sign(recovery_payload(winner)),
            owner_key=owner.public_key(),
            verify_head_progression=lambda *_: None,
            verify_workspace=lambda _: None,
        )


@pytest.mark.parametrize("column,value", [("issue", 574), ("workspace", "foreign-index-workspace")])
def test_forward_recovery_rejects_reindexed_authenticated_grant(tmp_path, column, value):
    import json
    import sqlite3

    from hunter.automation.workspace_authority import vars_grant
    from hunter.automation.workspace_sqlite_backend import recovery_payload

    backend, owner, previous, current = _forward_recovery_case(tmp_path)
    with sqlite3.connect(backend.path) as db:
        if column == "issue":
            foreign = replace(previous, issue=value)
            body = json.dumps(vars_grant(foreign), sort_keys=True, separators=(",", ":"))
            db.execute("UPDATE workspace_grants SET body=?,seal=? WHERE issue=575", (body, backend._seal(body)))
        else:
            db.execute("UPDATE workspace_grants SET workspace=? WHERE issue=575", (value,))
        before = db.execute("SELECT issue,workspace,body,seal FROM workspace_grants").fetchall()
    called = []
    with pytest.raises(WorkspaceAuthorityMismatch, match="index|lineage"):
        backend.recover_exclusive(
            current,
            signature=owner.sign(recovery_payload(current)),
            owner_key=owner.public_key(),
            verify_head_progression=lambda *_: called.append("progression"),
            verify_workspace=lambda _: called.append("workspace"),
        )
    assert called == []
    with sqlite3.connect(backend.path) as db:
        assert db.execute("SELECT issue,workspace,body,seal FROM workspace_grants").fetchall() == before
