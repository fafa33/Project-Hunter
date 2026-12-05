import hashlib
import json
import sqlite3
from dataclasses import replace

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from membership_helpers import NOW, REPO, snapshot

from hunter.discovery.canonical_history import CanonicalEntityRecord
from hunter.discovery.repository import CandidateRegistryRepository
from hunter.market_validation.membership_history import ImmutableMembershipHistory, TrustedIngress
from hunter.market_validation.trusted_membership import (
    EVIDENCE_DOMAIN,
    PinnedMembershipTrust,
    RegistryIdentityVerifier,
    canonical_bytes,
)


def signed(key, digest):
    claim = {"repository": REPO, "payload_digest": digest}
    return json.dumps({"payload": claim, "signature": key.sign(EVIDENCE_DOMAIN + canonical_bytes(claim)).hex()})


def test_signed_ingress_binds_trusted_clock_and_registry(tmp_path):
    registry = CandidateRegistryRepository(tmp_path / "registry.sqlite")
    evidence_key = Ed25519PrivateKey.generate()
    trust = PinnedMembershipTrust(REPO, evidence_key.public_key(), Ed25519PrivateKey.generate().public_key())

    def sign(digest):
        return signed(evidence_key, digest)

    registry.append_signed_canonical_entity(
        CanonicalEntityRecord(
            candidate_id="candidate-1",
            canonical_entity_id="entity-1",
            representation="bitcoin:mainnet:native",
            outcome="exact",
            lifecycle_status="identified",
            source_digest="sha256:source",
            source_reference="registry:source",
            policy_version="v1",
            observed_at=NOW,
            known_at=NOW,
            upstream_attestation="",
        ),
        repository=REPO,
        clock=lambda: NOW,
        sign_digest=sign,
        verify_attestation=trust.verify_registry_identity,
    )
    history = ImmutableMembershipHistory(tmp_path / "membership.sqlite", repository=REPO, clock=lambda: NOW)
    ingress = TrustedIngress(
        history,
        registry=RegistryIdentityVerifier(registry),
        clock=lambda: NOW,
        verify_registry_attestation=trust.verify_registry_identity,
        sign_evidence_digest=sign,
        verify_evidence=trust.verify_evidence,
    )
    assert ingress.ingest(replace(snapshot(1), upstream_attestation=""))
    with sqlite3.connect(history.path) as conn:
        payload = json.loads(conn.execute("SELECT content FROM membership_history").fetchone()[0])
    assert payload["ingested_at"] == NOW.isoformat()
    digest = hashlib.sha256(
        canonical_bytes({k: v for k, v in payload.items() if k != "upstream_attestation"})
    ).hexdigest()
    assert trust.verify_evidence(payload["upstream_attestation"], digest)
    assert not trust.verify_evidence(payload["upstream_attestation"], "0" * 64)


def test_signed_ingress_fails_closed_without_verified_authority(tmp_path):
    history = ImmutableMembershipHistory(tmp_path / "membership.sqlite", repository=REPO, clock=lambda: NOW)

    class Registry:
        def verify_historical_entity(self, *args, **kwargs):
            return True

    with pytest.raises(ValueError, match="authenticated historical Registry verifier"):
        TrustedIngress(history, registry=Registry())
    with pytest.raises(ValueError, match="signed membership ingress requires authenticated Registry"):
        TrustedIngress(history, sign_evidence_digest=lambda _: "fake")
    with pytest.raises(ValueError, match="pinned membership evidence verifier"):
        TrustedIngress(
            history,
            registry=Registry(),
            verify_registry_attestation=lambda _: True,
            sign_evidence_digest=lambda _: "fake",
        )
    ingress = TrustedIngress(
        history,
        registry=Registry(),
        verify_registry_attestation=lambda _: True,
        clock=lambda: NOW,
        sign_evidence_digest=lambda _: "fake",
        verify_evidence=lambda *_: False,
    )
    with pytest.raises(ValueError, match="membership evidence attestation unverified"):
        ingress.ingest(replace(snapshot(), upstream_attestation=""))
    with sqlite3.connect(history.path) as conn:
        assert conn.execute("SELECT count(*) FROM membership_history").fetchone()[0] == 0


def test_shadow_reauthorizes_eligibility_at_cutoff_and_preserves_native_targets(tmp_path):
    from datetime import timedelta

    from membership_helpers import anchor

    from hunter.market_validation.shadow_market_binding import authorize_market_bindings
    from hunter.market_validation.trusted_membership import ANCHOR_DOMAIN

    evidence_key, anchor_key = Ed25519PrivateKey.generate(), Ed25519PrivateKey.generate()
    trust = PinnedMembershipTrust(REPO, evidence_key.public_key(), anchor_key.public_key())
    registry = CandidateRegistryRepository(tmp_path / "registry.sqlite")
    history = ImmutableMembershipHistory(tmp_path / "history.sqlite", repository=REPO, clock=lambda: NOW)

    def sign(digest):
        return signed(evidence_key, digest)

    ingress = TrustedIngress(
        history,
        registry=RegistryIdentityVerifier(registry),
        clock=lambda: NOW,
        verify_registry_attestation=trust.verify_registry_identity,
        sign_evidence_digest=sign,
        verify_evidence=trust.verify_evidence,
    )

    def append(row, known):
        registry.append_signed_canonical_entity(
            row,
            repository=REPO,
            clock=lambda: known,
            sign_digest=sign,
            verify_attestation=trust.verify_registry_identity,
        )

    proofs = {}

    def add_document(content):
        digest = hashlib.sha256(content).hexdigest()
        proofs[digest] = content
        return digest

    first = snapshot(0)
    native = "bitcoin:mainnet:native:btc"
    document = {
        "schema": "hunter-native-market-proof-v1",
        "candidate": first.candidate_id,
        "entity": first.canonical_entity_id,
        "representation": native,
        "provider": "coingecko",
        "market_scope": "native-only",
        "provider_id": "sample-native",
        "identity_evidence_sha256": add_document(b"issuer evidence fixture"),
        "market_scope_evidence_sha256": add_document(b"provider scope evidence fixture"),
        "effective_at": NOW.isoformat(),
        "observed_at": NOW.isoformat(),
    }
    source_digest = add_document(json.dumps(document, sort_keys=True).encode())
    records = []
    for i in range(50):
        s = snapshot(i)
        if i == 0:
            s = replace(s, source_digest=source_digest)
        item = CanonicalEntityRecord(
            candidate_id=s.candidate_id,
            canonical_entity_id=s.canonical_entity_id,
            representation=(native if i == 0 else f"eip155:1/erc20:0x{i:040x}"),
            outcome="exact",
            lifecycle_status="identified",
            source_digest=s.source_digest,
            source_reference=s.registry_reference,
            policy_version="v1",
            observed_at=NOW,
            known_at=NOW,
            upstream_attestation="",
        )
        records.append(item)
        append(item, NOW)
        ingress.ingest(replace(s, upstream_attestation=""))
    tip = anchor(history)
    payload = {"repository": REPO, "sequence": tip.sequence, "digest": tip.digest}
    signed_anchor = json.dumps(
        {"payload": payload, "signature": anchor_key.sign(ANCHOR_DOMAIN + canonical_bytes(payload)).hex()}
    )

    def authorize(cutoff, loader=None):
        return authorize_market_bindings(
            history,
            registry,
            trust=trust,
            signed_external_anchor=signed_anchor,
            cutoff=cutoff,
            run_id="shadow",
            baseline_run_id="baseline",
            policy_version="v1",
            output_directory="reports/shadow",
            baseline_output_directory="reports/baseline",
            load_native_proof=loader,
        )

    states = (
        {"lifecycle_status": "archived"},
        {"outcome": "ambiguous"},
        {"canonical_entity_id": "replacement"},
        {"lifecycle_status": "rejected"},
    )
    for offset, state in enumerate(states, 1):
        known = NOW + timedelta(minutes=offset)
        append(replace(records[1], known_at=known, **state), known)
        blocked, bindings = authorize(known)
        assert not blocked.runnable and len(blocked.targets) == 49 and not bindings
        assert "entity-1" not in {r.project_id for r in blocked.targets}
    historic, bindings = authorize(NOW)
    assert historic.runnable and len(historic.targets) == 50 and len(bindings) == 49
    assert "entity-0" in {r.project_id for r in historic.targets}
    assert "entity-0" not in {r.entity for r in bindings}

    universe, bindings = authorize(NOW, proofs.get)
    assert universe.runnable and len(bindings) == 50
    attached = next(binding for binding in bindings if binding.entity == "entity-0")
    assert attached.address == "sample-native" and attached.native_proof_sha256 == source_digest

    def corrupt_scope(key):
        return b"tampered" if key == document["market_scope_evidence_sha256"] else proofs.get(key)

    assert len(authorize(NOW, corrupt_scope)[1]) == 49
    assert len(authorize(NOW, lambda _: b"unsigned ticker map")[1]) == 49
