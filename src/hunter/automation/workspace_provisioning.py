"""Trusted, post-dispatch grant issuance into the single Issue #575 registry.

Only the verified issuer may call this function. It never accepts a model's
workspace path, branch, repository or base as independent authority.
"""

from __future__ import annotations

import base64
import hashlib
import json
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path

from cryptography.exceptions import InvalidSignature, UnsupportedAlgorithm
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from hunter.automation.issue_agent_execution import IssueAgentExecutionTarget
from hunter.automation.issue_agent_workspace import workspace_path
from hunter.automation.workspace_authority import WorkspaceAuthorityMismatch, WorkspaceGrant, WorkspaceRegistry
from hunter.automation.workspace_authority_client import WorkspaceAuthorityClient
from hunter.automation.workspace_sqlite_backend import PROJECT_DELEGATION_REFERENCE_PREFIX, verify_project_delegation

_AUTHORITY_KEYS = (
    "HUNTER_WORKSPACE_REGISTRY_PATH",
    "HUNTER_WORKSPACE_AUTHORITY_KEY_HEX",
    "HUNTER_WORKSPACE_CHECKPOINT",
    "HUNTER_WORKSPACE_LEASE_TOKEN",
)


_INITIAL_CHECKPOINT_DOMAIN = b"hunter-workspace-initial-checkpoint-v1\x00"
_INITIAL_CHECKPOINT_FIELDS = frozenset(
    {
        "version",
        "repository",
        "issue",
        "base_sha",
        "head_sha",
        "task_scope_sha256",
        "issued_at",
        "expires_at",
    }
)


def _canonical_checkpoint_json(value: dict[str, object]) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")


def _initial_checkpoint_payload(body: dict[str, object]) -> bytes:
    return _INITIAL_CHECKPOINT_DOMAIN + _canonical_checkpoint_json(body)


def _validate_initial_checkpoint_window(body: dict[str, object], now: datetime) -> None:
    issued_raw, expires_raw = body["issued_at"], body["expires_at"]
    if not isinstance(issued_raw, str) or not isinstance(expires_raw, str):
        raise ValueError("invalid checkpoint timestamps")
    issued = datetime.fromisoformat(issued_raw)
    expires = datetime.fromisoformat(expires_raw)
    if (
        issued.utcoffset() != timedelta()
        or expires.utcoffset() != timedelta()
        or not issued <= now < expires <= issued + timedelta(days=1)
    ):
        raise ValueError("checkpoint validity")


WORKSPACE_OWNER_KEY_FINGERPRINT = "SHA256:Yee9tbonym7Jvs2UbjpudVIRkv3aF1tcFlK240pXuBo"


def _checkpoint_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate checkpoint field")
    return result


def load_workspace_owner_verifying_key(
    expected_fingerprint: str = WORKSPACE_OWNER_KEY_FINGERPRINT,
) -> Ed25519PublicKey:
    # Share the already-pinned Workspace Authority owner domain. Never load a private key.
    try:
        public = (Path.home() / ".ssh/id_ed25519_git_signing.pub").read_bytes()
        encoded = base64.b64decode(public.split()[1], validate=True)
        fingerprint = "SHA256:" + base64.b64encode(hashlib.sha256(encoded).digest()).decode("ascii").rstrip("=")
        key = serialization.load_ssh_public_key(public)
        if fingerprint != expected_fingerprint or not isinstance(key, Ed25519PublicKey):
            raise ValueError("owner trust root mismatch")
        return key
    except (OSError, ValueError, TypeError, IndexError, UnsupportedAlgorithm):
        raise WorkspaceAuthorityMismatch("initial checkpoint owner trust root unavailable") from None


def verify_initial_checkpoint(
    proof: str,
    *,
    repository: str,
    issue: int,
    base_sha: str,
    checkpoint: str,
    authorization_id: str,
    task_scope: dict[str, object],
    owner_key: Ed25519PublicKey,
    now: datetime,
    issuer_instance: str | None = None,
) -> None:
    """Bind the owner-approved clean base to this signed dispatch and anchored task scope."""
    if checkpoint.startswith(PROJECT_DELEGATION_REFERENCE_PREFIX):
        # The fixed owner mandate authenticates the principal, not the task.
        # Both issuance callers independently validate the signed authorization
        # and durable ledger before reaching this function.
        from hunter.task_scope import TaskScopeContract

        delegation = verify_project_delegation(proof.encode("utf-8"), owner_key)
        scope = TaskScopeContract.from_dict(task_scope)
        if (
            delegation.reference != checkpoint
            or delegation.anchor.repository != repository
            or not issuer_instance
            or delegation.anchor.lease_owner != issuer_instance
            or issue <= 0
            or scope.incompleteness()
            or scope.task_id != authorization_id
            or scope.base_sha != base_sha
            or len(base_sha) != 40
            or any(c not in "0123456789abcdef" for c in base_sha)
        ):
            raise WorkspaceAuthorityMismatch("project delegation dispatch scope or principal")
        return
    try:
        if not proof or len(proof) > 8192:
            raise ValueError("missing or oversized proof")
        envelope = json.loads(proof, object_pairs_hook=_checkpoint_fields)
        if not isinstance(envelope, dict) or set(envelope) != _INITIAL_CHECKPOINT_FIELDS | {"signature"}:
            raise ValueError("checkpoint fields")
        signature = base64.b64decode(envelope.pop("signature"), validate=True)
        payload = _initial_checkpoint_payload(envelope)
        if hashlib.sha256(payload).hexdigest() != checkpoint:
            raise ValueError("checkpoint digest")
        owner_key.verify(signature, payload)
        # Owner provisioning precedes GitHub's label event. Only its later task
        # identity is excluded from the policy digest, and it is bound separately.
        if task_scope.get("task_id") != authorization_id or task_scope.get("base_sha") != base_sha:
            raise ValueError("unbound authorized task scope")
        pre_event_scope = {name: value for name, value in task_scope.items() if name != "task_id"}
        expected = {
            "version": 1,
            "repository": repository,
            "issue": issue,
            "base_sha": base_sha,
            "head_sha": base_sha,
            "task_scope_sha256": hashlib.sha256(_canonical_checkpoint_json(pre_event_scope)).hexdigest(),
        }
        if type(envelope["version"]) is not int or type(envelope["issue"]) is not int:
            raise ValueError("checkpoint version or Issue")
        if any(envelope[name] != value for name, value in expected.items()):
            raise ValueError("checkpoint scope or lineage")
        _validate_initial_checkpoint_window(envelope, now)
    except (InvalidSignature, ValueError, TypeError, KeyError, OverflowError):
        raise WorkspaceAuthorityMismatch("initial checkpoint provenance invalid") from None


def provision_verified_dispatch(
    *,
    target: IssueAgentExecutionTarget,
    repository: str,
    workspace_root: Path,
    trusted_environment: Mapping[str, str],
    issuer_instance: str,
    task_scope: dict[str, object],
    now: datetime | None = None,
) -> WorkspaceGrant:
    """Issue an atomic CAS grant only for a signed, durably dispatched target.

    Call after signed authorization verification and durable ledger dispatch;
    no independent claim, authorization, or alternate registry is created.
    """
    api_mode = bool(trusted_environment.get("HUNTER_WORKSPACE_API_URL"))
    if api_mode and any(trusted_environment.get(name) for name in _AUTHORITY_KEYS[:2]):
        raise WorkspaceAuthorityMismatch("conflicting workspace authorities")
    values = [trusted_environment.get(name, "") for name in (_AUTHORITY_KEYS[2:] if api_mode else _AUTHORITY_KEYS)]
    if not all(values):
        raise WorkspaceAuthorityMismatch("trusted issuer workspace configuration required")
    checkpoint, lease_token = values[-2:]
    if checkpoint.startswith(PROJECT_DELEGATION_REFERENCE_PREFIX) and not api_mode:
        raise WorkspaceAuthorityMismatch("project delegation requires the existing canonical SQLite authority")
    instant = now or datetime.now(UTC)
    if instant.tzinfo is None:
        raise WorkspaceAuthorityMismatch("issuer clock must be timezone-aware")
    proof = trusted_environment.get("HUNTER_WORKSPACE_CHECKPOINT_PROOF", "")
    if not proof:
        raise WorkspaceAuthorityMismatch("initial checkpoint provenance missing")
    verify_initial_checkpoint(
        proof,
        repository=repository,
        issue=target.issue_number,
        base_sha=target.base_sha,
        checkpoint=checkpoint,
        authorization_id=target.authorization_id,
        task_scope=task_scope,
        owner_key=load_workspace_owner_verifying_key(),
        now=instant,
        issuer_instance=issuer_instance,
    )
    if api_mode:
        registry = WorkspaceAuthorityClient(trusted_environment, writer=True)
    else:
        path, key_hex = values[:2]
        try:
            key = bytes.fromhex(key_hex)
        except ValueError:
            raise WorkspaceAuthorityMismatch("invalid issuer workspace authority key") from None
        registry = WorkspaceRegistry(Path(path), authority_key=key)
    if not issuer_instance:
        raise WorkspaceAuthorityMismatch("issuer identity required")
    grant = WorkspaceGrant(
        repository=repository,
        issue=target.issue_number,
        task_scope_digest=target.authorization_id.partition(":")[2],
        workspace=str(workspace_path(workspace_root.resolve(), target)),
        branch=target.branch,
        base_sha=target.base_sha,
        head_sha=target.base_sha,
        checkpoint=checkpoint,
        lease_owner=issuer_instance,
        lease_token_digest=hashlib.sha256(lease_token.encode()).hexdigest(),
        lease_expiry=(max(instant, datetime.now(UTC)) + timedelta(minutes=30)).isoformat(),
        fencing=1,
        next_action="dispatch",
    )
    # Registry owns the lock across the entire read/ownership-check/write.
    registry.issue_exclusive(grant)
    return grant
