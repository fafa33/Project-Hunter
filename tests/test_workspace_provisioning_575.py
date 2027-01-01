"""Trusted issuer registry provisioning and immutable lineage regressions."""

from __future__ import annotations

import base64
import hashlib
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from hunter.automation.issue_agent_execution import IssueAgentExecutionTarget
from hunter.automation.issue_agent_workspace import workspace_path
from hunter.automation.workspace_authority import WorkspaceAuthorityMismatch, WorkspaceRegistry
from hunter.automation.workspace_provisioning import provision_verified_dispatch


def test_issuer_provisions_runtime_and_publisher_from_same_grant(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = IssueAgentExecutionTarget(
        authorization_id="hunter-issue-agent-authorization-v1:" + "a" * 64,
        issue_number=575,
        repository="fafa33/Project-Hunter",
        branch="issue-575-aaaaaaaaaaaaaaaa",
        base_ref="main",
        base_sha="b" * 40,
    )
    env = {
        "HUNTER_WORKSPACE_REGISTRY_PATH": str(tmp_path / "registry.json"),
        "HUNTER_WORKSPACE_AUTHORITY_KEY_HEX": "11" * 32,
        "HUNTER_WORKSPACE_CHECKPOINT": "signed-checkpoint-1",
        "HUNTER_WORKSPACE_LEASE_TOKEN": "issuer-secret-lease",
    }
    now = datetime(2026, 11, 22, tzinfo=UTC)
    args = dict(
        target=target,
        repository=target.repository,
        workspace_root=tmp_path / "workspaces",
        trusted_environment=env,
        issuer_instance="trusted-issuer",
        task_scope={"base_sha": target.base_sha, "task_id": target.authorization_id},
        now=now,
    )
    with pytest.raises(WorkspaceAuthorityMismatch, match="initial checkpoint"):
        provision_verified_dispatch(**args)
    assert not (tmp_path / "registry.json").exists()
    owner = Ed25519PrivateKey.generate()
    from hunter.automation import workspace_provisioning

    monkeypatch.setattr(workspace_provisioning, "load_workspace_owner_verifying_key", owner.public_key)

    def canonical(value):
        return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")

    body = {
        "version": 1,
        "repository": target.repository,
        "issue": target.issue_number,
        "base_sha": target.base_sha,
        "head_sha": target.base_sha,
        "task_scope_sha256": hashlib.sha256(canonical({"base_sha": target.base_sha})).hexdigest(),
        "issued_at": now.isoformat(),
        "expires_at": (now + timedelta(minutes=10)).isoformat(),
    }
    encoded = b"hunter-workspace-initial-checkpoint-v1\x00" + canonical(body)
    reference = hashlib.sha256(encoded).hexdigest()
    env["HUNTER_WORKSPACE_CHECKPOINT"] = reference
    env["HUNTER_WORKSPACE_CHECKPOINT_PROOF"] = json.dumps(
        {**body, "signature": base64.b64encode(owner.sign(encoded)).decode("ascii")}
    )
    issued = provision_verified_dispatch(**args)
    registry = WorkspaceRegistry(
        Path(env["HUNTER_WORKSPACE_REGISTRY_PATH"]),
        authority_key=bytes.fromhex(env["HUNTER_WORKSPACE_AUTHORITY_KEY_HEX"]),
    )
    assert (
        registry.admit(
            issue=575,
            repository=target.repository,
            workspace=workspace_path(tmp_path / "workspaces", target),
            branch=target.branch,
            head_sha=target.base_sha,
            base_sha=target.base_sha,
            checkpoint=reference,
            lease_token="issuer-secret-lease",
            now=now,
        )
        == issued
    )
    assert (
        registry.admit_publication(
            issue=575,
            repository=target.repository,
            branch=target.branch,
            base_sha=target.base_sha,
            checkpoint=reference,
            lease_token="issuer-secret-lease",
            now=now,
        )
        == issued
    )
    with pytest.raises(WorkspaceAuthorityMismatch, match="governed lease handoff"):
        provision_verified_dispatch(**args)
    assert registry.read()["revision"] == 1
    with pytest.raises(WorkspaceAuthorityMismatch, match="configuration required"):
        provision_verified_dispatch(**{**args, "trusted_environment": {}})


def test_api_issuer_rejects_mixed_local_authority_before_network(tmp_path: Path) -> None:
    target = IssueAgentExecutionTarget(
        authorization_id="hunter-issue-agent-authorization-v1:" + "a" * 64,
        issue_number=575,
        repository="fafa33/Project-Hunter",
        branch="issue-575-aaaaaaaaaaaaaaaa",
        base_ref="main",
        base_sha="b" * 40,
    )
    api_env = {
        "HUNTER_WORKSPACE_API_URL": "http://127.0.0.1:8765",
        "HUNTER_WORKSPACE_WRITER_TOKEN": "w" * 32,
        "HUNTER_WORKSPACE_CHECKPOINT": "signed-checkpoint-1",
        "HUNTER_WORKSPACE_LEASE_TOKEN": "issuer-secret-lease",
    }
    for forbidden in ("HUNTER_WORKSPACE_REGISTRY_PATH", "HUNTER_WORKSPACE_AUTHORITY_KEY_HEX"):
        with pytest.raises(WorkspaceAuthorityMismatch, match="conflicting workspace authorities"):
            provision_verified_dispatch(
                target=target,
                repository=target.repository,
                workspace_root=tmp_path,
                trusted_environment={**api_env, forbidden: "untrusted-local-authority"},
                issuer_instance="trusted-issuer",
                task_scope={"base_sha": target.base_sha},
            )


def test_owned_lease_renews_without_changing_fence_or_lineage(tmp_path: Path) -> None:
    import hashlib
    from dataclasses import replace
    from datetime import timedelta

    from hunter.automation.workspace_authority import WorkspaceGrant

    now = datetime(2026, 11, 22, tzinfo=UTC)
    token = "renew-token"
    registry = WorkspaceRegistry(tmp_path / "registry.json", authority_key=b"k" * 32)
    original = WorkspaceGrant(
        repository="fafa33/Project-Hunter",
        issue=575,
        task_scope_digest="a" * 64,
        workspace=str(tmp_path / "workspace"),
        branch="issue-575-aaaa",
        base_sha="b" * 40,
        head_sha="b" * 40,
        checkpoint="checkpoint-1",
        lease_owner="issuer-1",
        lease_token_digest=hashlib.sha256(token.encode()).hexdigest(),
        lease_expiry=(now + timedelta(minutes=30)).isoformat(),
        fencing=1,
        next_action="dispatch",
    )
    assert registry.issue_exclusive(original) == 1
    with pytest.raises(WorkspaceAuthorityMismatch, match="governed lease handoff"):
        registry.issue_exclusive(replace(original, lease_owner="issuer-2"))
    with pytest.raises(WorkspaceAuthorityMismatch, match="renewal ownership"):
        registry.renew_owned_lease(issue=575, owner="issuer-2", lease_token=token, now=now)
    with pytest.raises(WorkspaceAuthorityMismatch, match="renewal token"):
        registry.renew_owned_lease(issue=575, owner="issuer-1", lease_token="wrong", now=now)
    assert (
        registry.renew_owned_lease(issue=575, owner="issuer-1", lease_token=token, now=now + timedelta(minutes=10)) == 2
    )
    updated = WorkspaceGrant(**registry.read()["grants"]["575"])
    assert replace(updated, lease_expiry=original.lease_expiry) == original
    with pytest.raises(WorkspaceAuthorityMismatch, match="expired lease"):
        registry.renew_owned_lease(issue=575, owner="issuer-1", lease_token=token, now=now + timedelta(hours=2))


def test_project_delegation_reuses_one_signature_only_for_verified_principal_and_scope(tmp_path: Path) -> None:
    from hunter.automation.workspace_authority import WorkspaceGrant, vars_grant
    from hunter.automation.workspace_provisioning import verify_initial_checkpoint
    from hunter.automation.workspace_sqlite_backend import (
        _PROJECT_CAPABILITIES,
        _PROJECT_DELEGATION_DOMAIN,
        _PROJECT_RESERVED,
        recovery_payload,
        verify_project_delegation,
    )

    now = datetime.now(UTC)
    owner = Ed25519PrivateKey.generate()
    anchor = WorkspaceGrant(
        repository="fafa33/Project-Hunter",
        issue=532,
        task_scope_digest="a" * 64,
        workspace=str(tmp_path.resolve()),
        branch="issue-532-proof",
        base_sha="b" * 40,
        head_sha="b" * 40,
        checkpoint="a" * 64,
        lease_owner="stable-principal",
        lease_token_digest="c" * 64,
        lease_expiry=(now - timedelta(days=1)).isoformat(),
        fencing=2,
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
    from dataclasses import replace

    raw = json.dumps(body, sort_keys=True).encode()
    anchor = replace(anchor, checkpoint=hashlib.sha256(raw).hexdigest())
    proof = json.dumps(
        {
            "grant": vars_grant(anchor),
            "signature": base64.b64encode(owner.sign(recovery_payload(anchor))).decode(),
            "checkpoint": base64.b64encode(raw).decode(),
        },
        sort_keys=True,
    )
    mandate = verify_project_delegation(proof.encode(), owner.public_key())
    assert mandate.anchor == anchor
    reference = "project-delegation:" + mandate.digest
    for issue in (575, 587):
        auth = "hunter-issue-agent-authorization-v1:" + hashlib.sha256(str(issue).encode()).hexdigest()
        base = "e" * 40
        scope = {"task_id": auth, "base_sha": base, "branch_pattern": f"issue-{issue}-*", "allowed_paths": ["safe.py"]}
        args = dict(
            repository=anchor.repository,
            issue=issue,
            base_sha=base,
            checkpoint=reference,
            authorization_id=auth,
            task_scope=scope,
            owner_key=owner.public_key(),
            now=now,
        )
        # The verified standing mandate is not a task's concrete checkpoint.
        # Native issue/branch/scope binding requires independent evidence.
        with pytest.raises(WorkspaceAuthorityMismatch):
            verify_initial_checkpoint(proof, **args)
        with pytest.raises(WorkspaceAuthorityMismatch):
            verify_initial_checkpoint(proof, **{**args, "repository": "other/repository"})
        with pytest.raises(WorkspaceAuthorityMismatch):
            verify_initial_checkpoint(proof, **{**args, "task_scope": {**scope, "task_id": "untethered"}})
