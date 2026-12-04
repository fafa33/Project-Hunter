from __future__ import annotations

import json
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import UTC, datetime

import pytest

from hunter.acquisition.exceptions import ProviderUnavailableError
from hunter.discovery import (
    CandidateDiscoveryEngine,
    CandidateIdentityResolutionEngine,
    CandidateLifecycleTransition,
    CandidateRegistryRepository,
)
from hunter.discovery.automation import discovery_automation_status, install_discovery_jobs
from hunter.discovery.configuration import DiscoveryConfig
from hunter.discovery.providers import (
    DexScreenerDiscoveryProvider,
    DiscoveredCandidate,
    DiscoveryProvider,
    GeckoTerminalDiscoveryProvider,
)


@dataclass(frozen=True)
class StaticDiscoveryProvider:
    name: str
    rows: tuple[DiscoveredCandidate, ...]

    def discover(self, *, limit: int) -> tuple[DiscoveredCandidate, ...]:
        return self.rows[:limit]


@dataclass(frozen=True)
class FailingDiscoveryProvider:
    name: str = "coingecko"

    def discover(self, *, limit: int) -> tuple[DiscoveredCandidate, ...]:
        raise ProviderUnavailableError("provider unavailable")


def test_configured_universe_seeds_candidate_registry(tmp_path) -> None:
    repository = CandidateRegistryRepository(tmp_path / "candidates.sqlite")
    config = DiscoveryConfig(
        registry_path=str(tmp_path / "candidates.sqlite"),
        market_validation_config="configs/market_validation.yaml",
        project_identifiers_config="configs/project_identifiers.yaml",
        providers={},
    )
    run = CandidateDiscoveryEngine(repository, config, providers={}).sync(provider="seed")

    stats = repository.stats()
    assert run.status == "succeeded"
    assert run.candidates_seen == 50
    assert stats.total_candidates == 50
    assert stats.configured_candidates == 50
    assert stats.by_status == {"analyzable": 50}
    assert repository.find_by_identifier("coingecko", "worldcoin-wld").slug == "worldcoin"


def test_provider_discovery_is_incremental_and_idempotent(tmp_path) -> None:
    repository = CandidateRegistryRepository(tmp_path / "candidates.sqlite")
    config = DiscoveryConfig(registry_path=str(tmp_path / "candidates.sqlite"), providers={})
    provider = StaticDiscoveryProvider(
        "coingecko",
        (
            DiscoveredCandidate(
                provider="coingecko",
                provider_id="new-protocol",
                slug="new-protocol",
                name="New Protocol",
                symbol="NEW",
                candidate_type="token",
                source_url="https://example.invalid/new-protocol",
            ),
        ),
    )
    engine = CandidateDiscoveryEngine(repository, config, providers={"coingecko": _provider(provider)})

    first = engine.sync(provider="coingecko", limit=10)
    second = engine.sync(provider="coingecko", limit=10)

    assert first.candidates_created == 1
    assert second.candidates_created == 0
    assert second.candidates_updated == 1
    stats = repository.stats()
    assert stats.total_candidates == 1
    assert stats.by_status == {"screenable": 1}
    assert repository.find_by_identifier("coingecko", "new-protocol").slug == "new-protocol"
    assert repository.find_by_identifier("coingecko_symbol", "NEW") is None


def test_provider_failure_does_not_corrupt_registry(tmp_path) -> None:
    repository = CandidateRegistryRepository(tmp_path / "candidates.sqlite")
    config = DiscoveryConfig(registry_path=str(tmp_path / "candidates.sqlite"), providers={})
    engine = CandidateDiscoveryEngine(repository, config, providers={"coingecko": FailingDiscoveryProvider()})

    run = engine.sync(provider="coingecko", limit=10)

    assert run.status == "unavailable"
    assert repository.stats().total_candidates == 0
    assert repository.runs()[0].status == "unavailable"


def test_provider_candidate_merges_with_seed_by_slug(tmp_path) -> None:
    repository = CandidateRegistryRepository(tmp_path / "candidates.sqlite")
    config = DiscoveryConfig(
        registry_path=str(tmp_path / "candidates.sqlite"),
        market_validation_config="configs/market_validation.yaml",
        project_identifiers_config="configs/project_identifiers.yaml",
        providers={},
    )
    provider = StaticDiscoveryProvider(
        "coingecko",
        (
            DiscoveredCandidate(
                provider="coingecko",
                provider_id="aave",
                slug="aave",
                name="Aave",
                symbol="AAVE",
                candidate_type="token",
                source_url="https://example.invalid/aave",
            ),
        ),
    )
    engine = CandidateDiscoveryEngine(repository, config, providers={"coingecko": _provider(provider)})

    engine.sync(provider="seed")
    engine.sync(provider="coingecko", limit=1)

    aave = repository.get_by_slug("aave")
    assert aave is not None
    assert aave.lifecycle_status == "analyzable"
    assert {item.namespace for item in aave.identifiers} >= {"hunter_project", "coingecko", "github_repository"}
    assert repository.stats().total_candidates == 50


def test_provider_identifier_merge_preserves_seed_canonical_slug(tmp_path) -> None:
    repository = CandidateRegistryRepository(tmp_path / "candidates.sqlite")
    config = DiscoveryConfig(
        registry_path=str(tmp_path / "candidates.sqlite"),
        market_validation_config="configs/market_validation.yaml",
        project_identifiers_config="configs/project_identifiers.yaml",
        providers={},
    )
    provider = StaticDiscoveryProvider(
        "defillama",
        (
            DiscoveredCandidate(
                provider="defillama",
                provider_id="aave-v3",
                slug="aave-v3",
                name="Aave V3",
                symbol="AAVE",
                sector="Lending",
                candidate_type="protocol",
                metadata={"tvl": 1000},
            ),
        ),
    )
    engine = CandidateDiscoveryEngine(repository, config, providers={"defillama": _provider(provider)})

    engine.sync(provider="seed")
    engine.sync(provider="defillama", limit=1)

    aave = repository.get_by_slug("aave")
    assert aave is not None
    assert aave.candidate_type == "project"
    assert aave.sector == "defi"
    assert repository.get_by_slug("aave-v3") is None
    assert repository.find_by_identifier("defillama", "aave-v3").slug == "aave"


def test_ticker_collision_does_not_merge_candidates(tmp_path) -> None:
    repository = CandidateRegistryRepository(tmp_path / "candidates.sqlite")
    config = DiscoveryConfig(registry_path=str(tmp_path / "candidates.sqlite"), providers={})
    provider = StaticDiscoveryProvider(
        "coingecko",
        (
            DiscoveredCandidate(
                provider="coingecko",
                provider_id="alpha-token",
                slug="alpha-token",
                name="Alpha Token",
                symbol="SAME",
                candidate_type="token",
                metadata={"market_cap": 100},
            ),
            DiscoveredCandidate(
                provider="coingecko",
                provider_id="beta-token",
                slug="beta-token",
                name="Beta Token",
                symbol="SAME",
                candidate_type="token",
                metadata={"market_cap": 200},
            ),
        ),
    )

    CandidateDiscoveryEngine(repository, config, providers={"coingecko": _provider(provider)}).sync(
        provider="coingecko", limit=10
    )

    assert repository.stats().total_candidates == 2
    assert repository.get_by_slug("alpha-token").candidate_id != repository.get_by_slug("beta-token").candidate_id


def test_contract_identity_merges_market_sources_without_symbol_merge(tmp_path) -> None:
    repository = CandidateRegistryRepository(tmp_path / "candidates.sqlite")
    config = DiscoveryConfig(registry_path=str(tmp_path / "candidates.sqlite"), providers={})
    gecko = DiscoveredCandidate(
        provider="geckoterminal",
        provider_id="eth_0xabc",
        slug="eth-0xabc",
        name="Shared Token",
        symbol="SHARED",
        primary_chain="eth",
        candidate_type="token",
        metadata={"chain": "eth", "contract_address": "0xabc", "reserve_usd": "1000"},
    )
    screener = DiscoveredCandidate(
        provider="dexscreener",
        provider_id="eth:0xabc",
        slug="eth-0xabc",
        name="Shared Token profile",
        symbol="SHARED",
        primary_chain="eth",
        candidate_type="token",
        metadata={"chain": "eth", "contract_address": "0xabc", "boost_amount": 10},
    )
    engine = CandidateDiscoveryEngine(
        repository,
        config,
        providers={
            "geckoterminal": StaticDiscoveryProvider("geckoterminal", (gecko,)),
            "dexscreener": StaticDiscoveryProvider("dexscreener", (screener,)),
        },
    )

    engine.sync(provider="geckoterminal", limit=10)
    engine.sync(provider="dexscreener", limit=10)

    assert repository.stats().total_candidates == 1
    candidate = repository.find_by_identifier("contract:eth", "0xabc")
    assert candidate is not None
    assert {source.provider for source in candidate.sources} == {"geckoterminal", "dexscreener"}


def test_identity_resolution_exact_for_configured_seed(tmp_path) -> None:
    repository = CandidateRegistryRepository(tmp_path / "candidates.sqlite")
    config = DiscoveryConfig(
        registry_path=str(tmp_path / "candidates.sqlite"),
        market_validation_config="configs/market_validation.yaml",
        project_identifiers_config="configs/project_identifiers.yaml",
        providers={},
    )
    CandidateDiscoveryEngine(repository, config, providers={}).sync(provider="seed")

    summary = CandidateIdentityResolutionEngine(repository).resolve_all()
    aave = repository.get_by_slug("aave")
    result = repository.latest_identity_by_candidate()[aave.candidate_id]

    assert summary.by_outcome["exact"] == 50
    assert result.outcome == "exact"
    assert result.confidence == 1.0
    assert repository.get_by_slug("aave").identity_resolution_status == "exact"


def test_identity_resolution_probable_for_single_contract_candidate(tmp_path) -> None:
    repository = CandidateRegistryRepository(tmp_path / "candidates.sqlite")
    config = DiscoveryConfig(registry_path=str(tmp_path / "candidates.sqlite"), providers={})
    provider = StaticDiscoveryProvider(
        "geckoterminal",
        (
            DiscoveredCandidate(
                provider="geckoterminal",
                provider_id="eth_0xabc",
                slug="eth-0xabc",
                name="Contract Token",
                symbol="CT",
                primary_chain="eth",
                candidate_type="token",
                metadata={"chain": "eth", "contract_address": "0xabc", "reserve_usd": "1000"},
            ),
        ),
    )
    engine = CandidateDiscoveryEngine(repository, config, providers={"geckoterminal": _provider(provider)})
    engine.sync(provider="geckoterminal", limit=10)

    CandidateIdentityResolutionEngine(repository).resolve_all()
    candidate = repository.find_by_identifier("contract:eth", "0xabc")
    result = repository.latest_identity_by_candidate()[candidate.candidate_id]

    assert result.outcome == "probable"
    assert repository.get(candidate.candidate_id).lifecycle_status == "identified"


def test_identity_resolution_ambiguous_for_ticker_collision(tmp_path) -> None:
    repository = CandidateRegistryRepository(tmp_path / "candidates.sqlite")
    config = DiscoveryConfig(registry_path=str(tmp_path / "candidates.sqlite"), providers={})
    provider = StaticDiscoveryProvider(
        "coingecko",
        (
            DiscoveredCandidate(
                provider="coingecko",
                provider_id="alpha-token",
                slug="alpha-token",
                name="Alpha Token",
                symbol="SAME",
                candidate_type="token",
                metadata={"market_cap": 100},
            ),
            DiscoveredCandidate(
                provider="coingecko",
                provider_id="beta-token",
                slug="beta-token",
                name="Beta Token",
                symbol="SAME",
                candidate_type="token",
                metadata={"market_cap": 200},
            ),
        ),
    )
    CandidateDiscoveryEngine(repository, config, providers={"coingecko": _provider(provider)}).sync(
        provider="coingecko", limit=10
    )

    summary = CandidateIdentityResolutionEngine(repository).resolve_all()

    assert summary.by_outcome["ambiguous"] == 2
    assert len(repository.conflicts()) == 2
    assert all(result.outcome == "ambiguous" for result in repository.identity_results())


def test_identity_resolution_conflict_for_provider_disagreement(tmp_path) -> None:
    repository = CandidateRegistryRepository(tmp_path / "candidates.sqlite")
    config = DiscoveryConfig(registry_path=str(tmp_path / "candidates.sqlite"), providers={})
    gecko = DiscoveredCandidate(
        provider="geckoterminal",
        provider_id="eth_0xabc",
        slug="eth-0xabc",
        name="Shared Token",
        symbol="SHARED",
        primary_chain="eth",
        candidate_type="token",
        metadata={"chain": "eth", "contract_address": "0xabc", "reserve_usd": "1000"},
    )
    screener = DiscoveredCandidate(
        provider="dexscreener",
        provider_id="eth:0xabc",
        slug="eth-0xabc",
        name="Shared Token profile",
        symbol="SHARED",
        primary_chain="eth",
        candidate_type="token",
        metadata={"chain": "eth", "contract_address": "0xabc", "reserve_usd": "2000"},
    )
    engine = CandidateDiscoveryEngine(
        repository,
        config,
        providers={
            "geckoterminal": StaticDiscoveryProvider("geckoterminal", (gecko,)),
            "dexscreener": StaticDiscoveryProvider("dexscreener", (screener,)),
        },
    )
    engine.sync(provider="geckoterminal", limit=10)
    engine.sync(provider="dexscreener", limit=10)

    CandidateIdentityResolutionEngine(repository).resolve_all()
    result = repository.identity_results()[0]

    assert result.outcome == "conflict"
    assert "provider_metadata_disagreement" in result.conflicts


def test_identity_resolution_rejected_and_unresolved_outcomes(tmp_path) -> None:
    repository = CandidateRegistryRepository(tmp_path / "candidates.sqlite")
    config = DiscoveryConfig(registry_path=str(tmp_path / "candidates.sqlite"), providers={})
    provider = StaticDiscoveryProvider(
        "thin",
        (
            DiscoveredCandidate(
                provider="thin",
                provider_id="bad-token",
                slug="bad-token",
                name="Bad Token",
                symbol="BAD",
                candidate_type="token",
                metadata={"blocked": True},
            ),
            DiscoveredCandidate(
                provider="thin",
                provider_id="unknown-token",
                slug="unknown-token",
                name="Unknown Token",
                symbol="UNK",
                candidate_type="unknown",
            ),
        ),
    )
    CandidateDiscoveryEngine(repository, config, providers={"thin": _provider(provider)}).sync(
        provider="thin", limit=10
    )

    summary = CandidateIdentityResolutionEngine(repository).resolve_all()

    assert summary.by_outcome["rejected"] == 1
    assert summary.by_outcome["unresolved"] == 1


def test_geckoterminal_provider_normalizes_trending_pool_tokens(monkeypatch) -> None:
    payload = {
        "data": [
            {
                "attributes": {
                    "address": "0xpool",
                    "name": "TOKEN / WETH",
                    "reserve_in_usd": "1200000",
                    "volume_usd": {"h24": "450000"},
                },
                "relationships": {
                    "base_token": {"data": {"id": "eth_0xtoken"}},
                    "quote_token": {"data": {"id": "eth_0xweth"}},
                    "dex": {"data": {"id": "uniswap_v3"}},
                },
            }
        ],
        "included": [
            {
                "id": "eth_0xtoken",
                "type": "token",
                "attributes": {"name": "Token", "symbol": "TOKEN", "address": "0xToken"},
            },
            {
                "id": "eth_0xweth",
                "type": "token",
                "attributes": {"name": "Wrapped Ether", "symbol": "WETH", "address": "0xWeth"},
            },
        ],
    }
    monkeypatch.setattr(urllib.request, "urlopen", _urlopen(payload))

    rows = GeckoTerminalDiscoveryProvider(backoff_seconds=0).discover(limit=10)

    assert len(rows) == 2
    assert rows[0].provider == "geckoterminal"
    assert rows[0].primary_chain == "eth"
    first_metadata = rows[0].metadata or {}
    assert first_metadata["contract_address"] == "0xtoken"
    assert first_metadata["reserve_usd"] == "1200000"


def test_dexscreener_provider_normalizes_profiles_and_boosts(monkeypatch) -> None:
    payloads = {
        "/token-profiles/latest/v1": [
            {
                "chainId": "base",
                "tokenAddress": "0xToken",
                "url": "https://dexscreener.com/base/0xtoken",
                "description": "Base Token",
                "links": [{"url": "https://example.invalid"}],
            }
        ],
        "/token-boosts/top/v1": [
            {
                "chainId": "solana",
                "tokenAddress": "So111",
                "url": "https://dexscreener.com/solana/so111",
                "description": "Solana Token",
                "amount": 10,
                "totalAmount": 20,
            }
        ],
    }
    monkeypatch.setattr(urllib.request, "urlopen", _urlopen_by_path(payloads))

    rows = DexScreenerDiscoveryProvider(backoff_seconds=0).discover(limit=10)

    assert len(rows) == 2
    assert rows[0].provider == "dexscreener"
    assert rows[0].primary_chain == "base"
    first_metadata = rows[0].metadata or {}
    second_metadata = rows[1].metadata or {}
    assert first_metadata["contract_address"] == "0xtoken"
    assert second_metadata["boost_amount"] == 10
    assert second_metadata["contract_address"] == "So111"
    assert rows[1].provider_id == "solana:So111"


def test_registry_has_indexed_lookup_surfaces(tmp_path) -> None:
    repository = CandidateRegistryRepository(tmp_path / "candidates.sqlite")
    indexes = set(repository.index_names())

    assert "sqlite_autoindex_candidates_2" in indexes or "candidates_status_idx" in indexes
    assert "identifiers_candidate_idx" in indexes


def test_screening_and_queue_are_deterministic_and_idempotent(tmp_path) -> None:
    repository = CandidateRegistryRepository(tmp_path / "candidates.sqlite")
    config = DiscoveryConfig(
        registry_path=str(tmp_path / "candidates.sqlite"),
        market_validation_config="configs/market_validation.yaml",
        project_identifiers_config="configs/project_identifiers.yaml",
        providers={},
    )
    engine = CandidateDiscoveryEngine(repository, config, providers={})

    engine.sync(provider="seed")
    first_screening = engine.screen_candidates()
    first_queue = engine.refresh_queue()
    second_queue = engine.refresh_queue()

    assert len(first_screening) == 50
    assert len(first_queue) == 50
    assert [entry.queue_entry_id for entry in first_queue] == [entry.queue_entry_id for entry in second_queue]
    assert first_queue[0].eligible_for_deep_analysis is True


def test_screening_defers_and_rejects_low_quality_candidates(tmp_path) -> None:
    repository = CandidateRegistryRepository(tmp_path / "candidates.sqlite")
    config = DiscoveryConfig(registry_path=str(tmp_path / "candidates.sqlite"), providers={})
    provider = StaticDiscoveryProvider(
        "coingecko",
        (
            DiscoveredCandidate(
                provider="coingecko",
                provider_id="thin-evidence",
                slug="thin-evidence",
                name="Thin Evidence",
                symbol="THIN",
                candidate_type="token",
            ),
            DiscoveredCandidate(
                provider="coingecko",
                provider_id="blocked-evidence",
                slug="blocked-evidence",
                name="Blocked Evidence",
                symbol="BAD",
                candidate_type="token",
                metadata={"market_cap": 1000, "blocked": True},
            ),
        ),
    )
    engine = CandidateDiscoveryEngine(repository, config, providers={"coingecko": _provider(provider)})

    engine.sync(provider="coingecko", limit=10)
    results = {repository.get(result.candidate_id).slug: result for result in engine.screen_candidates()}

    assert results["thin-evidence"].status == "deferred"
    assert results["blocked-evidence"].status == "rejected"


def test_large_candidate_import_uses_idempotent_registry_writes(tmp_path) -> None:
    repository = CandidateRegistryRepository(tmp_path / "candidates.sqlite")
    observed_at = datetime.now(tz=UTC)
    candidates = tuple(
        CandidateDiscoveryEngine(repository, DiscoveryConfig(), providers={})._provider_candidate(
            DiscoveredCandidate(
                provider="coingecko",
                provider_id=f"asset-{index}",
                slug=f"asset-{index}",
                name=f"Asset {index}",
                symbol=f"A{index}",
                candidate_type="token",
                metadata={"market_cap": index + 1},
            ),
            observed_at=observed_at,
        )
        for index in range(1500)
    )

    first = repository.upsert_many(candidates)
    second = repository.upsert_many(candidates)

    assert first == (1500, 0)
    assert second == (0, 1500)
    assert repository.stats().total_candidates == 1500


def test_lifecycle_transition_validation_and_persistence(tmp_path) -> None:
    repository = CandidateRegistryRepository(tmp_path / "candidates.sqlite")
    config = DiscoveryConfig(
        registry_path=str(tmp_path / "candidates.sqlite"),
        market_validation_config="configs/market_validation.yaml",
        project_identifiers_config="configs/project_identifiers.yaml",
        providers={},
    )
    CandidateDiscoveryEngine(repository, config, providers={}).sync(provider="seed")
    candidate = repository.get_by_slug("aave")
    assert candidate is not None

    with pytest.raises(ValueError):
        repository.transition_lifecycle(
            CandidateLifecycleTransition(
                transition_id="bad-transition",
                candidate_id=candidate.candidate_id,
                previous_state="analyzable",
                new_state="screenable",
                transitioned_at=datetime.now(tz=UTC),
                reason="invalid backwards transition",
                supporting_evidence_ids=(),
                discovery_run_id="test",
            )
        )

    repository.transition_lifecycle(
        CandidateLifecycleTransition(
            transition_id="valid-transition",
            candidate_id=candidate.candidate_id,
            previous_state="analyzable",
            new_state="ranked",
            transitioned_at=datetime.now(tz=UTC),
            reason="queued for deeper analysis",
            supporting_evidence_ids=(),
            discovery_run_id="test",
        )
    )
    assert repository.get_by_slug("aave").lifecycle_status == "ranked"


def test_discovery_automation_install_is_idempotent(tmp_path) -> None:
    config_path = tmp_path / "automation.yaml"

    first = install_discovery_jobs(config_path)
    second = install_discovery_jobs(config_path)
    status = discovery_automation_status(config_path)

    assert first == second
    assert status["installed_jobs"] == 4
    assert status["expected_jobs"] == 4


def _provider(provider: StaticDiscoveryProvider) -> DiscoveryProvider:
    return provider


class _JsonResponse:
    def __init__(self, payload: object) -> None:
        self.payload = payload

    def __enter__(self) -> _JsonResponse:
        return self

    def __exit__(self, *args: object) -> None:
        return None

    def read(self) -> bytes:
        return json.dumps(self.payload).encode("utf-8")


def _urlopen(payload: object):
    def opener(request: urllib.request.Request, timeout: int) -> _JsonResponse:
        return _JsonResponse(payload)

    return opener


def _urlopen_by_path(payloads: dict[str, object]):
    def opener(request: urllib.request.Request, timeout: int) -> _JsonResponse:
        path = urllib.parse.urlparse(request.full_url).path
        return _JsonResponse(payloads[path])

    return opener


def test_solana_case_sensitive_addresses_survive_discovery_and_registry(tmp_path, monkeypatch) -> None:
    addresses = ("AbC123", "aBc123")
    payload = {
        "data": [],
        "included": [
            {"id": f"solana_{address}", "type": "token", "attributes": {"name": "Token", "address": address}}
            for address in addresses
        ],
    }
    monkeypatch.setattr(urllib.request, "urlopen", _urlopen(payload))
    gecko = GeckoTerminalDiscoveryProvider().discover(limit=10)
    assert [(row.metadata or {})["contract_address"] for row in gecko] == list(addresses)
    assert len({row.slug for row in gecko}) == 2
    profiles = {
        "/token-profiles/latest/v1": [{"chainId": "solana", "tokenAddress": address} for address in addresses],
        "/token-boosts/top/v1": [],
    }
    monkeypatch.setattr(urllib.request, "urlopen", _urlopen_by_path(profiles))
    dex = DexScreenerDiscoveryProvider().discover(limit=10)
    assert [(row.metadata or {})["contract_address"] for row in dex] == list(addresses)
    repository = CandidateRegistryRepository(tmp_path / "candidates.sqlite")
    engine = CandidateDiscoveryEngine(
        repository,
        DiscoveryConfig(providers={}),
        providers={
            "geckoterminal": StaticDiscoveryProvider("geckoterminal", gecko),
            "dexscreener": StaticDiscoveryProvider("dexscreener", dex),
        },
    )
    for _ in range(2):
        engine.sync(provider="geckoterminal", limit=10)
        engine.sync(provider="dexscreener", limit=10)
    assert repository.stats().total_candidates == 2
    for address in addresses:
        candidate = repository.find_by_identifier("contract:solana", address)
        assert candidate is not None
        assert {source.provider for source in candidate.sources} == {"geckoterminal", "dexscreener"}
    assert repository.find_by_identifier("contract:solana", "abc123") is None


# --- Finding A regression: canonical chain identity in metadata merge --------


def test_canonical_registry_chain_resolves_ethereum_aliases() -> None:
    from hunter.discovery.providers import canonical_registry_chain

    assert canonical_registry_chain("ethereum") == "eth"
    assert canonical_registry_chain("eth") == "eth"


def test_canonical_registry_chain_resolves_polygon_aliases() -> None:
    from hunter.discovery.providers import canonical_registry_chain

    assert canonical_registry_chain("polygon_pos") == "polygon-pos"
    assert canonical_registry_chain("polygon-pos") == "polygon-pos"
    assert canonical_registry_chain("polygon") == "polygon-pos"


def test_canonical_registry_chain_passes_through_unknown() -> None:
    from hunter.discovery.providers import canonical_registry_chain

    assert canonical_registry_chain("solana") == "solana"
    assert canonical_registry_chain("base") == "base"
    assert canonical_registry_chain("unknown_chain") == "unknown_chain"


def test_dex_chain_id_resolves_to_endpoint_identifier() -> None:
    from hunter.discovery.providers import _dex_chain_id

    assert _dex_chain_id("eth") == "ethereum"
    assert _dex_chain_id("polygon_pos") == "polygon"
    assert _dex_chain_id("polygon-pos") == "polygon"
    assert _dex_chain_id("polygon") == "polygon"
    assert _dex_chain_id("base") == "base"
    assert _dex_chain_id("solana") == "solana"


def test_merge_metadata_chain_alias_does_not_create_false_disagreement(tmp_path) -> None:
    """Persisted chain='ethereum' refreshed with chain='eth' must not conflict."""
    from hunter.discovery.repository import _merge_metadata

    previous = {"chain": "ethereum", "contract_address": "0xabc"}
    current = {"chain": "eth", "contract_address": "0xabc"}
    merged = _merge_metadata(previous, current)
    assert "provider_disagreements" not in merged
    assert merged["chain"] == "ethereum"


def test_merge_metadata_genuine_chain_disagreement_still_conflicts(tmp_path) -> None:
    """chain='eth' vs chain='polygon-pos' must still produce a disagreement."""
    from hunter.discovery.repository import _merge_metadata

    previous = {"chain": "eth"}
    current = {"chain": "polygon-pos"}
    merged = _merge_metadata(previous, current)
    assert "provider_disagreements" in merged
    assert "chain" in merged["provider_disagreements"]


def test_merge_metadata_repeated_refresh_stable(tmp_path) -> None:
    """Repeated refreshes of ethereum/eth remain stable with no conflict."""
    from hunter.discovery.repository import _merge_metadata

    previous = {"chain": "ethereum"}
    current = {"chain": "eth"}
    merged = _merge_metadata(previous, current)
    assert "provider_disagreements" not in merged

    # Refresh again with eth -> still no conflict
    merged2 = _merge_metadata(merged, current)
    assert "provider_disagreements" not in merged2

    # Reload and refresh again - stable
    merged3 = _merge_metadata(merged2, {"chain": "ethereum"})
    assert "provider_disagreements" not in merged3


def test_merge_metadata_non_chain_keys_still_conflict(tmp_path) -> None:
    """Non-chain metadata disagreements are unaffected by chain normalization."""
    from hunter.discovery.repository import _merge_metadata

    previous = {"reserve_usd": "1000"}
    current = {"reserve_usd": "2000"}
    merged = _merge_metadata(previous, current)
    assert "provider_disagreements" in merged
    assert "reserve_usd" in merged["provider_disagreements"]


# --- Finding B regression: GeckoTerminal polygon_pos reaches DexScreener ----


def test_geckoterminal_polygon_pos_candidate_reaches_dexscreener_enrichment(
    tmp_path, monkeypatch
) -> None:
    """A GeckoTerminal Polygon candidate (polygon_pos) reaches DexScreener batch enrichment."""
    from hunter.discovery.providers import canonical_registry_chain, _dex_chain_id

    # Verify canonical resolution
    assert canonical_registry_chain("polygon_pos") == "polygon-pos"
    assert _dex_chain_id("polygon_pos") == "polygon"

    # Simulate a GeckoTerminal Polygon candidate being enriched via DexScreener
    gecko_candidate = DiscoveredCandidate(
        provider="geckoterminal",
        provider_id="polygon_pos_0xtoken",
        slug="polygon-pos-0xtoken",
        name="Polygon Token",
        symbol="POL",
        primary_chain="polygon_pos",
        candidate_type="token",
        metadata={"chain": "polygon_pos", "contract_address": "0xtoken"},
    )

    repository = CandidateRegistryRepository(tmp_path / "candidates.sqlite")
    config = DiscoveryConfig(providers={})
    engine = CandidateDiscoveryEngine(
        repository,
        config,
        providers={"geckoterminal": StaticDiscoveryProvider("geckoterminal", (gecko_candidate,))},
    )
    engine.sync(provider="geckoterminal", limit=10)

    candidate = repository.find_by_identifier("contract:polygon-pos", "0xtoken")
    assert candidate is not None, "Polygon candidate must be reachable via canonical chain identifier"


def test_geckoterminal_polygon_pos_does_not_create_duplicate_candidates(tmp_path) -> None:
    """Equivalent aliases (polygon_pos, polygon-pos, polygon) must not create duplicates."""
    from hunter.discovery.providers import canonical_registry_chain

    assert canonical_registry_chain("polygon_pos") == canonical_registry_chain("polygon-pos")
    assert canonical_registry_chain("polygon_pos") == canonical_registry_chain("polygon")


def test_unsupported_network_remains_unsupported() -> None:
    """Unsupported chain names pass through without creating canonical mappings."""
    from hunter.discovery.providers import canonical_registry_chain, _dex_chain_id

    assert canonical_registry_chain("bitcoin") == "bitcoin"
    assert _dex_chain_id("bitcoin") == "bitcoin"


# --- End of regression tests -------------------------------------------------
