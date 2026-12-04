from __future__ import annotations

import fcntl
import json
import os
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import asdict
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import uuid4

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from hunter.onchain.models import (
    CapitalFlowRecord,
    CapitalFlowSnapshot,
    OnChainSurface,
    ProviderState,
    RawOnChainObservation,
)


class OnChainRepository:
    _REDO_DOMAIN = "hunter-onchain-acquisition-redo-v1"

    def __init__(
        self, root: str | Path = "data/onchain/runtime", *, signing_key: Ed25519PrivateKey | None = None
    ) -> None:
        self._redo_key = signing_key
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        with self._acquisition_lock():
            self._recover_acquisition()

    def save_raw(self, rows: tuple[RawOnChainObservation, ...]) -> None:
        with self._acquisition_lock():
            self._recover_acquisition()
            self._save_raw_unlocked(rows)

    def _save_raw_unlocked(self, rows: tuple[RawOnChainObservation, ...]) -> None:
        # Unsigned measurements have no evidence_id, and one canonical EVM log
        # may be observed from two registered surfaces. Storage identity must
        # therefore include the observation kind and the acquiring surface so a
        # later observation cannot silently overwrite an earlier provenance.
        self._upsert(
            "raw_observations.jsonl",
            lambda row: (
                f"{row['project']}:{row['chain_id']}:{row.get('evidence_id') or ''}"
                f":{row.get('event_type') or ''}:{str(row.get('observed_address') or '').lower()}"
            ),
            (_payload(row) for row in rows),
        )

    def save_flows(self, rows: tuple[CapitalFlowRecord, ...]) -> None:
        self._upsert("capital_flows.jsonl", lambda row: str(row["flow_id"]), (_payload(row) for row in rows))

    def save_snapshots(self, rows: tuple[CapitalFlowSnapshot, ...]) -> None:
        self._upsert("snapshots.jsonl", lambda row: str(row["snapshot_id"]), (_payload(row) for row in rows))

    def save_provider_states(self, rows: tuple[ProviderState, ...]) -> None:
        payloads = []
        for row in rows:
            payload = _payload(row)
            payload["state_id"] = f"{row.chain_id}:{row.endpoint_identity}"
            payloads.append(payload)
        self._upsert("provider_status.jsonl", lambda row: str(row["state_id"]), payloads)

    def save_evidence_signatures(self, rows: tuple[dict[str, Any], ...]) -> None:
        with self._acquisition_lock():
            self._recover_acquisition()
            resolved = self._resolve_signatures(rows)
            self._upsert("evidence_signatures.jsonl", lambda item: str(item["signature_id"]), tuple(resolved.values()))

    def save_acquired_evidence(
        self,
        observations: tuple[RawOnChainObservation, ...],
        signatures: tuple[dict[str, Any], ...],
        *,
        surface: OnChainSurface | None = None,
        signing_key: Ed25519PrivateKey | None = None,
    ) -> None:
        with self._acquisition_lock():
            if signing_key is not None:
                self._redo_key = signing_key
            self._recover_acquisition()
            resolved = self._resolve_signatures(
                signatures, observations=observations, surface=surface, signing_key=signing_key
            )
            if not signatures:
                self._save_raw_unlocked(observations)
                return
            if signing_key is None:
                raise ValueError("acquisition redo requires configured signer")
            from hunter.automation.issue_agent_state import sign_record

            payload = json.loads(
                json.dumps(
                    {"raw": [_payload(row) for row in observations], "signatures": list(resolved.values())},
                    default=_json_default,
                )
            )
            envelope = sign_record(payload, signing_key, domain=self._REDO_DOMAIN)
            with sqlite3.connect(self.root / "acquisition_redo.sqlite3") as db:
                db.execute(
                    "CREATE TABLE IF NOT EXISTS pending (id INTEGER PRIMARY KEY CHECK(id=1), payload TEXT NOT NULL)"
                )
                db.execute("INSERT INTO pending VALUES (1, ?)", (json.dumps(envelope),))
            self._recover_acquisition()

    @contextmanager
    def _acquisition_lock(self) -> Iterator[None]:
        with (self.root / "acquisition.lock").open("a+b") as handle:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

    def _recover_acquisition(self) -> None:
        path = self.root / "acquisition_redo.sqlite3"
        if not path.exists():
            return
        with sqlite3.connect(path) as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("CREATE TABLE IF NOT EXISTS pending (id INTEGER PRIMARY KEY CHECK(id=1), payload TEXT NOT NULL)")
            pending = db.execute("SELECT payload FROM pending WHERE id=1").fetchone()
            if pending is None:
                return
            from hunter.automation.issue_agent_state import public_key_id, verify_record_signature
            from hunter.onchain.evidence import as_observation, configured_signing_key, load_trust

            payload = json.loads(pending[0])
            key = self._redo_key or configured_signing_key()
            if key is not None:
                public = key.public_key()
                keys = {public_key_id(public): public}
            else:
                keys = load_trust().keys
            verify_record_signature(payload, keys, domain=self._REDO_DOMAIN)
            self._upsert("evidence_signatures.jsonl", lambda item: str(item["signature_id"]), payload["signatures"])
            self._save_raw_unlocked(tuple(as_observation(row) for row in payload["raw"]))
            db.execute("DELETE FROM pending WHERE id=1")

    def _resolve_signatures(
        self,
        rows: tuple[dict[str, Any], ...],
        *,
        observations: tuple[RawOnChainObservation, ...] = (),
        surface: OnChainSurface | None = None,
        signing_key: Ed25519PrivateKey | None = None,
    ) -> dict[str, dict[str, Any]]:
        from hunter.automation.issue_agent_state import canonical_json
        from hunter.onchain.evidence import signature_id as observation_id

        existing = {str(row["signature_id"]): row for row in self.evidence_signatures()}
        incoming = {observation_id(item): item for item in observations if item.event_type == "erc20_transfer"}
        stored = {observation_id(item): item for item in self.raw() if item.get("event_type") == "erc20_transfer"}
        for row in rows:
            signature_id = str(row["signature_id"])
            previous = existing.get(signature_id)
            if previous is not None and canonical_json(previous) != canonical_json(row):
                old = stored.get(signature_id)
                new = incoming.get(signature_id)
                if (
                    old is None
                    or new is None
                    or surface is None
                    or signing_key is None
                    or not _can_upgrade_transfer(old, new, previous, row, surface, signing_key)
                ):
                    raise ValueError("conflicting capital-flow evidence signature")
            existing[signature_id] = row
        return existing

    def save_checkpoint(self, chain_id: int, project: str, block_number: int, block_hash: str) -> None:
        self._upsert(
            "checkpoints.jsonl",
            lambda row: str(row["checkpoint_id"]),
            (
                {
                    "checkpoint_id": f"{chain_id}:{project}",
                    "chain_id": chain_id,
                    "project": project,
                    "block_number": block_number,
                    "block_hash": block_hash,
                    "updated_at": datetime.now().astimezone().isoformat(),
                },
            ),
        )

    def raw(self) -> tuple[dict[str, Any], ...]:
        return _read_jsonl(self.root / "raw_observations.jsonl")

    def flows(self) -> tuple[dict[str, Any], ...]:
        return _read_jsonl(self.root / "capital_flows.jsonl")

    def snapshots(self) -> tuple[dict[str, Any], ...]:
        return _read_jsonl(self.root / "snapshots.jsonl")

    def provider_states(self) -> tuple[dict[str, Any], ...]:
        return _read_jsonl(self.root / "provider_status.jsonl")

    def checkpoints(self) -> tuple[dict[str, Any], ...]:
        return _read_jsonl(self.root / "checkpoints.jsonl")

    def evidence_signatures(self) -> tuple[dict[str, Any], ...]:
        return _read_jsonl(self.root / "evidence_signatures.jsonl")

    def _upsert(self, name: str, key: Callable[[dict[str, Any]], str], rows: object) -> None:
        path = self.root / name
        existing = {key(row): row for row in _read_jsonl(path)}
        for row in rows:  # type: ignore[union-attr]
            existing[key(row)] = row
        temporary = path.with_name(f".{name}.{uuid4().hex}.tmp")
        try:
            with temporary.open("w", encoding="utf-8") as handle:
                for row in sorted(existing.values(), key=key):
                    handle.write(json.dumps(row, sort_keys=True, default=_json_default))
                    handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, path)
        finally:
            if temporary.exists():
                temporary.unlink()


def _payload(row: RawOnChainObservation | CapitalFlowRecord | CapitalFlowSnapshot | ProviderState) -> dict[str, Any]:
    return asdict(row)


def _read_jsonl(path: Path) -> tuple[dict[str, Any], ...]:
    if not path.exists():
        return ()
    return tuple(json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip())


def _json_default(value: object) -> str:
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)
    return str(value)


def _can_upgrade_transfer(
    old: dict[str, Any],
    new: RawOnChainObservation,
    old_signature: dict[str, Any],
    new_signature: dict[str, Any],
    surface: OnChainSurface,
    signing_key: Ed25519PrivateKey,
) -> bool:
    from hunter.onchain.evidence import (
        as_observation,
        has_independent_corroboration,
        observation_comparison_value,
        sign_observation,
    )

    previous = as_observation(old)
    if has_independent_corroboration(previous) or not has_independent_corroboration(new):
        return False
    before = dict(observation_comparison_value(previous))
    after = dict(observation_comparison_value(new))
    for value in (before, after):
        for field in (
            "acquisition_timestamp",
            "receipt_verified_at",
            "rpc_request_count",
            "log_endpoint",
            "receipt_endpoint",
            "corroborating_endpoints",
        ):
            value.pop(field, None)
    return (
        before == after
        and old_signature == sign_observation(previous, surface, signing_key)
        and new_signature == sign_observation(new, surface, signing_key)
    )
