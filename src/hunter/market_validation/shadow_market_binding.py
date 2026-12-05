"""ADR 0040 Shadow only: bind live market evidence to signed representations."""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from hunter.acquisition.models import AcquisitionRequest, RawEvidence
from hunter.acquisition.providers.coingecko import CoinGeckoEvidenceNormalizer, CoinGeckoProvider
from hunter.acquisition.repositories import InMemoryAcquisitionRepository
from hunter.acquisition.validator import EvidenceAcquisitionValidator
from hunter.discovery.repository import CandidateRegistryRepository
from hunter.market_validation.acquisition_sources import acquisition_engine_sources
from hunter.market_validation.membership_history import ImmutableMembershipHistory
from hunter.market_validation.models import EngineValidationSource
from hunter.market_validation.trusted_membership import PinnedMembershipTrust
from hunter.market_validation.universe_membership import AuthorizedUniverse

_EVM_PLATFORMS = {"1": "ethereum", "10": "optimistic-ethereum", "42161": "arbitrum-one", "324": "zksync"}
_SOLANA = "solana:5eykt4UsFv8P8NJdTREpY1vzqKqZKvdpKuc147dw2N9d"
_MAX_AGE = timedelta(days=1)


@dataclass(frozen=True)
class MarketBinding:
    entity: str
    candidate: str
    registry_digest: str
    representation: str
    platform: str
    address: str


@dataclass(frozen=True)
class ContractObservation:
    binding: MarketBinding
    received: datetime
    response_json: str


def _contract(representation: str) -> tuple[str, str] | None:
    evm = re.fullmatch(r"eip155:([1-9][0-9]*)/erc20:(0x[0-9a-f]{40})", representation)
    if evm and evm[1] in _EVM_PLATFORMS:
        return _EVM_PLATFORMS[evm[1]], evm[2]
    solana = re.fullmatch(re.escape(_SOLANA) + r"/spl:([1-9A-HJ-NP-Za-km-z]{32,44})", representation)
    return ("solana", solana[1]) if solana else None


def authorize_market_bindings(
    history: ImmutableMembershipHistory,
    registry: CandidateRegistryRepository,
    *,
    trust: PinnedMembershipTrust,
    signed_external_anchor: str,
    cutoff: datetime,
    run_id: str,
    baseline_run_id: str,
    policy_version: str,
    output_directory: str,
    baseline_output_directory: str,
) -> tuple[AuthorizedUniverse, tuple[MarketBinding, ...]]:
    universe = trust.authorize_shadow(
        history,
        signed_external_anchor=signed_external_anchor,
        cutoff=cutoff,
        run_id=run_id,
        baseline_run_id=baseline_run_id,
        policy_version=policy_version,
        output_directory=output_directory,
        baseline_output_directory=baseline_output_directory,
    )
    if not universe.runnable:
        return universe, ()
    membership = {
        row.candidate_id: row
        for row in history.as_of(
            universe.cutoff,
            verify_attestation=trust.verify_evidence,
            trusted_anchor=trust.verify_anchor(signed_external_anchor),
        )
    }
    registry_rows = registry.canonical_identity_rows_as_of(
        repository=trust.repository, cutoff=universe.cutoff, verify_attestation=trust.verify_registry_identity
    )
    bindings = []
    for decision in universe.decisions:
        if decision.outcome != "included":
            continue
        row = membership[decision.candidate_id]
        record = registry_rows.get(decision.entity_id)
        if record is None:
            continue
        digest, claim = record
        if (
            claim["candidate_id"] != decision.candidate_id
            or claim["source_digest"] != row.source_digest
            or datetime.fromisoformat(claim["observed_at"]) != row.observed_at
        ):
            continue
        representation = claim["representation"]
        contract = _contract(representation)
        if contract:
            bindings.append(MarketBinding(decision.entity_id, decision.candidate_id, digest, representation, *contract))
    multiplicity = Counter((binding.platform, binding.address) for binding in bindings)
    return universe, tuple(b for b in bindings if multiplicity[b.platform, b.address] == 1)


def collect_contract_observation(provider: CoinGeckoProvider, binding: MarketBinding) -> ContractObservation:
    platform, address = binding.platform, binding.address
    if _contract(binding.representation) != (platform, address):
        raise ValueError("noncanonical contract")
    payload = provider.contract_market_response(platform, address)
    return ContractObservation(
        binding,
        datetime.now(UTC),
        json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False),
    )


def _market_raw(obs: ContractObservation, cutoff: datetime) -> RawEvidence:
    b = obs.binding
    if _contract(b.representation) != (b.platform, b.address):
        raise ValueError("noncanonical contract")
    if obs.received.tzinfo is None or obs.received.utcoffset() is None:
        raise ValueError("observation lacks timezone")
    if not cutoff - _MAX_AGE <= obs.received <= cutoff:
        raise ValueError("observation not fresh and knowable at cutoff")
    data: dict[str, Any] = json.loads(obs.response_json)
    reported = data["platforms"][b.platform]
    if not isinstance(reported, str) or (reported if b.platform == "solana" else reported.lower()) != b.address:
        raise ValueError("provider contract differs from signed representation")
    details = data.get("detail_platforms", {}).get(b.platform)
    if details is not None:
        detail_address = details["contract_address"]
        if (
            not isinstance(detail_address, str)
            or (detail_address if b.platform == "solana" else detail_address.lower()) != b.address
        ):
            raise ValueError("provider platform details contradict the contract")
    coin_id = data["id"]
    if not isinstance(coin_id, str) or not re.fullmatch(r"[a-z0-9][a-z0-9-]*", coin_id):
        raise ValueError("invalid provider identifier")
    market = data["market_data"]
    when = datetime.fromisoformat(market["last_updated"])
    if when.tzinfo is None or when.utcoffset() is None or not cutoff - _MAX_AGE <= when <= obs.received:
        raise ValueError("provider data stale or newer than retrieval")
    status = {}
    for raw, field in (("current_price", "price"), ("market_cap", "market_cap"), ("total_volume", "volume")):
        val = market[raw]["usd"]
        if type(val) not in (int, float) or not math.isfinite(val) or val <= 0:
            raise ValueError("invalid USD market metric")
        status[field] = val
    rank = data["market_cap_rank"]
    if type(rank) is not int or rank < 1:
        raise ValueError("missing market cap rank")
    name, symbol = data["name"], data["symbol"]
    if not all(isinstance(item, str) and item.strip() for item in (name, symbol)):
        raise ValueError("missing provider market labels")
    payload = {
        **status,
        "id": coin_id,
        "name": name,
        "symbol": symbol,
        "market_cap_rank": rank,
        "last_updated": when.isoformat(),
        "registry_digest": b.registry_digest,
        "representation": b.representation,
        "response_sha256": hashlib.sha256(obs.response_json.encode()).hexdigest(),
    }
    return RawEvidence(
        provider="coingecko",
        collector="coingecko-contract-api",
        raw_source_id=coin_id,
        domain="market",
        metric="coingecko_market_profile",
        target_id=b.entity,
        retrieved_at=obs.received,
        payload=payload,
        source_url=f"https://api.coingecko.com/api/v3/coins/{b.platform}/contract/{b.address}",
        repository_id=f"coingecko:{b.entity}",
    )


def assemble_bound_market_sources(
    universe: AuthorizedUniverse,
    bindings: tuple[MarketBinding, ...],
    observations: tuple[ContractObservation, ...],
) -> tuple[dict[str, tuple[EngineValidationSource, ...]], dict[str, str]]:
    """Replay the observed snapshot; does not import unbound Baseline engines."""
    if not universe.runnable:
        return {}, {}
    admitted = {b.entity: b.candidate for b in bindings}
    included = {d.entity_id: d.candidate_id for d in universe.decisions if d.outcome == "included"}
    if (
        len(admitted) != len(bindings)
        or any(included.get(b.entity) != b.candidate for b in bindings)
        or len({(b.platform, b.address) for b in bindings}) != len(bindings)
    ):
        raise ValueError("ambiguous or unauthorized market binding")
    allowed = set(bindings)
    counts = Counter(item.binding for item in observations)
    rejected = {}
    raws = []
    for item in observations:
        if item.binding not in allowed:
            continue
        entity = item.binding.entity
        if counts[item.binding] != 1:
            rejected[entity] = "duplicate-observation"
            continue
        try:
            raws.append(_market_raw(item, universe.cutoff))
        except (ValueError, KeyError, TypeError, AttributeError, OverflowError):
            rejected[entity] = "unverifiable-market-observation"
    # A provider coin ID cannot be scored for two distinct signed targets.
    provider_ids = Counter(raw.raw_source_id for raw in raws)
    repository = InMemoryAcquisitionRepository()
    validator = EvidenceAcquisitionValidator()
    for raw in raws:
        if provider_ids[raw.raw_source_id] != 1:
            rejected[raw.target_id] = "ambiguous-provider-identity"
            continue
        request = AcquisitionRequest("market", raw.metric, raw.target_id, universe.cutoff)
        normalized = CoinGeckoEvidenceNormalizer().normalize((raw,), request)
        validations = validator.validate(normalized, as_of=universe.cutoff)
        if len(validations) != 1 or validations[0].status != "valid":
            rejected[raw.target_id] = "acquisition-validation-failed"
            continue
        repository.save_raw((raw,))
        repository.save_normalized(normalized)
        repository.save_validations(validations)
    return acquisition_engine_sources(repository, as_of=universe.cutoff), rejected
