"""ADR 0040 Shadow only: bind live market evidence to signed representations."""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections import Counter
from collections.abc import Callable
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
_COIN_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,127}")
_NATIVE_MARKETS = "native-market"
_MARKET_URL = "https://api.coingecko.com/api/v3/coins/markets"


@dataclass(frozen=True)
class MarketBinding:
    entity: str
    candidate: str
    registry_digest: str
    representation: str
    platform: str
    address: str
    native_proof_sha256: str = ""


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


def _native_representation(representation: str) -> bool:
    if representation in {"bitcoin:mainnet:native:btc", "ethereum:mainnet:native"}:
        return True
    if not representation.startswith("native:"):
        return False
    try:
        coordinates = json.loads(representation.removeprefix("native:"), object_pairs_hook=_unique_json)
    except ValueError:
        return False
    return (
        isinstance(coordinates, dict)
        and isinstance(coordinates.get("native"), str)
        and bool(coordinates["native"].strip())
        and bool(
            {"chain_id", "network_id", "network", "genesis", "genesis_checkpoint", "genesis_indep_hash"}
            & coordinates.keys()
        )
        and not {"contract_address", "wrapped", "bridge", "token_address"} & coordinates.keys()
    )


def _unique_json(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj: dict[str, Any] = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError("duplicate key in native market proof")
        obj[key] = value
    return obj


def _native_binding(
    claim: dict[str, Any],
    registry_digest: str,
    *,
    entity: str,
    candidate: str,
    cutoff: datetime,
    load_proof: Callable[[str], bytes | None],
) -> MarketBinding | None:
    representation = claim["representation"]
    digest = claim["source_digest"].removeprefix("sha256:")
    if not _native_representation(representation) or not re.fullmatch(r"[a-f0-9]{64}", digest):
        return None
    content = load_proof(digest)
    if not content or len(content) > 65536 or hashlib.sha256(content).hexdigest() != digest:
        return None
    doc = json.loads(content, object_pairs_hook=_unique_json)
    expected = {
        "schema",
        "candidate",
        "entity",
        "representation",
        "provider",
        "market_scope",
        "provider_id",
        "identity_evidence_sha256",
        "market_scope_evidence_sha256",
        "effective_at",
        "observed_at",
    }
    if not isinstance(doc, dict) or set(doc) != expected:
        return None
    if (
        doc["schema"] != "hunter-native-market-proof-v1"
        or (doc["candidate"], doc["entity"], doc["representation"]) != (candidate, entity, representation)
        or doc["provider"] != "coingecko"
        or doc["market_scope"] != "native-only"
        or not isinstance(doc["provider_id"], str)
        or not _COIN_ID.fullmatch(doc["provider_id"])
    ):
        return None
    if doc["identity_evidence_sha256"] == doc["market_scope_evidence_sha256"]:
        return None
    for label in ("identity_evidence_sha256", "market_scope_evidence_sha256"):
        ref = doc[label]
        if not isinstance(ref, str) or not re.fullmatch(r"[a-f0-9]{64}", ref):
            return None
        payload = load_proof(ref)
        if not payload or len(payload) > 65536 or hashlib.sha256(payload).hexdigest() != ref:
            return None
    times = tuple(datetime.fromisoformat(doc[k]) for k in ("effective_at", "observed_at"))
    effective, observed = times
    if (
        any(t.tzinfo is None or t.utcoffset() is None for t in times)
        or not effective <= observed <= datetime.fromisoformat(claim["observed_at"]) <= cutoff
        or observed < cutoff - _MAX_AGE
    ):
        return None
    return MarketBinding(
        entity, candidate, registry_digest, representation, _NATIVE_MARKETS, doc["provider_id"], digest
    )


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
    load_native_proof: Callable[[str], bytes | None] | None = None,
) -> tuple[AuthorizedUniverse, tuple[MarketBinding, ...]]:
    universe, registry_rows = trust.authorize_registry_shadow(
        history,
        registry,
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
    bindings = []
    for decision in universe.decisions:
        if decision.outcome != "included":
            continue
        digest, claim = registry_rows[decision.entity_id]
        representation = claim["representation"]
        contract = _contract(representation)
        if contract:
            bindings.append(MarketBinding(decision.entity_id, decision.candidate_id, digest, representation, *contract))
        elif load_native_proof is not None:
            try:
                native = _native_binding(
                    claim,
                    digest,
                    entity=decision.entity_id,
                    candidate=decision.candidate_id,
                    cutoff=cutoff,
                    load_proof=load_native_proof,
                )
            except (ValueError, KeyError, TypeError, OSError):
                continue
            if native is not None:
                bindings.append(native)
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


def collect_native_observations(
    provider: CoinGeckoProvider, bindings: tuple[MarketBinding, ...]
) -> tuple[ContractObservation, ...]:
    by_id = {b.address: b for b in bindings}
    if not by_id or len(by_id) != len(bindings) or any(b.platform != _NATIVE_MARKETS for b in bindings):
        raise ValueError("ambiguous native collection batch")
    payload = provider.native_market_response(tuple(sorted(by_id)))
    received = datetime.now(UTC)
    if not isinstance(payload, list):
        raise ValueError("unexpected native market response")
    ids = tuple(row["id"] for row in payload if isinstance(row, dict) and isinstance(row.get("id"), str))
    if len(ids) != len(payload) or len(set(ids)) != len(ids) or set(ids) - by_id.keys():
        raise ValueError("duplicate or unbound native market response")
    return tuple(
        ContractObservation(
            by_id[row["id"]], received, json.dumps(row, sort_keys=True, separators=(",", ":"), allow_nan=False)
        )
        for row in payload
    )


def _native_raw(observation: ContractObservation, cutoff: datetime) -> RawEvidence:
    b = observation.binding
    if (
        not _native_representation(b.representation)
        or not _COIN_ID.fullmatch(b.address)
        or not re.fullmatch(r"[a-f0-9]{64}", b.native_proof_sha256)
    ):
        raise ValueError("noncanonical native binding")
    data = json.loads(observation.response_json, object_pairs_hook=_unique_json)
    if data["id"] != b.address:
        raise ValueError("native provider identifier changed")
    when = datetime.fromisoformat(data["last_updated"])
    received = observation.received
    if (
        when.tzinfo is None
        or when.utcoffset() is None
        or received.tzinfo is None
        or received.utcoffset() is None
        or not cutoff - _MAX_AGE <= when <= received <= cutoff
    ):
        raise ValueError("native observation time is invalid")
    return _raw_metrics(
        observation,
        data,
        {"price": data["current_price"], "market_cap": data["market_cap"], "volume": data["total_volume"]},
        when,
        "coingecko-native-shadow",
        _MARKET_URL,
    )


def _market_raw(obs: ContractObservation, cutoff: datetime) -> RawEvidence:
    b = obs.binding
    if b.platform == _NATIVE_MARKETS:
        return _native_raw(obs, cutoff)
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
    return _raw_metrics(
        obs,
        data,
        {
            "price": market["current_price"]["usd"],
            "market_cap": market["market_cap"]["usd"],
            "volume": market["total_volume"]["usd"],
        },
        when,
        "coingecko-contract-api",
        f"https://api.coingecko.com/api/v3/coins/{b.platform}/contract/{b.address}",
    )


def _raw_metrics(
    obs: ContractObservation,
    data: dict[str, Any],
    status: dict[str, Any],
    when: datetime,
    collector: str,
    url: str,
) -> RawEvidence:
    b = obs.binding
    if any(type(value) not in (int, float) or not math.isfinite(value) or value <= 0 for value in status.values()):
        raise ValueError("invalid USD market metric")
    rank = data["market_cap_rank"]
    if type(rank) is not int or rank < 1:
        raise ValueError("missing market cap rank")
    name, symbol = data["name"], data["symbol"]
    if not all(isinstance(item, str) and item.strip() for item in (name, symbol)):
        raise ValueError("missing provider market labels")
    payload = {
        **status,
        "id": data["id"],
        "name": name,
        "symbol": symbol,
        "market_cap_rank": rank,
        "last_updated": when.isoformat(),
        "registry_digest": b.registry_digest,
        "representation": b.representation,
        "response_sha256": hashlib.sha256(obs.response_json.encode()).hexdigest(),
    }
    if b.native_proof_sha256:
        payload["native_proof_sha256"] = b.native_proof_sha256
    return RawEvidence(
        provider="coingecko",
        collector=collector,
        raw_source_id=data["id"],
        domain="market",
        metric="coingecko_market_profile",
        target_id=b.entity,
        retrieved_at=obs.received,
        payload=payload,
        source_url=url,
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
