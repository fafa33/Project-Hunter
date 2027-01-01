"""Trusted, post-dispatch grant issuance into the single Issue #575 registry.

Only the verified issuer may call this function. It never accepts a model's
workspace path, branch, repository or base as independent authority.
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
from collections.abc import Mapping
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from pathlib import Path

from cryptography.exceptions import InvalidSignature, UnsupportedAlgorithm
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from hunter.automation.issue_agent_execution import (
    IssueAgentAuthorizationVerifier,
    IssueAgentExecutionTarget,
    SignedIssueAgentAuthorization,
    issue_agent_execution_branch,
    verify_signed_authorization,
)
from hunter.automation.issue_agent_workspace import workspace_path
from hunter.automation.workspace_authority import WorkspaceAuthorityMismatch, WorkspaceGrant, WorkspaceRegistry
from hunter.automation.workspace_authority_client import WorkspaceAuthorityClient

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
) -> None:
    """Bind the owner-approved clean base to this signed dispatch and anchored task scope."""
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


_SCOPE_TRANSITION_PREFIX = "<!-- hunter-workspace-scope-transition-v1"
_SCOPE_TRANSITION_FIELDS = frozenset(
    {
        "version",
        "repository",
        "issue",
        "branch",
        "base_sha",
        "head_sha",
        "control_sha",
        "previous_checkpoint",
        "previous_scope_sha256",
        "previous_fence",
        "scope_task_id",
        "successor_scope_sha256",
        "edit_paths",
    }
)


def parse_scope_transition(signed: SignedIssueAgentAuthorization) -> dict[str, object] | None:
    """The existing owner-authenticated Authorizer can attest a continuation, never a dispatch."""
    auth = signed.authorization
    body = auth.issue_body
    if _SCOPE_TRANSITION_PREFIX not in body:
        return None
    prefix = _SCOPE_TRANSITION_PREFIX + "\n"
    if body.count(_SCOPE_TRANSITION_PREFIX) != 1 or body.count(prefix) != 1:
        raise WorkspaceAuthorityMismatch("ambiguous owner scope transition")
    start = body.index(prefix) + len(prefix)
    end = body.find("\n-->", start)
    if end < 0:
        raise WorkspaceAuthorityMismatch("unclosed owner scope transition")
    try:
        record = json.loads(body[start:end], object_pairs_hook=_checkpoint_fields)
        if not isinstance(record, dict) or set(record) != _SCOPE_TRANSITION_FIELDS:
            raise ValueError("scope transition fields")
        if type(record["version"]) is not int or record["version"] != 1:
            raise ValueError("scope transition version")
        if type(record["issue"]) is not int or record["issue"] != auth.issue_number:
            raise ValueError("scope transition issue")
        if record["repository"] != auth.repository:
            raise ValueError("scope transition repository")
        for field in ("base_sha", "head_sha", "control_sha"):
            if not isinstance(record[field], str) or re.fullmatch(r"[a-f0-9]{40}", record[field]) is None:
                raise ValueError("scope transition revision")
        for field in ("previous_checkpoint", "previous_scope_sha256", "successor_scope_sha256"):
            if not isinstance(record[field], str) or re.fullmatch(r"[a-f0-9]{64}", record[field]) is None:
                raise ValueError("scope transition digest")
        if type(record["previous_fence"]) is not int or record["previous_fence"] <= 0:
            raise ValueError("scope transition fence")
        scope = signed.implementation_scope
        branch = record["branch"]
        if (
            scope.incompleteness()
            or not isinstance(branch, str)
            or re.fullmatch(r"issue-[1-9][0-9]*-[A-Za-z0-9._/-]+", branch) is None
            or not branch.startswith(f"issue-{auth.issue_number}-")
            or scope.branch_pattern != branch
            or scope.base_sha != record["base_sha"]
            or scope.base_ref != "main"
            or issue_agent_execution_branch(auth) == branch
            or not isinstance(record["scope_task_id"], str)
            or not record["scope_task_id"]
        ):
            raise ValueError("scope transition must preserve the existing branch, not mint a dispatch")
        paths = record["edit_paths"]
        if (
            not isinstance(paths, list)
            or not paths
            or len(paths) != len(set(paths))
            or any(
                not isinstance(path, str)
                or not path
                or path.startswith("/")
                or any(part in ("", ".", "..") for part in path.split("/"))
                or any(char in path for char in "*?[]\\\x00\n\r")
                for path in paths
            )
        ):
            raise ValueError("scope transition requires exact edit paths")
        from hunter.task_scope import path_matches_scope_entry

        if any(
            not any(path_matches_scope_entry(path, entry) for entry in scope.allowed_paths)
            or any(path_matches_scope_entry(path, entry) for entry in scope.prohibited_paths)
            for path in paths
        ):
            raise ValueError("scope transition edit outside authorized scope")
        payload = asdict(scope)
        payload["task_id"] = record["scope_task_id"]
        if hashlib.sha256(_canonical_checkpoint_json(payload)).hexdigest() != record["successor_scope_sha256"]:
            raise ValueError("scope transition signed scope digest")
        return record
    except (ValueError, KeyError, TypeError) as error:
        raise WorkspaceAuthorityMismatch("owner scope transition claims") from error


def verify_scope_transition_authorization(
    document: bytes, *, repository: str, owner_login: str, verifying_key: str
) -> tuple[dict[str, object], str]:
    """Reuse the pinned K_AUTH signature over the exact owner Issue event and scope."""
    try:
        signed = SignedIssueAgentAuthorization.from_json(document)
        verify_signed_authorization(
            signed,
            issuer_verifier=IssueAgentAuthorizationVerifier(bytes.fromhex(verifying_key)),
            repository=repository,
            owner_login=owner_login,
        )
        transition = parse_scope_transition(signed)
        if transition is None:
            raise ValueError("not a scope transition")
        return transition, signed.authorization.issue_body
    except Exception as error:
        raise WorkspaceAuthorityMismatch("scope transition lacks independent Authorizer proof") from error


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
