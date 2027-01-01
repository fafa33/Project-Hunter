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
            verify_workspace=lambda _, previous: None,
        )
    backend.recover_exclusive(
        grant, signature=signature, owner_key=owner.public_key(), verify_workspace=lambda _, previous: None
    )
    assert backend.read_grant(587) == grant
    with pytest.raises(WorkspaceAuthorityMismatch, match="fencing"):
        backend.recover_exclusive(
            grant, signature=signature, owner_key=owner.public_key(), verify_workspace=lambda _, previous: None
        )


def test_project_delegation_single_signature_fenced_and_revocable(tmp_path: Path) -> None:
    import base64
    import json

    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    from hunter.automation.workspace_authority import vars_grant
    from hunter.automation.workspace_sqlite_backend import (
        _PROJECT_CAPABILITIES,
        _PROJECT_DELEGATION_DOMAIN,
        _PROJECT_RESERVED,
        recovery_payload,
        verify_project_delegation,
    )

    now = datetime.now(UTC)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    root = tmp_path / "authority"
    root.mkdir(mode=0o700)
    owner = Ed25519PrivateKey.generate()
    anchor = WorkspaceGrant(
        repository="fafa33/Project-Hunter",
        issue=532,
        task_scope_digest="a" * 64,
        workspace=str(workspace.resolve()),
        branch="issue-532-proof",
        base_sha="b" * 40,
        head_sha="c" * 40,
        checkpoint="d" * 64,
        lease_owner="verified-project-principal",
        lease_token_digest=hashlib.sha256(b"previous").hexdigest(),
        lease_expiry=(now - timedelta(seconds=1)).isoformat(),
        fencing=1,
        next_action="recover",
    )
    body = {
        "repository": anchor.repository,
        "issue": anchor.issue,
        "base_sha": anchor.base_sha,
        "head_sha": anchor.head_sha,
        "task_scope_sha256": anchor.task_scope_digest,
        "writer_principal": anchor.lease_owner,
        "durable_delegation": {
            "domain": _PROJECT_DELEGATION_DOMAIN,
            "repository": anchor.repository,
            "principal": anchor.lease_owner,
            "capabilities": sorted(_PROJECT_CAPABILITIES),
            "reserved_actions": sorted(_PROJECT_RESERVED),
        },
    }
    raw = json.dumps(body, sort_keys=True).encode()
    anchor = replace(anchor, checkpoint=hashlib.sha256(raw).hexdigest())
    proof = json.dumps(
        {
            "grant": vars_grant(anchor),
            "signature": base64.b64encode(owner.sign(recovery_payload(anchor))).decode(),
            "checkpoint": base64.b64encode(raw).decode(),
        },
        sort_keys=True,
    ).encode()
    mandate = verify_project_delegation(proof, owner.public_key())
    assert mandate.anchor == anchor
    backend = WorkspaceSQLiteBackend(root / "registry.sqlite", authority_key=b"k" * 32, owner_key=owner.public_key())
    backend.issue_exclusive(anchor)
    active = root / "project-delegation.json"
    active.write_bytes(proof)
    active.chmod(0o600)
    successor = replace(
        anchor,
        head_sha="e" * 40,
        checkpoint="f" * 64,
        fencing=2,
        lease_token_digest=hashlib.sha256(b"new").hexdigest(),
        lease_expiry=(now + timedelta(minutes=5)).isoformat(),
    )

    def verify(candidate, prior):
        assert candidate == successor and prior == anchor

    with pytest.raises(WorkspaceAuthorityMismatch):
        backend.recover_exclusive(
            successor,
            signature=None,
            owner_key=owner.public_key(),
            verify_workspace=verify,
            previous_lease_token="wrong",
        )
    with pytest.raises(WorkspaceAuthorityMismatch):
        backend.recover_exclusive(
            replace(successor, task_scope_digest="3" * 64),
            signature=None,
            owner_key=owner.public_key(),
            verify_workspace=verify,
            previous_lease_token="previous",
        )
    backend.recover_exclusive(
        successor,
        signature=None,
        owner_key=owner.public_key(),
        verify_workspace=verify,
        previous_lease_token="previous",
    )
    assert backend.read_grant(532) == successor
    with pytest.raises(WorkspaceAuthorityMismatch):
        backend.recover_exclusive(
            successor,
            signature=None,
            owner_key=owner.public_key(),
            verify_workspace=verify,
            previous_lease_token="previous",
        )
    # Writer B holds fence 2. A's old session is fenced even though
    # the stable project principal is still authorized for future work.
    with pytest.raises(WorkspaceAuthorityMismatch, match="ownership"):
        backend.renew_owned_lease(issue=532, owner=anchor.lease_owner, lease_token="previous", now=now)
    returned = replace(
        successor,
        head_sha="1" * 40,
        checkpoint="2" * 64,
        fencing=3,
        lease_token_digest=hashlib.sha256(b"returning-A").hexdigest(),
    )

    # A cannot take over while B is still using the workspace.
    def busy(candidate, previous):
        assert candidate == returned and previous == successor
        raise WorkspaceAuthorityMismatch("workspace writer still active")

    with pytest.raises(WorkspaceAuthorityMismatch, match="still active"):
        backend.recover_exclusive(
            returned,
            signature=None,
            owner_key=owner.public_key(),
            verify_workspace=busy,
            previous_lease_token="new",
        )
    assert backend.read_grant(532) == successor

    def idle(candidate, previous):
        assert candidate == returned and previous == successor

    with pytest.raises(WorkspaceAuthorityMismatch):
        backend.recover_exclusive(
            replace(returned, lease_owner="unapproved-principal"),
            signature=None,
            owner_key=owner.public_key(),
            verify_workspace=idle,
            previous_lease_token="new",
        )
    backend.recover_exclusive(
        returned,
        signature=None,
        owner_key=owner.public_key(),
        verify_workspace=idle,
        previous_lease_token="new",
    )
    assert backend.read_grant(532) == returned
    with pytest.raises(WorkspaceAuthorityMismatch, match="ownership"):
        backend.renew_owned_lease(issue=532, owner=returned.lease_owner, lease_token="new", now=now)
    # A revived session renews automatically through the existing API; it
    # never obtains a new owner signature. Historical sealed rows survive.
    backend.renew_owned_lease(issue=532, owner=returned.lease_owner, lease_token="returning-A", now=now)
    returned = backend.read_grant(532)
    assert returned.fencing == 3
    with backend._connect() as conn:
        assert conn.execute("SELECT fence FROM workspace_grant_history WHERE issue=532 ORDER BY fence").fetchall() == [
            (1,),
            (2,),
        ]
    # The durable mandate can never masquerade as a task checkpoint.
    with pytest.raises(WorkspaceAuthorityMismatch, match="not an execution checkpoint"):
        backend.issue_exclusive(
            replace(
                returned,
                issue=533,
                workspace=str(tmp_path / "other"),
                checkpoint="project-delegation:" + mandate.digest,
                fencing=1,
            )
        )
    # The same sealed lineage may advance scope only through the protected
    # verifier; no repeated owner signature, no new active row or authority.
    expanded = replace(
        returned,
        task_scope_digest="3" * 64,
        checkpoint="4" * 64,
        fencing=4,
        lease_token_digest=hashlib.sha256(b"expanded").hexdigest(),
    )

    def verify_expanded(candidate, prior):
        assert candidate == expanded and prior == returned

    with pytest.raises(WorkspaceAuthorityMismatch):
        backend.recover_exclusive(
            expanded,
            signature=None,
            owner_key=owner.public_key(),
            verify_workspace=verify_expanded,
            previous_lease_token="returning-A",
        )

    def refuse_scope(candidate, prior):
        verify_expanded(candidate, prior)
        raise WorkspaceAuthorityMismatch("unverified scope")

    with pytest.raises(WorkspaceAuthorityMismatch, match="unverified scope"):
        backend.recover_exclusive(
            expanded,
            signature=None,
            owner_key=owner.public_key(),
            verify_workspace=verify_expanded,
            previous_lease_token="returning-A",
            verify_scope_transition=refuse_scope,
        )
    assert backend.read_grant(532) == returned
    backend.recover_exclusive(
        expanded,
        signature=None,
        owner_key=owner.public_key(),
        verify_workspace=verify_expanded,
        previous_lease_token="returning-A",
        verify_scope_transition=verify_expanded,
    )
    assert backend.read_grant(532) == expanded
    with backend._connect() as conn:
        assert conn.execute("SELECT fence FROM workspace_grant_history WHERE issue=532 ORDER BY fence").fetchall() == [
            (1,),
            (2,),
            (3,),
        ]
    with pytest.raises(WorkspaceAuthorityMismatch, match="ownership"):
        backend.renew_owned_lease(issue=532, owner=expanded.lease_owner, lease_token="returning-A", now=now)
    active.unlink()
    with pytest.raises(WorkspaceAuthorityMismatch, match="revoked"):
        backend.read_grant(532)
    with pytest.raises(WorkspaceAuthorityMismatch, match="revoked"):
        backend.renew_owned_lease(issue=532, owner=expanded.lease_owner, lease_token="expanded", now=now)
