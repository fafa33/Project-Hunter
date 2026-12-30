"""Canonical record encoding and Ed25519 primitives shared by existing ledgers.

This module moves the existing byte-exact primitives; it owns no signing key,
record admission, ledger, run policy, controller, or trust root. Callers retain
their original domains and independently pinned keys.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from typing import Any, Final

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

STATE_SIGNATURE_DOMAIN: Final = "hunter-issue-agent-state-v1"


class LedgerError(RuntimeError):
    """Base class. Every subclass is a fail-closed refusal, never a permissive default."""


class LedgerCorruptError(LedgerError):
    """The chain does not verify; the Issue freezes as ``STATE_CORRUPT``."""

    freeze_code = "STATE_CORRUPT"


def canonical_json(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8")


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def public_key_id(public_key: Ed25519PublicKey) -> str:
    return sha256_hex(public_key.public_bytes(Encoding.Raw, PublicFormat.Raw))


def _unsigned(record: Mapping[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in record.items() if key != "signature"}


def sign_record(
    unsigned: Mapping[str, Any], private_key: Ed25519PrivateKey, *, domain: str = STATE_SIGNATURE_DOMAIN
) -> dict[str, Any]:
    """Return the record with its K_STATE signature over the canonical unsigned bytes."""

    body = _unsigned(unsigned)
    value = private_key.sign(_signature_prefix(domain) + canonical_json(body)).hex()
    signature = {
        "alg": "ed25519",
        "key_id": public_key_id(private_key.public_key()),
        "domain": domain,
        "value": value,
    }
    return {**body, "signature": signature}


def _signature_prefix(domain: str) -> bytes:
    return (domain + "\x00").encode("utf-8")


def verify_record_signature(
    record: Mapping[str, Any],
    pinned_keys: Mapping[str, Ed25519PublicKey],
    *,
    domain: str = STATE_SIGNATURE_DOMAIN,
) -> None:
    signature = record.get("signature")
    if not isinstance(signature, dict):
        raise LedgerCorruptError("record is unsigned")
    if signature.get("domain") != domain:
        raise LedgerCorruptError("record is signed for another ledger domain")
    key = pinned_keys.get(str(signature.get("key_id")))
    if key is None:
        raise LedgerCorruptError("record signer key is not pinned")
    try:
        key.verify(
            bytes.fromhex(str(signature.get("value"))), _signature_prefix(domain) + canonical_json(_unsigned(record))
        )
    except (InvalidSignature, ValueError):
        raise LedgerCorruptError("record signature does not verify") from None
