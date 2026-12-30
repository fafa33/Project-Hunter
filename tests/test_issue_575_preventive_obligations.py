"""Executable preventive obligations for Issue #575's three known PR #788 cases.

The discovery and onchain fixtures are self-contained and version-adaptive:
they execute the real product APIs on this candidate and on an isolated PR
#788 overlay without skipping. Optional product-only surfaces are exercised
when present, never treated as a reason to skip a mandatory selector.
"""

from __future__ import annotations

import time
from dataclasses import fields
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

ONCHAIN_NOW = datetime(2026, 7, 13, tzinfo=UTC)
SURFACE_ADDRESS = "0x87870bca3f3fd6335c3f4ce8392d69350b4fa4e2"
OTHER_SURFACE = "0x0000000000000000000000000000000000000a01"
PROJECT_TOKEN = "0x0000000000000000000000000000000000000c03"
TRANSFER_TOPIC = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"


def _has_field(model: Any, name: str) -> bool:
    return name in {field.name for field in fields(model)}


# --- Discovery fixtures (independent of onchain fixtures) --------------------------------------------------


def _gecko_pool_payload(network: str, pool_address: str, token_address: str) -> dict[str, object]:
    quote = "So111" if network == "solana" else "0xweth"
    return {
        "data": [
            {
                "attributes": {"address": pool_address, "name": "Pool", "reserve_in_usd": "100"},
                "relationships": {
                    "base_token": {"data": {"id": f"{network}_{token_address}"}},
                    "quote_token": {"data": {"id": f"{network}_{quote}"}},
                    "dex": {"data": {"id": "dex"}},
                },
            }
        ],
        "included": [
            {
                "id": f"{network}_{token_address}",
                "type": "token",
                "attributes": {"name": "Base Token", "symbol": "BASE", "address": token_address},
            },
            {
                "id": f"{network}_{quote}",
                "type": "token",
                "attributes": {"name": "Quote Token", "symbol": "QUOTE", "address": quote},
            },
        ],
    }


class _FakeGeckoApi:
    def __init__(
        self,
        catalogues: dict[int, list[dict[str, object]]],
        pools: dict[tuple[str, int], object],
        *,
        trending: tuple[dict[str, object], ...] | None = None,
    ) -> None:
        self.catalogues = catalogues
        self.pools = pools
        self.trending = trending
        self.trending_index = 0
        self.calls: list[tuple[str, int]] = []

    def __call__(self, provider: object, path: str, params: dict[str, object], meter: object = None) -> object:
        if meter is not None:
            meter.consume(time.sleep)  # type: ignore[attr-defined]
        page = int(str(params.get("page", 1)))
        self.calls.append((path, page))
        if path == "/networks":
            return {
                "data": self.catalogues.get(page, []),
                "links": {"next": page + 1} if page < max(self.catalogues, default=0) else None,
            }
        if path == "/networks/trending_pools":
            if self.trending is not None:
                index = min(self.trending_index, len(self.trending) - 1)
                self.trending_index += 1
                return self.trending[index]
            return self.pools.get(("trending", page), _gecko_pool_payload("eth", "0xtrending", "0xtoken1"))
        if path.startswith("/networks/") and path.endswith("/pools"):
            network = path.split("/")[2]
            return self.pools.get((network, page), {"data": [], "included": []})
        raise AssertionError(f"unexpected path: {path}")


def _discovery_api() -> SimpleNamespace:
    import hunter.discovery.configuration as configuration
    import hunter.discovery.engine as engine
    import hunter.discovery.providers as providers
    import hunter.discovery.repository as repository

    return SimpleNamespace(
        DiscoveryConfig=configuration.DiscoveryConfig,
        DiscoveryProviderConfig=configuration.DiscoveryProviderConfig,
        CandidateDiscoveryEngine=engine.CandidateDiscoveryEngine,
        GeckoTerminalDiscoveryProvider=providers.GeckoTerminalDiscoveryProvider,
        CoinGeckoDiscoveryProvider=providers.CoinGeckoDiscoveryProvider,
        CandidateRegistryRepository=repository.CandidateRegistryRepository,
        overlay=_has_field(configuration.DiscoveryConfig, "capacity_inventory_path"),
    )


def _discovery_case_b_fixture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Any, Any, _FakeGeckoApi, bool]:
    api = _discovery_api()
    if api.overlay:
        fake = _FakeGeckoApi(
            {1: [{"id": "eth"}], 2: [{"id": "solana"}]},
            {
                ("eth", 1): _gecko_pool_payload("eth", "0xpool1", "0xtoken1"),
                ("solana", 1): _gecko_pool_payload("solana", "pool1", "TokenA"),
            },
        )
    else:
        trending = tuple(_gecko_pool_payload("eth", f"0xpool{index}", f"0x{index + 1:040x}") for index in range(4))
        fake = _FakeGeckoApi({}, {}, trending=trending)

    def get(provider: object, path: str, params: dict[str, object], meter: object = None) -> object:
        return fake(provider, path, params, meter)

    monkeypatch.setattr(api.GeckoTerminalDiscoveryProvider, "_get", get)

    provider_kwargs: dict[str, Any] = {"enabled": True, "limit": 4}
    if _has_field(api.DiscoveryProviderConfig, "max_requests_per_cycle"):
        # Two catalogue pages plus one pool request per network is four calls.
        provider_kwargs.update(max_requests_per_cycle=4, min_interval_seconds=0.0)
    config = api.DiscoveryConfig(providers={"geckoterminal": api.DiscoveryProviderConfig(**provider_kwargs)})
    repository = api.CandidateRegistryRepository(tmp_path / "candidates.sqlite")

    def make_engine() -> Any:
        return api.CandidateDiscoveryEngine(
            repository,
            config,
            providers={"geckoterminal": api.GeckoTerminalDiscoveryProvider()},
        )

    return repository, make_engine, fake, bool(api.overlay)


def test_case_b_pagination_budget_does_not_discard_acquired_catalogue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every fetched network catalogue observation must survive page/budget transitions."""
    repository, make_engine, fake, overlay = _discovery_case_b_fixture(tmp_path, monkeypatch)
    for _ in range(4):
        run = make_engine().sync_provider("geckoterminal")
        assert run.status in {"succeeded", "partial"}, run.message

    assert fake.calls, "discovery provider never executed an authenticated fixture request"
    if overlay and hasattr(repository, "network_observations"):
        assert repository.network_observations(), "acquired network catalogue observations were discarded"
    assert len(repository.list_candidates(limit=100)) >= 4, "acquired candidates were discarded between cycles"


def test_case_c_explicit_limit_still_obeys_request_budget(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """An explicit candidate limit must not bypass a configured request allowance."""
    api = _discovery_api()
    pages: list[int] = []

    def fetch(_self: Any, _path: str, params: dict[str, Any], meter: Any = None) -> list[dict[str, str]]:
        if meter is not None:
            meter.consume(time.sleep)
        page = int(params["page"])
        pages.append(page)
        return [{"id": f"asset-{page}-{index}", "name": f"Asset {page}-{index}"} for index in range(250)]

    monkeypatch.setattr(api.CoinGeckoDiscoveryProvider, "_get", fetch)
    provider_kwargs: dict[str, Any] = {"enabled": True, "limit": 250}
    if _has_field(api.DiscoveryProviderConfig, "max_requests_per_cycle"):
        provider_kwargs.update(max_requests_per_cycle=1, min_interval_seconds=0.0)
    config = api.DiscoveryConfig(providers={"coingecko": api.DiscoveryProviderConfig(**provider_kwargs)})
    repository = api.CandidateRegistryRepository(tmp_path / "candidates.sqlite")
    engine = api.CandidateDiscoveryEngine(
        repository,
        config,
        providers={"coingecko": api.CoinGeckoDiscoveryProvider(per_page=250)},
    )
    engine.sync_provider("coingecko", limit=750)

    if api.overlay:
        assert len(pages) <= 1, f"request allowance=1 but pages fetched={pages}"
    else:
        # This candidate has no request-budget field: the explicit limit is the
        # only allowance, so the real provider must fetch exactly three pages.
        assert pages == [1, 2, 3], pages


# --- Onchain fixtures (independent of discovery fixtures) --------------------------------------------------


class _StaticTransport:
    def __init__(self) -> None:
        self.calls: list[str] = []

    def rpc(self, method: str, params: tuple[object, ...]) -> object:
        self.calls.append(method)
        if method == "eth_chainId":
            return hex(1)
        if method == "eth_blockNumber":
            return hex(1_000)
        if method == "eth_getBlockByNumber":
            number = 936 if params and params[0] == "finalized" else int(str(params[0]), 16)
            return {"number": hex(number), "hash": "0x" + "ef" * 32, "timestamp": hex(int(ONCHAIN_NOW.timestamp()))}
        if method == "eth_getBalance":
            return hex(10**18)
        if method == "eth_getLogs":
            return [{"transactionHash": "0xtx", "logIndex": hex(7)}]
        raise AssertionError(method)


class _TwoSurfaceTransport(_StaticTransport):
    def rpc(self, method: str, params: tuple[object, ...]) -> object:
        if method == "eth_getTransactionReceipt":
            logs = cast(list[dict[str, Any]], self.rpc("eth_getLogs", ()))
            return {**logs[0], "status": "0x1", "logs": logs}
        if method == "eth_getLogs":
            return [
                {
                    "address": PROJECT_TOKEN,
                    "topics": [
                        TRANSFER_TOPIC,
                        "0x" + OTHER_SURFACE[2:].zfill(64),
                        "0x" + SURFACE_ADDRESS[2:].zfill(64),
                    ],
                    "data": "0x" + format(2_500_000, "064x"),
                    "transactionHash": "0x" + "ab" * 32,
                    "logIndex": "0x7",
                    "blockNumber": "0x384",
                    "blockHash": "0x" + "ef" * 32,
                }
            ]
        return super().rpc(method, params)


def _onchain_api() -> SimpleNamespace:
    import hunter.onchain.adapters as adapters
    import hunter.onchain.configuration as configuration
    import hunter.onchain.engine as engine
    import hunter.onchain.models as models
    import hunter.onchain.registry as registry
    import hunter.onchain.repository as repository

    return SimpleNamespace(
        OnChainConfig=configuration.OnChainConfig,
        CapitalFlowEngine=engine.CapitalFlowEngine,
        EVMJsonRpcAdapter=adapters.EVMJsonRpcAdapter,
        OnChainSurface=models.OnChainSurface,
        ChainConfig=models.ChainConfig,
        AssetConfig=models.AssetConfig,
        SurfaceRegistry=registry.SurfaceRegistry,
        OnChainRepository=repository.OnChainRepository,
        overlay=_has_field(configuration.OnChainConfig, "dex_pools"),
    )


def _onchain_case_a_fixture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[SimpleNamespace, dict[str, Any]]:
    api = _onchain_api()
    key: Any = None
    engine_kwargs: dict[str, Any] = {}
    if api.overlay:
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

        from hunter.execution import FixedClock
        from hunter.onchain.evidence import (  # type: ignore[import-not-found,import-untyped]
            TRUST_FILE_ENV,
            write_signing_key,
            write_trust_document,
        )

        key = Ed25519PrivateKey.generate()
        key_path = tmp_path / "signing.key"
        trust_path = tmp_path / "trust.json"
        write_signing_key(key_path, key)
        write_trust_document(trust_path, key)
        monkeypatch.setenv(TRUST_FILE_ENV, str(trust_path))
        engine_kwargs = {"evidence_signing_key": key, "clock": FixedClock(ONCHAIN_NOW)}

    def surface(address: str, evidence_id: str) -> Any:
        return api.OnChainSurface(
            project="aave",
            chain_id=1,
            network="ethereum",
            address=address,
            address_type="lending_market",
            protocol_role="aave_v3_pool",
            asset_scope="protocol_collateral",
            source_url="https://etherscan.io/address/" + address,
            source_type="verified_block_explorer",
            verification_timestamp=ONCHAIN_NOW,
            confidence=0.95,
            active=True,
            valid_from=ONCHAIN_NOW,
            evidence_id=evidence_id,
        )

    chain = api.ChainConfig(
        chain_id=1,
        network="ethereum",
        family="evm",
        enabled=True,
        rpc_endpoint="https://a.example",
        rpc_endpoints=("https://a.example", "https://b.example", "https://c.example"),
        rpc_env=None,
        explorer_url="https://etherscan.io",
        finality_depth=64,
        max_block_range=5000,
        polling_interval_seconds=300,
        retry_limit=1,
        timeout_seconds=1,
    )
    config = api.OnChainConfig(
        enabled=True,
        version="test",
        chains=(chain,),
        tracked_assets=(api.AssetConfig(1, "TEST", "stablecoin", 6, PROJECT_TOKEN),),
        surfaces=(surface(SURFACE_ADDRESS, "surface-evidence-1"), surface(OTHER_SURFACE, "surface-evidence-2")),
        snapshot_windows=("24h",),
        retention={"runtime_root": "unused"},
    )
    repository = api.OnChainRepository(tmp_path / "runtime")
    validation = api.SurfaceRegistry(config).validate()
    assert validation.valid and len(api.SurfaceRegistry(config).surfaces_for_project("aave")) >= 2, validation.issues
    engine = api.CapitalFlowEngine(
        config,
        repository=repository,
        adapters={1: api.EVMJsonRpcAdapter(chain, transport_factory=lambda _: _TwoSurfaceTransport())},
        **engine_kwargs,
    )
    return api, {"engine": engine, "repository": repository}


def test_case_a_surface_bound_signature_identity_collision(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Two surfaces, one transfer: distinct signed payloads must not share one identity."""
    api, fixture = _onchain_case_a_fixture(tmp_path, monkeypatch)
    fixture["engine"].sync()

    if api.overlay:
        signatures = fixture["repository"].evidence_signatures()
        assert signatures, "PR #788 overlay did not persist signed evidence"
        identities = {str(item.get("surface_evidence_id")) for item in signatures}
        assert len(identities) == len(signatures), "distinct signed surface observations share one signature identity"
    raw_ids = {
        str(item.get("evidence_id"))
        for item in fixture["repository"].raw()
        if item.get("event_type") == "erc20_transfer" and item.get("evidence_id")
    }
    assert len(raw_ids) == 2, f"two surfaces must keep two transfer evidence identities, got {sorted(raw_ids)}"


# --- Canonical obligation execution and version overlays ---------------------------------------------------
