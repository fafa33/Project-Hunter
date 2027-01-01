"""Durable single-writer authority store for a trusted self-hosted issuer.

SQLite transactions serialize independent processes on one persistent local
filesystem. This is NOT a network/distributed SQLite backend; remote callers
must use a single trusted issuer service, never a shared SQLite file over NFS.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import sqlite3
import stat
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from hunter.automation.workspace_authority import VERSION, WorkspaceAuthorityMismatch, WorkspaceGrant, vars_grant


def recovery_payload(grant: WorkspaceGrant) -> bytes:
    """Domain-separated owner intent covering every lease claim, including the next fence."""
    return b"hunter-workspace-recovery-v1\x00" + json.dumps(
        vars_grant(grant), sort_keys=True, separators=(",", ":"), ensure_ascii=True
    ).encode("ascii")


_PROJECT_DELEGATION_DOMAIN = "hunter-owner-project-delegation-intent-v1"
_PROJECT_CAPABILITIES = frozenset(
    {
        "local implementation within independently authorized TaskScope",
        "local validation and preventive learning",
        "checkpoint persistence and verified advancement",
        "lease renewal and safe same-scope recovery",
    }
)
_PROJECT_RESERVED = frozenset(
    {
        "Push requires separate owner authorization for exact HEAD",
        "Merge requires separate explicit owner authorization",
        "no trust-root or protected activation without independent acceptance and owner authorization",
        "no new spending, credential access, or parallel authority",
        "no wider task scope without owner decision",
    }
)


@dataclass(frozen=True)
class ProjectDelegation:
    """Verified owner intent only; never a live grant or a task authorization."""

    anchor: WorkspaceGrant
    digest: str


def _unique_json_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate delegation field")
    return result


def verify_project_delegation(proof: bytes, owner_key: Ed25519PublicKey) -> ProjectDelegation:
    """The original owner signature binds the explicit durable mandate via its checkpoint digest."""
    try:
        if not proof or len(proof) > 65536:
            raise ValueError("delegation size")
        envelope = json.loads(proof, object_pairs_hook=_unique_json_fields)
        if not isinstance(envelope, dict) or set(envelope) != {"grant", "signature", "checkpoint"}:
            raise ValueError("delegation envelope")
        anchor = WorkspaceGrant(**envelope["grant"])
        anchor.validate()
        signature = base64.b64decode(envelope["signature"], validate=True)
        raw = base64.b64decode(envelope["checkpoint"], validate=True)
        owner_key.verify(signature, recovery_payload(anchor))
        if hashlib.sha256(raw).hexdigest() != anchor.checkpoint or anchor.next_action != "recover":
            raise ValueError("delegation anchor")
        body = json.loads(raw, object_pairs_hook=_unique_json_fields)
        mandate = body["durable_delegation"]
        if (
            mandate["domain"] != _PROJECT_DELEGATION_DOMAIN
            or mandate["repository"] != anchor.repository
            or mandate["principal"] != anchor.lease_owner
            or body["repository"] != anchor.repository
            or body["issue"] != anchor.issue
            or body["base_sha"] != anchor.base_sha
            or body["head_sha"] != anchor.head_sha
            or body["task_scope_sha256"] != anchor.task_scope_digest
            or body["writer_principal"] != anchor.lease_owner
            or frozenset(mandate["capabilities"]) != _PROJECT_CAPABILITIES
            or frozenset(mandate["reserved_actions"]) != _PROJECT_RESERVED
        ):
            raise ValueError("delegation scope or authority")
        # A previous short lease's expiry is not a validity window for this
        # explicit project mandate. Every *new* lease has its own bounds.
        return ProjectDelegation(anchor, hashlib.sha256(proof).hexdigest())
    except (InvalidSignature, TypeError, ValueError, KeyError, AttributeError) as exc:
        raise WorkspaceAuthorityMismatch("project delegation proof invalid") from exc


class WorkspaceSQLiteBackend:
    """Transactional, authenticated grant store with atomic exclusive ownership."""

    def __init__(self, path: Path, *, authority_key: bytes, owner_key: Ed25519PublicKey | None = None) -> None:
        if not path.is_absolute() or len(authority_key) < 32:
            raise WorkspaceAuthorityMismatch("trusted absolute database and key required")
        self.path = path
        self.key = authority_key
        self.owner_key = owner_key

    def _connect(self) -> sqlite3.Connection:
        # No symlink, NFS or world-writable trust claim is made here.
        self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.path), timeout=10, isolation_level=None)
        conn.execute("PRAGMA busy_timeout=10000")
        conn.execute("PRAGMA synchronous=FULL")
        conn.execute(
            "CREATE TABLE IF NOT EXISTS workspace_grants (issue INTEGER PRIMARY KEY, workspace TEXT NOT NULL UNIQUE, body TEXT NOT NULL, seal TEXT NOT NULL)"
        )
        return conn

    def _seal(self, body: str) -> str:
        return hmac.new(self.key, (VERSION + ":" + body).encode(), hashlib.sha256).hexdigest()

    def _decode_record(self, body: str, seal: str) -> tuple[WorkspaceGrant, str | None]:
        if not hmac.compare_digest(seal, self._seal(body)):
            raise WorkspaceAuthorityMismatch("database grant integrity")
        try:
            record = json.loads(body)
            delegation = record.pop("_project_delegation", None)
            if delegation is not None and (
                not isinstance(delegation, str)
                or len(delegation) != 64
                or any(c not in "0123456789abcdef" for c in delegation)
            ):
                raise ValueError("invalid delegation marker")
            grant = WorkspaceGrant(**record)
            grant.validate()
            return grant, delegation
        except (TypeError, ValueError, KeyError, AttributeError):
            raise WorkspaceAuthorityMismatch("database grant schema") from None

    def _decode(self, body: str, seal: str) -> WorkspaceGrant:
        return self._decode_record(body, seal)[0]

    def _encode(self, grant: WorkspaceGrant, delegation: str | None = None) -> str:
        record = vars_grant(grant)
        if delegation is not None:
            record["_project_delegation"] = delegation
        return json.dumps(record, sort_keys=True, separators=(",", ":"))

    def _active_delegation(self) -> ProjectDelegation | None:
        # Fixed owner-controlled authority-side input. A requester cannot pick
        # a path, nor can a candidate treat its own copy as an active mandate.
        root = self.path.parent
        path = root / "project-delegation.json"
        if path.is_symlink():
            raise WorkspaceAuthorityMismatch("project delegation containment")
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise WorkspaceAuthorityMismatch("project delegation unavailable") from exc
        try:
            with os.fdopen(fd, "rb") as stream:
                info = os.fstat(stream.fileno())
                if (
                    root.resolve() != root
                    or root.stat().st_uid != os.getuid()
                    or root.stat().st_mode & 0o077
                    or info.st_uid != os.getuid()
                    or info.st_mode & 0o077
                    or not stat.S_ISREG(info.st_mode)
                    or info.st_size > 65536
                ):
                    raise WorkspaceAuthorityMismatch("project delegation containment")
                proof = stream.read(65537)
        except OSError as exc:
            raise WorkspaceAuthorityMismatch("project delegation unavailable") from exc
        if self.owner_key is None:
            raise WorkspaceAuthorityMismatch("project delegation owner key unavailable")
        return verify_project_delegation(proof, self.owner_key)

    def _require_active_delegation(self, digest: str, grant: WorkspaceGrant) -> ProjectDelegation:
        proof = self._active_delegation()
        if (
            proof is None
            or proof.digest != digest
            or proof.anchor.repository != grant.repository
            or proof.anchor.lease_owner != grant.lease_owner
        ):
            raise WorkspaceAuthorityMismatch("project delegation revoked or mismatched")
        return proof

    def read_grant(self, issue: int) -> WorkspaceGrant:
        with self._connect() as conn:
            row = conn.execute("SELECT body, seal FROM workspace_grants WHERE issue=?", (issue,)).fetchone()
        if row is None:
            raise WorkspaceAuthorityMismatch("unregistered issue")
        grant, delegation = self._decode_record(*row)
        if delegation is not None:
            self._require_active_delegation(delegation, grant)
        return grant

    def issue_exclusive(self, grant: WorkspaceGrant) -> None:
        grant.validate()
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            # A standing mandate is not a native dispatch checkpoint. The
            # existing independently authorized initial grant remains exact;
            # delegated recovery seals its separate mandate marker below.
            if grant.checkpoint.startswith("project-delegation:"):
                raise WorkspaceAuthorityMismatch("delegation is not an execution checkpoint")
            body = self._encode(grant)
            try:
                conn.execute(
                    "INSERT INTO workspace_grants(issue,workspace,body,seal) VALUES(?,?,?,?)",
                    (grant.issue, str(Path(grant.workspace).resolve()), body, self._seal(body)),
                )
            except sqlite3.IntegrityError:
                raise WorkspaceAuthorityMismatch("existing issue or workspace requires governed handoff") from None
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()

    def recover_exclusive(
        self,
        grant: WorkspaceGrant,
        *,
        signature: bytes | None,
        owner_key: Ed25519PublicKey,
        verify_workspace: Callable[[WorkspaceGrant, WorkspaceGrant | None], None],
        previous_lease_token: str | None = None,
        verify_scope_transition: Callable[[WorkspaceGrant, WorkspaceGrant], None] | None = None,
    ) -> None:
        """Rebind a verified manual workspace using the same serialized authority store.

        The trusted local recovery entry point supplies the pinned owner key and
        verifies Git, checkpoint, and exclusive handoff facts inside the transaction.
        The HTTP writer token is not a recovery authorization.
        """
        grant.validate()
        if signature is not None:
            try:
                owner_key.verify(signature, recovery_payload(grant))
            except InvalidSignature:
                raise WorkspaceAuthorityMismatch("workspace recovery signature") from None
        elif not previous_lease_token:
            raise WorkspaceAuthorityMismatch("delegated recovery requires previous lease ownership")
        workspace = Path(grant.workspace)
        if (
            grant.next_action != "recover"
            or workspace.resolve(strict=True) != workspace
            or not workspace.is_dir()
            or len(grant.checkpoint) != 64
            or any(c not in "0123456789abcdef" for c in grant.checkpoint)
        ):
            raise WorkspaceAuthorityMismatch("workspace recovery claims")
        expiry = datetime.fromisoformat(grant.lease_expiry)
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            now = datetime.now(UTC)
            if not now < expiry <= now + timedelta(minutes=30):
                raise WorkspaceAuthorityMismatch("workspace recovery lease expiry")
            row = conn.execute("SELECT body, seal FROM workspace_grants WHERE issue=?", (grant.issue,)).fetchone()
            previous = None
            marker = None
            if row is None:
                if signature is None:
                    raise WorkspaceAuthorityMismatch("delegation cannot create an unregistered recovery grant")
                if grant.fencing != 1:
                    raise WorkspaceAuthorityMismatch("workspace recovery fencing")
            else:
                previous, previous_marker = self._decode_record(*row)
                if signature is None:
                    proof = self._active_delegation()
                    if (
                        proof is None
                        or not previous_lease_token
                        or not hmac.compare_digest(
                            previous.lease_token_digest, hashlib.sha256(previous_lease_token.encode()).hexdigest()
                        )
                        or grant.repository != proof.anchor.repository
                        or grant.issue != proof.anchor.issue
                        or grant.lease_owner != proof.anchor.lease_owner
                        or previous.lease_owner != grant.lease_owner
                        or (previous.task_scope_digest != grant.task_scope_digest and verify_scope_transition is None)
                        or (
                            previous_marker != proof.digest
                            and replace(previous, lease_expiry=proof.anchor.lease_expiry) != proof.anchor
                        )
                    ):
                        raise WorkspaceAuthorityMismatch("delegated recovery ownership or scope")
                    marker = proof.digest
                if grant.fencing != previous.fencing + 1:
                    raise WorkspaceAuthorityMismatch("workspace recovery fencing")
                if datetime.fromisoformat(previous.lease_expiry) > now and signature is not None:
                    raise WorkspaceAuthorityMismatch("existing workspace lease remains active")
                # Delegated same-owner handoff is allowed only with the old
                # lease token, new fence/token and the exclusive workspace
                # check below, all under the same serialized transaction.
                if hmac.compare_digest(previous.lease_token_digest, grant.lease_token_digest):
                    raise WorkspaceAuthorityMismatch("workspace recovery requires a fresh lease token")
                if (
                    previous.repository,
                    previous.workspace,
                    previous.branch,
                    previous.base_sha,
                ) != (
                    grant.repository,
                    grant.workspace,
                    grant.branch,
                    grant.base_sha,
                ):
                    raise WorkspaceAuthorityMismatch("workspace recovery lineage differs")
            if verify_scope_transition is not None:
                if signature is not None or previous is None or marker is None:
                    raise WorkspaceAuthorityMismatch("scope transition requires a live delegated lineage")
                # The protected local entry point verifies the original K_AUTH
                # evidence and exact predecessor/new scope, under this same lock.
                verify_scope_transition(grant, previous)
            verify_workspace(grant, previous)
            if marker is not None:
                self._require_active_delegation(marker, grant)
            body = self._encode(grant, marker)
            if datetime.now(UTC) >= expiry:
                raise WorkspaceAuthorityMismatch("workspace recovery lease expiry")
            try:
                if row is None:
                    conn.execute(
                        "INSERT INTO workspace_grants(issue,workspace,body,seal) VALUES(?,?,?,?)",
                        (grant.issue, grant.workspace, body, self._seal(body)),
                    )
                else:
                    assert previous is not None
                    # Historical sealed rows are not grants and are never consulted for admission.
                    conn.execute(
                        "CREATE TABLE IF NOT EXISTS workspace_grant_history "
                        "(issue INTEGER NOT NULL, fence INTEGER NOT NULL, body TEXT NOT NULL, "
                        "seal TEXT NOT NULL, PRIMARY KEY(issue,fence))"
                    )
                    conn.execute(
                        "INSERT INTO workspace_grant_history(issue,fence,body,seal) VALUES(?,?,?,?)",
                        (grant.issue, previous.fencing, *row),
                    )
                    conn.execute(
                        "UPDATE workspace_grants SET body=?,seal=? WHERE issue=?",
                        (body, self._seal(body), grant.issue),
                    )
            except sqlite3.IntegrityError:
                raise WorkspaceAuthorityMismatch("workspace recovery conflicts with another issue") from None
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()

    def renew_owned_lease(
        self, *, issue: int, owner: str, lease_token: str, now: datetime, duration_seconds: int = 1800
    ) -> None:
        if now.tzinfo is None or duration_seconds <= 0:
            raise WorkspaceAuthorityMismatch("invalid renewal time")
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT body,seal FROM workspace_grants WHERE issue=?", (issue,)).fetchone()
            if row is None:
                raise WorkspaceAuthorityMismatch("unregistered issue")
            grant, delegation = self._decode_record(*row)
            if delegation is not None:
                self._require_active_delegation(delegation, grant)
                now = datetime.now(UTC)
                if duration_seconds > 1800:
                    raise WorkspaceAuthorityMismatch("delegated lease duration")
            if grant.lease_owner != owner or not hmac.compare_digest(
                grant.lease_token_digest, hashlib.sha256(lease_token.encode()).hexdigest()
            ):
                raise WorkspaceAuthorityMismatch("lease ownership")
            if datetime.fromisoformat(grant.lease_expiry) <= now:
                raise WorkspaceAuthorityMismatch("expired lease")
            updated = replace(grant, lease_expiry=(now + timedelta(seconds=duration_seconds)).isoformat())
            body = self._encode(updated, delegation)
            conn.execute("UPDATE workspace_grants SET body=?,seal=? WHERE issue=?", (body, self._seal(body), issue))
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()
