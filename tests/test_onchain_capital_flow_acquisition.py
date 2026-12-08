from __future__ import annotations

import json
from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from hunter.automation.issue_agent_state import sign_record
from hunter.execution import Clock, FixedClock
from hunter.onchain.adapters import EVMJsonRpcAdapter, EVMProviderUnavailable
from hunter.onchain.automation import ONCHAIN_AUTOMATION_JOBS, OnChainAutomationManager
from hunter.onchain.configuration import OnChainConfig
from hunter.onchain.engine import (
    TRANSFER_TOPIC,
    CapitalFlowEngine,
    _preserved_signed_row,
    evm_log_evidence_id,
    normalize_flows,
    snapshot_from_flows,
    surface_bound_evidence_id,
)
from hunter.onchain.evidence import (
    CORROBORATION_POLICY,
    EVIDENCE_SIGNING_DOMAIN,
    TRUST_FILE_ENV,
    CapitalFlowEvidenceError,
    load_trust,
    observation_payload,
    receipt_log_digest,
    sign_observation,
    verified_capital_flow_rows,
    write_signing_key,
    write_trust_document,
)
from hunter.onchain.models import AssetConfig, ChainConfig, OnChainSurface, RawOnChainObservation
from hunter.onchain.registry import SurfaceRegistry
from hunter.onchain.repository import OnChainRepository

NOW = datetime(2026, 7, 13, tzinfo=UTC)
ACQUIRED_AT = NOW + timedelta(minutes=1)
VERIFIED_AT = NOW + timedelta(minutes=2)
SURFACE_ADDRESS = "0x87870bca3f3fd6335c3f4ce8392d69350b4fa4e2"
OTHER_SURFACE = "0x0000000000000000000000000000000000000a01"
COUNTERPARTY = "0x0000000000000000000000000000000000000b02"
PROJECT_TOKEN = "0x0000000000000000000000000000000000000c03"


class StaticTransport:
    def __init__(self, failures: int = 0) -> None:
        self.failures = failures
        self.calls: list[str] = []

    def rpc(self, method: str, params: tuple[object, ...]) -> object:
        self.calls.append(method)
        if self.failures:
            self.failures -= 1
            raise EVMProviderUnavailable("rate limited", failure_type="rate_limited")
        if method == "eth_chainId":
            return hex(1)
        if method == "eth_blockNumber":
            return hex(1_000)
        if method == "eth_getBlockByNumber":
            number = 936 if params and params[0] == "finalized" else int(str(params[0]), 16)
            return {"number": hex(number), "hash": "0x" + "ef" * 32, "timestamp": hex(int(NOW.timestamp()))}
        if method == "eth_getBalance":
            return hex(10**18)
        if method == "eth_getLogs":
            return [{"transactionHash": "0xtx", "logIndex": hex(7)}]
        raise AssertionError(method)


def transfer_log_transport_class(
    *,
    raw_amount: int = 2_500_000,
    first_endpoint_blocked: list[bool] | None = None,
) -> type[StaticTransport]:
    """Build a deterministic ERC-20 transfer transport for acquisition regressions."""

    blocked = first_endpoint_blocked

    class TransferTransport(StaticTransport):
        def __init__(self, endpoint: str = "") -> None:
            super().__init__()
            self.endpoint = endpoint

        def rpc(self, method: str, params: tuple[object, ...]) -> object:
            if blocked and blocked[0] and self.endpoint == "https://first.example":
                raise EVMProviderUnavailable("endpoint rate limited", failure_type="rate_limited")
            if method == "eth_getTransactionReceipt":
                logs = self.rpc("eth_getLogs", ())
                assert isinstance(logs, list)
                return {**logs[0], "status": "0x1", "logs": logs}
            if method == "eth_getLogs":
                return [
                    {
                        "address": PROJECT_TOKEN,
                        "topics": [
                            TRANSFER_TOPIC,
                            "0x" + COUNTERPARTY[2:].zfill(64),
                            "0x" + SURFACE_ADDRESS[2:].zfill(64),
                        ],
                        "data": "0x" + format(raw_amount, "064x"),
                        "transactionHash": "0x" + "ab" * 32,
                        "logIndex": "0x7",
                        "blockNumber": "0x384",
                        "blockHash": "0x" + "ef" * 32,
                    }
                ]
            return super().rpc(method, params)

    return TransferTransport


class SequenceClock:
    def __init__(self, *values: datetime) -> None:
        self._values = iter(values)

    def now(self) -> datetime:
        return next(self._values)


def chain(chain_id: int = 1, *, enabled: bool = True, finality_depth: int = 64, retry_limit: int = 1) -> ChainConfig:
    return ChainConfig(
        chain_id=chain_id,
        network="ethereum",
        family="evm",
        enabled=enabled,
        rpc_endpoint="https://ethereum.publicnode.com",
        rpc_endpoints=("https://ethereum.publicnode.com",),
        rpc_env=None,
        explorer_url="https://etherscan.io",
        finality_depth=finality_depth,
        max_block_range=5000,
        polling_interval_seconds=300,
        retry_limit=retry_limit,
        timeout_seconds=1,
    )


def surface(project: str = "aave", address: str = SURFACE_ADDRESS, chain_id: int = 1) -> OnChainSurface:
    return OnChainSurface(
        project=project,
        chain_id=chain_id,
        network="ethereum",
        address=address,
        address_type="lending_market",
        protocol_role="aave_v3_pool",
        asset_scope="protocol_collateral",
        source_url="https://etherscan.io/address/0x87870Bca3F3fD6335C3F4ce8392D69350B4fA4E2",
        source_type="verified_block_explorer",
        verification_timestamp=NOW,
        confidence=0.95,
        active=True,
        valid_from=NOW,
        evidence_id="surface-evidence",
    )


def config(*surfaces: OnChainSurface, chains: tuple[ChainConfig, ...] = (chain(),)) -> OnChainConfig:
    return OnChainConfig(
        enabled=True,
        version="test",
        chains=chains,
        tracked_assets=(AssetConfig(1, "ETH", "native", 18),),
        surfaces=surfaces or (surface(),),
        snapshot_windows=("24h",),
        retention={"runtime_root": "unused"},
    )


def observation(
    evidence_id: str,
    *,
    direction: str = "in",
    counterparty: str | None = COUNTERPARTY,
    event_type: str = "erc20_transfer",
    asset: str | None = "0x0000000000000000000000000000000000000d04",
    amount: Decimal = Decimal("5"),
    log_index: int = 1,
) -> RawOnChainObservation:
    return RawOnChainObservation(
        project="aave",
        chain_id=1,
        provider="fixture",
        endpoint_identity="fixture://evm",
        block_number=900,
        block_hash="0xblock",
        block_timestamp=NOW,
        observed_address=SURFACE_ADDRESS,
        acquisition_timestamp=NOW,
        finality_status="finalized",
        source_reference="https://etherscan.io/tx/0xabc",
        evidence_id=evidence_id,
        transaction_hash="0xabc",
        log_index=log_index,
        counterparty_address=counterparty,
        asset_contract=asset,
        raw_amount=str(amount),
        decimals=18,
        normalized_amount=amount,
        direction=direction,
        event_type=event_type,
    )


def signing_material(tmp_path, *, key: Ed25519PrivateKey | None = None):
    key = key or Ed25519PrivateKey.generate()
    key_path = tmp_path / "signing.key"
    trust_path = tmp_path / "trust.json"
    write_signing_key(key_path, key)
    write_trust_document(trust_path, key)
    return key, key_path, trust_path, load_trust(trust_path)


def signed_transfer(
    tmp_path,
    *,
    key: Ed25519PrivateKey | None = None,
    surface_row: OnChainSurface | None = None,
    **overrides: Any,
):
    key, key_path, trust_path, trust = signing_material(tmp_path, key=key)
    bound_surface = surface_row or surface()
    tx = "0x" + "ab" * 32
    fields: dict[str, Any] = {
        "project": "aave",
        "chain_id": 1,
        "provider": "evm-json-rpc",
        "endpoint_identity": "eth.drpc.org",
        "block_number": 900,
        "block_hash": "0x" + "ef" * 32,
        "block_timestamp": NOW - timedelta(minutes=1),
        "observed_address": SURFACE_ADDRESS,
        "acquisition_timestamp": NOW,
        "finality_status": "finalized",
        "source_reference": "https://etherscan.io/tx/" + tx,
        "evidence_id": evm_log_evidence_id(1, tx, 7),
        "transaction_hash": tx,
        "log_index": 7,
        "counterparty_address": COUNTERPARTY,
        "asset_contract": PROJECT_TOKEN,
        "asset_symbol": "TEST",
        "raw_amount": "2500000",
        "decimals": 6,
        "normalized_amount": Decimal("2.5"),
        "direction": "in",
        "event_type": "erc20_transfer",
        "log_endpoint": "https://eth.drpc.org",
        "receipt_endpoint": "https://eth.drpc.org",
        "corroborating_endpoints": ("https://rpc.flashbots.net", "https://rpc.mevblocker.io"),
        "receipt_validation_policy": CORROBORATION_POLICY,
        "receipt_verified_at": NOW,
        "log_topics": (
            TRANSFER_TOPIC,
            "0x" + COUNTERPARTY[2:].zfill(64),
            "0x" + SURFACE_ADDRESS[2:].zfill(64),
        ),
        "log_data": "0x" + format(2500000, "064x"),
    }
    fields.update(overrides)
    row = RawOnChainObservation(**fields)
    if "receipt_log_digest" not in overrides:
        row = replace(row, receipt_log_digest=receipt_log_digest(row))
    signed = sign_observation(row, bound_surface, key, verification_timestamp=NOW)
    repo = OnChainRepository(tmp_path / "runtime")
    repo.save_raw((row,))
    repo.save_evidence_signatures((signed,))
    return row, signed, config(bound_surface), repo, trust, key_path, trust_path


def store_signed_transfer(repo: OnChainRepository, row: RawOnChainObservation, key: Ed25519PrivateKey) -> None:
    repo.save_raw((row,))
    repo.save_evidence_signatures((sign_observation(row, surface(), key, verification_timestamp=NOW),))


def test_registry_validation_rejects_invalid_duplicate_and_unsupported_surfaces() -> None:
    duplicate = surface(project="copy")
    invalid = surface(project="bad", address="0xnot-valid")
    unsupported = surface(project="future", address="0x0000000000000000000000000000000000000e05", chain_id=999)

    validation = SurfaceRegistry(config(surface(), duplicate, invalid, unsupported)).validate()

    assert not validation.valid
    assert any("duplicate_address" in issue for issue in validation.issues)
    assert any("invalid_address" in issue for issue in validation.issues)
    assert any("unsupported_chain" in issue for issue in validation.issues)


def test_evm_adapter_finality_retry_logs_and_timeout_failure() -> None:
    transport = StaticTransport(failures=1)
    adapter = EVMJsonRpcAdapter(chain(finality_depth=10, retry_limit=1), transport=transport)

    assert adapter.latest_finalized_block() == 990
    assert adapter.native_balance(SURFACE_ADDRESS, 990) == 10**18
    assert (
        adapter.logs(address=SURFACE_ADDRESS, from_block=989, to_block=990, topics=("0xtopic",))[0]["logIndex"] == "0x7"
    )
    assert transport.calls.count("eth_blockNumber") == 2

    failing = EVMJsonRpcAdapter(chain(retry_limit=1), transport=StaticTransport(failures=3))
    with pytest.raises(EVMProviderUnavailable):
        failing.latest_finalized_block()


@pytest.mark.parametrize(
    "from_block,to_block,accepted",
    [
        (100, 100, True),
        (100, 199, True),
        (100, 200, False),
    ],
)
def test_evm_adapter_enforces_inclusive_block_range(from_block: int, to_block: int, accepted: bool) -> None:
    transport = StaticTransport()
    adapter = EVMJsonRpcAdapter(replace(chain(), max_block_range=100, retry_limit=0), transport=transport)

    if accepted:
        assert adapter.logs(address=SURFACE_ADDRESS, from_block=from_block, to_block=to_block, topics=("0xtopic",))
        assert transport.calls.count("eth_getLogs") == 1
    else:
        with pytest.raises(EVMProviderUnavailable, match="range exceeds configured maximum"):
            adapter.logs(address=SURFACE_ADDRESS, from_block=from_block, to_block=to_block, topics=("0xtopic",))
        assert "eth_getLogs" not in transport.calls


def test_evm_adapter_rejects_mixed_log_response() -> None:
    class MixedLogTransport(StaticTransport):
        def rpc(self, method: str, params: tuple[object, ...]) -> object:
            if method == "eth_getLogs":
                return [{"transactionHash": "0xtx", "logIndex": "0x7"}, None]
            return super().rpc(method, params)

    adapter = EVMJsonRpcAdapter(chain(retry_limit=0), transport=MixedLogTransport())
    with pytest.raises(EVMProviderUnavailable, match="invalid payload"):
        adapter.logs(address=SURFACE_ADDRESS, from_block=989, to_block=990, topics=("0xtopic",))


def test_capped_log_scan_partitions_pair_and_discards_parent_rows() -> None:
    from hunter.onchain import adapters

    scan = getattr(adapters, "scan_capped_log_ranges", None)
    assert callable(scan)
    calls: list[tuple[int, int, str]] = []

    def fetch(lo: int, hi: int, stream: str) -> list[Any]:
        calls.append((lo, hi, stream))
        return (
            [
                {
                    "blockNumber": hex(height),
                    "logIndex": "0x0",
                    "blockHash": "0x" + f"{height:064x}",
                    "transactionHash": "0x" + f"{height:064x}",
                }
                for height in range(lo, hi + 1)
            ]
            if stream == "claims"
            else []
        )

    meter = adapters.RpcAttemptMeter(5)
    result = scan(
        fetch,
        from_block=10,
        to_block=11,
        max_block_range=2,
        result_cap=2,
        streams=("claims", "transfers"),
        meter=meter,
    )
    assert [(row.from_block, row.to_block) for row in result] == [(10, 10), (11, 11)]
    assert calls == [
        (10, 11, "claims"),
        (10, 10, "claims"),
        (10, 10, "transfers"),
        (11, 11, "claims"),
        (11, 11, "transfers"),
    ]
    assert meter.used == 5


@pytest.mark.parametrize("reason", ["single_block_cap", "budget", "duplicate", "wrong_range", "malformed"])
def test_capped_log_scan_never_reports_incomplete_window_as_scanned(reason: str) -> None:
    from hunter.onchain import adapters

    scan = getattr(adapters, "scan_capped_log_ranges", None)
    assert callable(scan)
    meter = adapters.RpcAttemptMeter(1 if reason == "budget" else 4)
    row = {
        "blockNumber": "0x2" if reason == "wrong_range" else "0x1",
        "logIndex": "0x0",
        "blockHash": "0x" + "01" * 32,
        "transactionHash": "0x" + "02" * 32,
    }

    def fetch(lo: int, hi: int, stream: str) -> list[Any]:
        if reason == "single_block_cap":
            return [row, row, row]
        if reason == "duplicate":
            return [row, row]
        if reason == "malformed":
            return [row, None]
        return [row]

    with pytest.raises(adapters.EVMProviderUnavailable):
        scan(
            fetch,
            from_block=1,
            to_block=1,
            max_block_range=3,
            result_cap=3,
            streams=("claims", "transfers"),
            meter=meter,
        )
    assert meter.used == 1


def test_capped_log_scan_stops_on_provider_restrictions() -> None:
    from hunter.onchain.adapters import RpcAttemptMeter, scan_capped_log_ranges

    meter = RpcAttemptMeter(80)

    def throttled(lo: int, hi: int, stream: str) -> list[Any]:
        raise EVMProviderUnavailable("retry later", failure_type="rate_limited")

    with pytest.raises(EVMProviderUnavailable, match="retry later"):
        scan_capped_log_ranges(
            throttled,
            from_block=1,
            to_block=50,
            max_block_range=10,
            result_cap=1_000,
            streams=("claims", "transfers"),
            meter=meter,
        )
    assert meter.used == 1


def test_capped_log_scan_rejects_conflicting_block_identity_across_filters() -> None:
    from hunter.onchain.adapters import RpcAttemptMeter, scan_capped_log_ranges

    def mixed_chain_view(lo: int, hi: int, stream: str) -> list[Any]:
        byte = "ab" if stream == "claims" else "ef"
        return [
            {
                "blockNumber": "0x1",
                "logIndex": "0x0" if stream == "claims" else "0x1",
                "blockHash": "0x" + byte * 32,
                "transactionHash": "0x" + "01" * 32,
            }
        ]

    with pytest.raises(EVMProviderUnavailable, match="conflicting block hash"):
        scan_capped_log_ranges(
            mixed_chain_view,
            from_block=1,
            to_block=1,
            max_block_range=10,
            result_cap=1_000,
            streams=("claims", "transfers"),
            meter=RpcAttemptMeter(80),
        )


def test_repository_compacts_repeated_sync_data_by_deterministic_identity(tmp_path) -> None:
    repo = OnChainRepository(tmp_path)
    raw = observation(evm_log_evidence_id(1, "0xABC", 7), log_index=7)

    repo.save_raw((raw,))
    repo.save_raw((raw,))

    assert len(repo.raw()) == 1
    assert repo.raw()[0]["evidence_id"] == evm_log_evidence_id(1, "0xabc", 7)


def test_capital_flow_normalization_preserves_economic_exclusions() -> None:
    surfaces = (
        surface(),
        surface(address=OTHER_SURFACE),
    )
    flows = normalize_flows(
        (
            observation("external-in", direction="in"),
            observation("internal", counterparty=OTHER_SURFACE),
            observation(
                "mint", direction="in", counterparty="0x0000000000000000000000000000000000000000", asset=PROJECT_TOKEN
            ),
            observation(
                "burn", direction="out", counterparty="0x0000000000000000000000000000000000000000", asset=PROJECT_TOKEN
            ),
            observation("unknown", event_type="native_balance", asset=None),
        ),
        surfaces,
        project_token_contracts=(PROJECT_TOKEN,),
    )

    categories = [flow.category for flow in flows]
    assert categories == ["external_inflow", "internal_transfer", "token_mint", "token_burn", "unknown_flow"]
    snapshot = snapshot_from_flows(surfaces[0], "24h", 800, 900, flows, (), NOW)
    assert snapshot.net_external_flow == Decimal("5")
    assert snapshot.native_token_movement == Decimal("10")
    assert "point_in_time_price" in snapshot.unavailable_fields
    assert all(flow.usd_value is None and flow.usd_valuation_status == "unavailable" for flow in flows)


def test_provider_unavailable_and_unsupported_chain_are_explicit_and_persisted(tmp_path) -> None:
    unsupported_surface = surface(
        project="unsupported", address="0x0000000000000000000000000000000000000e05", chain_id=999
    )
    repo = OnChainRepository(tmp_path)

    snapshots = CapitalFlowEngine(config(unsupported_surface), repository=repo, adapters={}).sync()

    assert snapshots[0].status == "unsupported_chain"
    assert repo.snapshots()[0]["status"] == "unsupported_chain"

    unavailable = EVMJsonRpcAdapter(chain(retry_limit=0), transport=StaticTransport(failures=99))
    repo = OnChainRepository(tmp_path / "unavailable")
    snapshots = CapitalFlowEngine(config(surface()), repository=repo, adapters={1: unavailable}).sync()

    assert snapshots[0].status == "provider_unavailable"
    assert repo.snapshots()[0]["unavailable_fields"] == ["live_provider"]


def test_successful_sync_is_idempotent_uses_finalized_block_and_links_evidence(tmp_path) -> None:
    repo = OnChainRepository(tmp_path)
    adapter = EVMJsonRpcAdapter(chain(finality_depth=64), transport=StaticTransport())
    engine = CapitalFlowEngine(config(surface()), repository=repo, adapters={1: adapter})

    first = engine.sync()
    second = engine.sync()

    assert first[0].status == "partial"
    assert "aggregate_economic_flow" in first[0].unavailable_fields
    assert first[0].end_block == 936
    assert len(repo.raw()) == 1
    assert len(repo.flows()) == 1
    assert len(repo.snapshots()) == 1
    assert second[0].evidence_ids == first[0].evidence_ids


@pytest.mark.parametrize(
    "finalized_block,expected_start",
    [
        (0, 0),
        (99, 0),
        (100, 1),
    ],
)
def test_engine_constructs_inclusive_max_block_window(tmp_path, finalized_block: int, expected_start: int) -> None:
    class WindowTransport(StaticTransport):
        def __init__(self) -> None:
            super().__init__()
            self.windows: list[tuple[int, int]] = []

        def rpc(self, method: str, params: tuple[object, ...]) -> object:
            if method == "eth_getBlockByNumber" and params and params[0] == "finalized":
                return {
                    "number": hex(finalized_block),
                    "hash": "0x" + "ef" * 32,
                    "timestamp": hex(int(NOW.timestamp())),
                }
            if method == "eth_getLogs":
                request = params[0]
                assert isinstance(request, dict)
                self.windows.append((int(str(request["fromBlock"]), 16), int(str(request["toBlock"]), 16)))
                return []
            return super().rpc(method, params)

    transport = WindowTransport()
    bounded_chain = replace(chain(), max_block_range=100, retry_limit=0)
    bounded_config = replace(
        config(surface(), chains=(bounded_chain,)),
        tracked_assets=(AssetConfig(1, "TEST", "stablecoin", 6, PROJECT_TOKEN),),
    )
    repo = OnChainRepository(tmp_path)
    engine = CapitalFlowEngine(
        bounded_config,
        repository=repo,
        evidence_signing_key=Ed25519PrivateKey.generate(),
        adapters={1: EVMJsonRpcAdapter(bounded_chain, transport=transport)},
    )

    snapshot = engine.sync()[0]

    assert snapshot.end_block == finalized_block
    assert snapshot.start_block == expected_start
    assert finalized_block - expected_start + 1 <= 100
    assert transport.windows == [(expected_start, finalized_block), (expected_start, finalized_block)]


def test_engine_only_accepts_finalized_explicit_end_block(tmp_path) -> None:
    class FinalityTransport(StaticTransport):
        def rpc(self, method: str, params: tuple[object, ...]) -> object:
            if method == "eth_getBlockByNumber" and params and params[0] == "finalized":
                return {
                    "number": hex(150),
                    "hash": "0x" + "ef" * 32,
                    "timestamp": hex(int(NOW.timestamp())),
                }
            return super().rpc(method, params)

    bounded_chain = replace(chain(), max_block_range=100, retry_limit=0)
    engine = CapitalFlowEngine(
        replace(config(), chains=(bounded_chain,)),
        repository=OnChainRepository(tmp_path),
        evidence_signing_key=Ed25519PrivateKey.generate(),
        adapters={1: EVMJsonRpcAdapter(bounded_chain, transport=FinalityTransport())},
    )

    accepted = engine.sync(end_block=100)[0]
    rejected = engine.sync(end_block=151)[0]

    assert accepted.end_block == 100
    assert accepted.start_block == 1
    assert rejected.status == "provider_unavailable"


def test_provider_pool_failover_cooldown_wrong_chain_and_status_persistence(tmp_path) -> None:
    class PoolTransport:
        def __init__(self, endpoint: str) -> None:
            self.endpoint = endpoint

        def rpc(self, method: str, params: tuple[object, ...]) -> object:
            if "forbidden" in self.endpoint:
                raise EVMProviderUnavailable("HTTP Error 403: Forbidden", failure_type="forbidden")
            if method == "eth_chainId":
                return hex(999) if "wrong" in self.endpoint else hex(1)
            if method == "eth_blockNumber":
                return hex(1000)
            if method == "eth_getBlockByNumber":
                number = 936 if params and params[0] == "finalized" else int(str(params[0]), 16)
                return {"number": hex(number), "hash": "0x" + "ef" * 32, "timestamp": hex(int(NOW.timestamp()))}
            if method == "eth_getBalance":
                return hex(1)
            if method == "eth_getLogs":
                return []
            raise AssertionError(method)

    pooled = chain()
    object.__setattr__(
        pooled,
        "rpc_endpoints",
        ("https://forbidden.example", "https://wrong.example", "https://healthy.example"),
    )
    adapter = EVMJsonRpcAdapter(pooled, transport_factory=PoolTransport)
    repo = OnChainRepository(tmp_path)
    engine = CapitalFlowEngine(config(surface(), chains=(pooled,)), repository=repo, adapters={1: adapter})

    states = engine.check_providers()
    snapshot = engine.sync()[0]

    assert [state.status for state in states] == ["forbidden", "wrong_chain", "healthy"]
    assert snapshot.status == "partial"
    assert repo.provider_states()[0]["status"] == "forbidden"
    assert repo.checkpoints()[0]["block_number"] == 936


def test_onchain_automation_install_is_idempotent_and_runtime_only(tmp_path) -> None:
    repo = OnChainRepository(tmp_path)
    manager = OnChainAutomationManager(config(surface()), repository=repo)

    first = manager.install()
    second = manager.install()
    manager.set_enabled(False)
    status = manager.status()

    assert first.created == len(ONCHAIN_AUTOMATION_JOBS)
    assert second.created == 0
    assert len(status) == len(ONCHAIN_AUTOMATION_JOBS)
    assert all(row["enabled"] is False for row in status)
    assert (tmp_path / "automation.yaml").exists()


def test_tracked_transfer_acquisition_retains_real_log_and_deduplicates(tmp_path, monkeypatch) -> None:
    key, _key_path, trust_path, trust = signing_material(tmp_path)
    monkeypatch.setenv(TRUST_FILE_ENV, str(trust_path))
    TransferTransport = transfer_log_transport_class()

    cfg = replace(config(), tracked_assets=(AssetConfig(1, "TEST", "stablecoin", 6, PROJECT_TOKEN),))
    repo = OnChainRepository(tmp_path / "runtime")
    engine = CapitalFlowEngine(
        cfg,
        repository=repo,
        evidence_signing_key=key,
        clock=FixedClock(NOW),
        adapters={
            1: EVMJsonRpcAdapter(
                replace(
                    chain(),
                    rpc_endpoints=("https://first.example", "https://second.example", "https://third.example"),
                ),
                transport_factory=lambda _: TransferTransport(),
            )
        },
    )
    snapshot = engine.sync()[0]
    engine.sync()
    transfers = [row for row in repo.raw() if row["event_type"] == "erc20_transfer"]
    signatures = repo.evidence_signatures()
    assert len(transfers) == 1
    assert len(signatures) == 1
    assert Decimal(transfers[0]["normalized_amount"]) == Decimal("2.5")
    assert transfers[0]["block_number"] == 900
    assert transfers[0]["direction"] == "in"
    assert transfers[0]["log_endpoint"] == "first.example"
    assert transfers[0]["receipt_endpoint"] == "first.example"
    assert transfers[0]["corroborating_endpoints"] == ["second.example", "third.example"]
    assert transfers[0]["receipt_validation_policy"] == CORROBORATION_POLICY
    assert transfers[0]["receipt_verified_at"]
    assert transfers[0]["receipt_log_digest"]
    assert verified_capital_flow_rows("aave", repo.raw(), config=cfg, repository=repo, trust=trust, as_of=NOW)
    assert snapshot.status == "partial"
    assert "aggregate_economic_flow" in snapshot.unavailable_fields
    assert any(row["category"] == "external_inflow" for row in repo.flows())


def test_two_surfaces_of_one_transfer_keep_distinct_signed_evidence(tmp_path, monkeypatch) -> None:
    key, _key_path, trust_path, trust = signing_material(tmp_path)
    monkeypatch.setenv(TRUST_FILE_ENV, str(trust_path))

    TransferTransport = transfer_log_transport_class()

    first_surface = replace(surface(), evidence_id="surface-a")
    second_surface = replace(surface(address=COUNTERPARTY), evidence_id="surface-b")
    cfg = replace(
        config(first_surface, second_surface),
        tracked_assets=(AssetConfig(1, "TEST", "stablecoin", 6, PROJECT_TOKEN),),
    )
    repo = OnChainRepository(tmp_path / "runtime")
    engine = CapitalFlowEngine(
        cfg,
        repository=repo,
        evidence_signing_key=key,
        clock=FixedClock(NOW),
        adapters={
            1: EVMJsonRpcAdapter(
                replace(
                    chain(),
                    rpc_endpoints=("https://first.example", "https://second.example", "https://third.example"),
                ),
                transport_factory=lambda _: TransferTransport(),
            )
        },
    )

    snapshots = engine.sync()

    transfers = [row for row in repo.raw() if row["event_type"] == "erc20_transfer"]
    signatures = repo.evidence_signatures()
    assert len(snapshots) == 2
    assert len(transfers) == 2
    assert len(signatures) == 2
    assert {row["observed_address"].lower() for row in transfers} == {SURFACE_ADDRESS, COUNTERPARTY}
    assert len({row["evidence_id"] for row in transfers}) == 2
    assert len({row["evidence_id"] for row in signatures}) == 2
    assert {row["surface_evidence_id"] for row in signatures} == {"surface-a", "surface-b"}
    assert not any(row["category"] in {"external_inflow", "external_outflow"} for row in repo.flows())
    accepted = verified_capital_flow_rows("aave", repo.raw(), config=cfg, repository=repo, trust=trust, as_of=NOW)
    assert len(accepted) == 1, "one transfer must not be double-counted across surface observations"
    assert {row.evidence_id for row in accepted} <= {row["evidence_id"] for row in transfers}


def test_native_balance_measurements_keep_distinct_identity_across_surfaces_and_blocks(tmp_path) -> None:
    """Unsigned balance measurements still need a stable, unique acquisition identity."""

    class BlockTransport(StaticTransport):
        def __init__(self, finalized: int) -> None:
            super().__init__()
            self.finalized = finalized

        def rpc(self, method: str, params: tuple[object, ...]) -> object:
            if method == "eth_getBlockByNumber" and params and params[0] == "finalized":
                return {
                    "number": hex(self.finalized),
                    "hash": "0x" + "ef" * 32,
                    "timestamp": hex(int(NOW.timestamp())),
                }
            if method == "eth_getBlockByNumber" and params:
                number = int(str(params[0]), 16)
                return {
                    "number": hex(number),
                    "hash": "0x" + "ef" * 32,
                    "timestamp": hex(int(NOW.timestamp())),
                }
            return super().rpc(method, params)

    first_surface = replace(surface(), evidence_id="surface-a")
    second_surface = replace(surface(address=COUNTERPARTY), evidence_id="surface-b")
    cfg = config(first_surface, second_surface)
    repo = OnChainRepository(tmp_path / "runtime")

    for finalized in (990, 991):
        transport = BlockTransport(finalized)
        CapitalFlowEngine(
            cfg,
            repository=repo,
            adapters={1: EVMJsonRpcAdapter(replace(chain(), max_block_range=100, retry_limit=0), transport=transport)},
        ).sync()

    native = [row for row in repo.raw() if row["event_type"] == "native_balance"]
    flows = tuple(repo.flows())
    assert len(native) == 4, "two surfaces over two finalized blocks must retain four measurements"
    assert len({row["evidence_id"] for row in native}) == 4
    assert len({tuple(row["raw_evidence_ids"]) for row in flows}) == 4
    assert all(row["raw_evidence_ids"] for row in flows)


def test_legacy_canonical_evidence_is_superseded_by_surface_bound_observation(tmp_path, monkeypatch) -> None:
    """An upgraded runtime must not count one transfer twice across both ID formats."""
    key, _key_path, trust_path, trust = signing_material(tmp_path)
    monkeypatch.setenv(TRUST_FILE_ENV, str(trust_path))
    canonical, canonical_signature, cfg, repo, trust, _, _ = signed_transfer(tmp_path, key=key)

    bound_surface = replace(surface(address=COUNTERPARTY), evidence_id="surface-b")
    bound_id = surface_bound_evidence_id(canonical.evidence_id, bound_surface)
    bound = replace(
        canonical,
        evidence_id=bound_id,
        observed_address=bound_surface.address.lower(),
        counterparty_address=SURFACE_ADDRESS,
        direction="out",
        log_topics=(
            TRANSFER_TOPIC,
            "0x" + COUNTERPARTY[2:].zfill(64),
            "0x" + SURFACE_ADDRESS[2:].zfill(64),
        ),
    )
    bound = replace(bound, receipt_log_digest=receipt_log_digest(bound))
    bound_signature = sign_observation(bound, bound_surface, key, verification_timestamp=NOW)
    upgraded_cfg = replace(cfg, surfaces=(surface(), bound_surface))
    repo.save_raw((bound,))
    repo.save_evidence_signatures((bound_signature,))

    accepted = verified_capital_flow_rows(
        "aave", (canonical, bound), config=upgraded_cfg, repository=repo, trust=trust, as_of=NOW
    )

    assert len(accepted) == 1
    assert accepted[0].evidence_id == bound_id
    assert len(repo.raw()) >= 2
    assert len(repo.evidence_signatures()) >= 2


def test_engine_records_distinct_acquisition_and_verification_timestamps(tmp_path, monkeypatch) -> None:
    key, _key_path, trust_path, trust = signing_material(tmp_path)
    monkeypatch.setenv(TRUST_FILE_ENV, str(trust_path))
    TransferTransport = transfer_log_transport_class()

    cfg = replace(config(), tracked_assets=(AssetConfig(1, "TEST", "stablecoin", 6, PROJECT_TOKEN),))
    repo = OnChainRepository(tmp_path / "runtime")
    clock: Clock = SequenceClock(ACQUIRED_AT, ACQUIRED_AT, VERIFIED_AT, ACQUIRED_AT)
    engine = CapitalFlowEngine(
        cfg,
        repository=repo,
        evidence_signing_key=key,
        clock=clock,
        adapters={
            1: EVMJsonRpcAdapter(
                replace(
                    chain(),
                    rpc_endpoints=("https://first.example", "https://second.example", "https://third.example"),
                ),
                transport_factory=lambda _: TransferTransport(),
            )
        },
    )

    engine.sync()

    transfer = next(row for row in repo.raw() if row["event_type"] == "erc20_transfer")
    assert transfer["block_timestamp"].startswith(NOW.isoformat())
    assert transfer["acquisition_timestamp"].startswith(ACQUIRED_AT.isoformat())
    assert transfer["receipt_verified_at"].startswith(VERIFIED_AT.isoformat())
    accepted = verified_capital_flow_rows(
        "aave", repo.raw(), config=cfg, repository=repo, trust=trust, as_of=VERIFIED_AT + timedelta(minutes=1)
    )
    assert [row.evidence_id for row in accepted] == [transfer["evidence_id"]]


@pytest.mark.parametrize(
    "override",
    [
        {"removed": True},
        {"blockNumber": "0x999"},
        {"blockHash": "wrong"},
        {"data": "0x" + "g" * 64},
        {"transactionHash": "0x" + "g" * 64},
        {"address": OTHER_SURFACE},
        {"topics": []},
        {},
    ],
)
def test_hostile_transfer_rejected(tmp_path, override) -> None:
    key, _key_path, _trust_path, _trust = signing_material(tmp_path)

    class HostileTransport(StaticTransport):
        def rpc(self, method: str, params: tuple[object, ...]) -> object:
            if method == "eth_getTransactionReceipt":
                logs = self.rpc("eth_getLogs", ())
                assert isinstance(logs, list)
                return {"status": "0x1", "logs": logs}
            if method == "eth_getLogs":
                return [
                    dict(
                        {
                            "address": PROJECT_TOKEN,
                            "topics": [
                                TRANSFER_TOPIC,
                                "0x" + COUNTERPARTY[2:].zfill(64),
                                "0x" + SURFACE_ADDRESS[2:].zfill(64),
                            ],
                            "data": "0x" + format(1000000, "064x"),
                            "transactionHash": "0x" + "ab" * 32,
                            "logIndex": "0x1",
                            "blockNumber": "0x384",
                            "blockHash": "0x" + "ef" * 32,
                        },
                        **override,
                    )
                ]
            return super().rpc(method, params)

    cfg = replace(config(), tracked_assets=(AssetConfig(1, "TEST", "stablecoin", 6, PROJECT_TOKEN),))
    repo = OnChainRepository(tmp_path / "runtime")
    result = CapitalFlowEngine(
        cfg,
        repository=repo,
        evidence_signing_key=key,
        adapters={1: EVMJsonRpcAdapter(chain(), transport=HostileTransport())},
    ).sync()[0]
    assert not any(row["event_type"] == "erc20_transfer" for row in repo.raw())
    assert not repo.evidence_signatures()
    assert result.status == "partial"
    assert "aggregate_economic_flow" in result.unavailable_fields


def test_hostile_whale_context_never_becomes_buy_signal(tmp_path) -> None:
    from hunter.execution import FixedClock
    from hunter.intelligence.engines.whale import WhaleIntelligenceEngine
    from hunter.intelligence.engines.whale.configuration import WhaleEngineConfiguration
    from hunter.plugins.contracts import PipelineContext

    key, _key_path, _trust_path, trust = signing_material(tmp_path)
    valid, _signed, cfg, repo, _same_trust, _, _ = signed_transfer(tmp_path, key=key)
    hostile = (
        valid,
        replace(valid, evidence_id="stale", block_timestamp=NOW - timedelta(days=2)),
        replace(valid, evidence_id="future", block_timestamp=NOW + timedelta(days=1)),
        replace(valid, evidence_id="unfinalized", finality_status="pending"),
        replace(valid, evidence_id="nan", normalized_amount=Decimal("NaN")),
        replace(valid, evidence_id="forged", transaction_hash="fake"),
    )
    for row in hostile:
        store_signed_transfer(repo, row, key)
    context = PipelineContext(values={"whale_events": (), "capital_flow_observations": hostile}, clock=FixedClock(NOW))
    engine = WhaleIntelligenceEngine(
        configuration=WhaleEngineConfiguration(project="aave"),
        capital_flow_trust=trust,
        onchain_config=cfg,
        onchain_repository=repo,
    )
    result = engine.generate_intelligence(context, engine.analyze(context, engine.collect(context)))
    assert not result.signals
    assert [item.id for item in result.evidence] == [f"capital-context-{valid.evidence_id}"]


@pytest.mark.parametrize(
    "mode,expected",
    [
        ("agree", True),
        ("mismatch", False),
        ("offline", False),
        ("wrong_chain", False),
        ("same_host", False),
        ("single", False),
        ("header_wrong_height", False),
        ("header_missing_height", False),
        ("duplicate_receipt_log", False),
        ("conflicting_receipt_log", False),
    ],
)
def test_hostile_rpc_corroboration(tmp_path, mode, expected) -> None:
    key, _key_path, _trust_path, _trust = signing_material(tmp_path)
    log = {
        "address": PROJECT_TOKEN,
        "topics": [TRANSFER_TOPIC, "0x" + COUNTERPARTY[2:].zfill(64), "0x" + SURFACE_ADDRESS[2:].zfill(64)],
        "data": "0x" + format(1000000, "064x"),
        "transactionHash": "0x" + "ab" * 32,
        "logIndex": "0x1",
        "blockNumber": "0x384",
        "blockHash": "0x" + "ef" * 32,
    }

    class Transport(StaticTransport):
        def __init__(self, endpoint):
            super().__init__()
            self.secondary = "second" in endpoint

        def rpc(self, method, params):
            if self.secondary and mode == "offline":
                raise EVMProviderUnavailable("offline")
            if self.secondary and mode == "wrong_chain" and method == "eth_chainId":
                return "0x2"
            if method == "eth_getLogs":
                return [log]
            if method == "eth_getTransactionReceipt":
                entry = {**log, "data": "0x" + "0" * 64} if self.secondary and mode == "mismatch" else log
                entries = [entry]
                if mode == "duplicate_receipt_log":
                    entries.append(entry.copy())
                if mode == "conflicting_receipt_log":
                    entries.append({**entry, "data": "0x" + "0" * 64})
                return {**log, "status": "0x1", "logs": entries}
            if method == "eth_getBlockByNumber" and params[0] == "0x384":
                if mode == "header_wrong_height":
                    return {"number": "0x385", "hash": log["blockHash"], "timestamp": hex(int(NOW.timestamp()))}
                if mode == "header_missing_height":
                    return {"hash": log["blockHash"], "timestamp": hex(int(NOW.timestamp()))}
            return super().rpc(method, params)

    endpoints = ("https://first.example", "https://second.example", "https://third.example")
    if mode == "same_host":
        endpoints = ("https://first.example", "https://first.example/second")
    if mode == "single":
        endpoints = ("https://first.example",)
    cfg = replace(config(), tracked_assets=(AssetConfig(1, "TEST", "stablecoin", 6, PROJECT_TOKEN),))
    repo = OnChainRepository(tmp_path / "runtime")
    adapter = EVMJsonRpcAdapter(replace(chain(), rpc_endpoints=endpoints, retry_limit=0), transport_factory=Transport)
    CapitalFlowEngine(cfg, repository=repo, evidence_signing_key=key, adapters={1: adapter}).sync()
    assert any(row["event_type"] == "erc20_transfer" for row in repo.raw()) is expected


@pytest.mark.parametrize(
    "case",
    [
        "valid",
        "missing_signature",
        "untrusted_signer",
        "wrong_domain",
        "tampered_signature",
        "wrong_schema",
        "wrong_project",
        "wrong_chain",
        "wrong_surface",
        "wrong_evidence_id",
        "stale",
        "future",
        "unfinalized",
        "non_transfer",
        "invalid_topics",
        "invalid_data",
        "forged_digest",
        "single_corroboration",
        "same_host_corroboration",
        "conflicting_signature",
        "tampered_row",
        "tampered_acquisition_timestamp",
        "tampered_verification_timestamp",
        "post_cutoff_provenance",
    ],
)
def test_capital_flow_evidence_hostile_cases(tmp_path, case) -> None:
    key, _key_path, trust_path, trust = signing_material(tmp_path)
    base, base_signature, cfg, _repo, _trust, _, _ = signed_transfer(tmp_path, key=key)
    row = base
    signature = base_signature
    signatures: tuple[dict[str, Any], ...] = (signature,)
    conflicting = False

    if case == "missing_signature":
        signatures = ()
    elif case == "untrusted_signer":
        signature = sign_observation(row, surface(), Ed25519PrivateKey.generate(), verification_timestamp=NOW)
        signatures = (signature,)
    elif case == "wrong_domain":
        signature = {**signature, "signature": {**signature["signature"], "domain": "other-domain"}}
        signatures = (signature,)
    elif case == "tampered_signature":
        signature = {**signature, "signature": {**signature["signature"], "value": "00" * 64}}
        signatures = (signature,)
    elif case == "wrong_schema":
        payload = observation_payload(row, surface(), NOW)
        payload["schema_version"] = "wrong-schema"
        signed = sign_record(payload, key, domain=EVIDENCE_SIGNING_DOMAIN)
        signature = {**signature, "signature": signed["signature"]}
        signatures = (signature,)
    elif case == "wrong_project":
        row = replace(base, project="other")
        signature = sign_observation(row, surface(), key, verification_timestamp=NOW)
        signatures = (signature,)
    elif case == "wrong_chain":
        row = replace(base, chain_id=2)
        signature = sign_observation(row, surface(), key, verification_timestamp=NOW)
        signatures = (signature,)
    elif case == "wrong_surface":
        row = replace(base, observed_address=OTHER_SURFACE)
        signature = sign_observation(row, surface(), key, verification_timestamp=NOW)
        signatures = (signature,)
    elif case == "wrong_evidence_id":
        row = replace(base, evidence_id="forged-id")
        signature = sign_observation(row, surface(), key, verification_timestamp=NOW)
        signatures = (signature,)
    elif case == "stale":
        row = replace(base, block_timestamp=NOW - timedelta(days=2))
        signature = sign_observation(row, surface(), key, verification_timestamp=NOW)
        signatures = (signature,)
    elif case == "future":
        row = replace(base, block_timestamp=NOW + timedelta(days=1))
        signature = sign_observation(row, surface(), key, verification_timestamp=NOW)
        signatures = (signature,)
    elif case == "unfinalized":
        row = replace(base, finality_status="pending")
        signature = sign_observation(row, surface(), key, verification_timestamp=NOW)
        signatures = (signature,)
    elif case == "non_transfer":
        row = replace(base, event_type="native_balance")
        signature = sign_observation(row, surface(), key, verification_timestamp=NOW)
        signatures = (signature,)
    elif case == "invalid_topics":
        row = replace(base, log_topics=(TRANSFER_TOPIC, "0x" + "11" * 32, "0x" + "22" * 32))
        row = replace(row, receipt_log_digest=receipt_log_digest(row))
        signature = sign_observation(row, surface(), key, verification_timestamp=NOW)
        signatures = (signature,)
    elif case == "invalid_data":
        row = replace(base, log_data="0x" + "00" * 32)
        row = replace(row, receipt_log_digest=receipt_log_digest(row))
        signature = sign_observation(row, surface(), key, verification_timestamp=NOW)
        signatures = (signature,)
    elif case == "forged_digest":
        row = replace(base, receipt_log_digest="0x" + "00" * 32)
        signature = sign_observation(row, surface(), key, verification_timestamp=NOW)
        signatures = (signature,)
    elif case == "single_corroboration":
        row = replace(base, corroborating_endpoints=("https://rpc.flashbots.net",))
        signature = sign_observation(row, surface(), key, verification_timestamp=NOW)
        signatures = (signature,)
    elif case == "same_host_corroboration":
        row = replace(base, corroborating_endpoints=("https://eth.drpc.org/alternate",))
        signature = sign_observation(row, surface(), key, verification_timestamp=NOW)
        signatures = (signature,)
    elif case == "conflicting_signature":
        conflicting = True
    elif case == "tampered_row":
        row = replace(base, raw_amount="9999999")
        signatures = (signature,)
    elif case == "tampered_acquisition_timestamp":
        row = replace(base, acquisition_timestamp=NOW + timedelta(minutes=1))
        signatures = (signature,)
    elif case == "tampered_verification_timestamp":
        row = replace(base, receipt_verified_at=NOW + timedelta(minutes=1))
        signatures = (signature,)
    elif case == "post_cutoff_provenance":
        late = NOW + timedelta(minutes=4)
        row = replace(base, acquisition_timestamp=late, receipt_verified_at=late)
        signature = sign_observation(row, surface(), key, verification_timestamp=late)
        signatures = (signature,)

    repo = OnChainRepository(tmp_path / "verification")
    repo.save_raw((row,))
    if conflicting:
        repo.save_evidence_signatures((base_signature,))
        alternate = sign_observation(base, surface(), Ed25519PrivateKey.generate(), verification_timestamp=NOW)
        path = tmp_path / "verification" / "evidence_signatures.jsonl"
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(alternate, sort_keys=True, default=str) + "\n")
    else:
        repo.save_evidence_signatures(signatures)

    accepted = verified_capital_flow_rows("aave", (row,), config=cfg, repository=repo, trust=trust, as_of=NOW)
    assert bool(accepted) is (case == "valid")


def test_capital_flow_evidence_preserves_high_precision_zero_decimal_amount(tmp_path) -> None:
    raw_amount = "1234567890123456789012345678901234567890"
    row, _signed, cfg, repo, trust, _, _ = signed_transfer(
        tmp_path,
        raw_amount=raw_amount,
        decimals=0,
        normalized_amount=Decimal(raw_amount),
        log_data="0x" + format(int(raw_amount), "064x"),
    )

    accepted = verified_capital_flow_rows("aave", (row,), config=cfg, repository=repo, trust=trust, as_of=NOW)

    assert [item.evidence_id for item in accepted] == [row.evidence_id]


@pytest.mark.parametrize("failover", [False, True])
def test_repeated_sync_preserves_immutable_signed_pair_with_advancing_clock(
    tmp_path, monkeypatch, failover: bool
) -> None:
    key, _key_path, trust_path, trust = signing_material(tmp_path)
    monkeypatch.setenv(TRUST_FILE_ENV, str(trust_path))
    first_endpoint_blocked = [False]

    TransferTransport = transfer_log_transport_class(first_endpoint_blocked=first_endpoint_blocked)

    later_acquired = ACQUIRED_AT + timedelta(minutes=10)
    later_verified = VERIFIED_AT + timedelta(minutes=10)
    cfg = replace(config(), tracked_assets=(AssetConfig(1, "TEST", "stablecoin", 6, PROJECT_TOKEN),))
    repo = OnChainRepository(tmp_path / "runtime")
    engine = CapitalFlowEngine(
        cfg,
        repository=repo,
        evidence_signing_key=key,
        clock=SequenceClock(
            ACQUIRED_AT,
            ACQUIRED_AT,
            VERIFIED_AT,
            ACQUIRED_AT,
            later_acquired,
            later_acquired,
            later_verified,
            later_acquired,
        ),
        adapters={
            1: EVMJsonRpcAdapter(
                replace(
                    chain(),
                    rpc_endpoints=(
                        "https://first.example",
                        "https://second.example",
                        "https://third.example",
                        "https://fourth.example",
                    ),
                ),
                transport_factory=lambda endpoint: TransferTransport(endpoint),
            )
        },
    )

    first = engine.sync()
    first_raw = next(row for row in repo.raw() if row["event_type"] == "erc20_transfer")
    first_signature = repo.evidence_signatures()[0]
    first_endpoint_blocked[0] = failover
    second = engine.sync()
    if failover:
        assert engine.adapters[1].endpoint_identity == "second.example"

    second_raw = next(row for row in repo.raw() if row["event_type"] == "erc20_transfer")
    assert len(repo.raw()) == 2
    assert len(repo.evidence_signatures()) == 1
    assert second_raw == first_raw
    assert repo.evidence_signatures()[0] == first_signature
    assert first_raw["acquisition_timestamp"].startswith(ACQUIRED_AT.isoformat())
    assert first_raw["receipt_verified_at"].startswith(VERIFIED_AT.isoformat())
    assert first[0].evidence_ids == second[0].evidence_ids
    assert verified_capital_flow_rows(
        "aave", repo.raw(), config=cfg, repository=repo, trust=trust, as_of=later_verified + timedelta(minutes=1)
    )


def test_corrupt_stored_amount_is_rejected_without_aborting_signed_row_preservation(tmp_path) -> None:
    row, _signed, cfg, repo, trust, _key_path, _trust_path = signed_transfer(tmp_path)
    stored = dict(repo.raw()[0])
    stored["normalized_amount"] = "not-a-decimal"

    assert _preserved_signed_row(row, stored) is None
    assert verified_capital_flow_rows("aave", (stored,), config=cfg, repository=repo, trust=trust, as_of=NOW) == ()


def test_sync_keeps_each_chain_on_its_own_finalized_height(tmp_path) -> None:
    class HeightTransport(StaticTransport):
        def __init__(self, finalized: int, chain_id: int = 1) -> None:
            super().__init__()
            self.finalized = finalized
            self.chain_id = chain_id

        def rpc(self, method: str, params: tuple[object, ...]) -> object:
            if method == "eth_chainId":
                return hex(self.chain_id)
            if method == "eth_getBlockByNumber" and params and params[0] == "finalized":
                return {
                    "number": hex(self.finalized),
                    "hash": "0x" + "ef" * 32,
                    "timestamp": hex(int(NOW.timestamp())),
                }
            return super().rpc(method, params)

    first_chain = chain(chain_id=1)
    second_chain = replace(chain(chain_id=137), network="polygon")
    surfaces = (surface(), surface(project="uniswap", address=OTHER_SURFACE, chain_id=137))
    engine = CapitalFlowEngine(
        config(*surfaces, chains=(first_chain, second_chain)),
        repository=OnChainRepository(tmp_path),
        adapters={
            1: EVMJsonRpcAdapter(first_chain, transport=HeightTransport(900)),
            137: EVMJsonRpcAdapter(second_chain, transport=HeightTransport(500, chain_id=137)),
        },
    )

    snapshots = engine.sync()

    assert [snapshot.end_block for snapshot in snapshots] == [900, 500]
    assert [snapshot.chain_id for snapshot in snapshots] == [1, 137]


def test_repository_conflicting_signature_never_overwrites_raw_observation(tmp_path) -> None:
    key = Ed25519PrivateKey.generate()
    signed_root = tmp_path / "signed"
    signed_root.mkdir()
    base, base_signature, _cfg, repo, _trust, _, _ = signed_transfer(signed_root, key=key)
    altered = replace(base, raw_amount="9999999")
    altered_signature = sign_observation(altered, surface(), key, verification_timestamp=NOW)

    with pytest.raises(ValueError, match="conflicting capital-flow evidence signature"):
        repo.save_acquired_evidence((altered,), (altered_signature,))

    assert repo.raw()[0]["raw_amount"] == base.raw_amount
    assert repo.evidence_signatures() == (base_signature,)


def test_verified_rows_reject_malformed_context_rows_individually(tmp_path) -> None:
    base, _signed, cfg, repo, trust, _, _ = signed_transfer(tmp_path, key=Ed25519PrivateKey.generate())
    malformed = {**asdict(base), "chain_id": "not-a-number"}

    accepted = verified_capital_flow_rows(
        "aave", (base, malformed), config=cfg, repository=repo, trust=trust, as_of=NOW
    )

    assert [row.evidence_id for row in accepted] == [base.evidence_id]


def test_engine_acquires_high_precision_zero_decimal_amount_without_rounding(tmp_path, monkeypatch) -> None:
    key, _key_path, trust_path, trust = signing_material(tmp_path)
    monkeypatch.setenv(TRUST_FILE_ENV, str(trust_path))
    raw_amount = "1234567890123456789012345678901234567890"

    TransferTransport = transfer_log_transport_class(raw_amount=int(raw_amount))

    cfg = replace(config(), tracked_assets=(AssetConfig(1, "TEST", "stablecoin", 0, PROJECT_TOKEN),))
    repo = OnChainRepository(tmp_path / "runtime")
    engine = CapitalFlowEngine(
        cfg,
        repository=repo,
        evidence_signing_key=key,
        clock=SequenceClock(ACQUIRED_AT, ACQUIRED_AT, ACQUIRED_AT, VERIFIED_AT),
        adapters={
            1: EVMJsonRpcAdapter(
                replace(
                    chain(),
                    rpc_endpoints=("https://first.example", "https://second.example", "https://third.example"),
                ),
                transport_factory=lambda _: TransferTransport(),
            )
        },
    )

    engine.sync()
    transfer = next(row for row in repo.raw() if row["event_type"] == "erc20_transfer")

    assert Decimal(str(transfer["normalized_amount"])) == Decimal(raw_amount)
    accepted = verified_capital_flow_rows(
        "aave", repo.raw(), config=cfg, repository=repo, trust=trust, as_of=VERIFIED_AT + timedelta(minutes=1)
    )
    assert [row.evidence_id for row in accepted] == [transfer["evidence_id"]]


def test_evidence_trust_rejects_wrong_schema(tmp_path) -> None:
    key, _key_path, trust_path, _trust = signing_material(tmp_path)
    assert key is not None
    document = json.loads(trust_path.read_text(encoding="utf-8"))
    document["schema_version"] = "wrong-schema"
    trust_path.write_text(json.dumps(document), encoding="utf-8")

    with pytest.raises(CapitalFlowEvidenceError):
        load_trust(trust_path)


def test_repository_preserves_cross_project_evidence_id_collisions(tmp_path) -> None:
    repo = OnChainRepository(tmp_path)
    row = observation("shared-evidence-id")
    repo.save_raw((row, replace(row, project="uniswap")))

    assert len(repo.raw()) == 2
    assert not list(tmp_path.glob(".*.tmp"))


def test_bounded_transfer_scan_resumes_past_persisted_events_and_survives_restart(tmp_path) -> None:
    """A bounded transfer window must advance over exact signed logs on repeated syncs and restart."""
    endpoints = ("https://first.example", "https://second.example", "https://third.example")
    bounded_chain = replace(
        chain(retry_limit=0),
        rpc_endpoint=endpoints[0],
        rpc_endpoints=endpoints,
        acquisition_rpc_budget=20,
    )
    token = PROJECT_TOKEN
    logs = tuple(
        {
            "address": token,
            "topics": [
                TRANSFER_TOPIC,
                "0x" + COUNTERPARTY[2:].zfill(64),
                "0x" + SURFACE_ADDRESS[2:].zfill(64),
            ],
            "data": "0x" + format(2_500_000 + position, "064x"),
            "transactionHash": "0x" + f"{position:02x}" * 32,
            "logIndex": hex(7 + position),
            "blockNumber": "0x384",
            "blockHash": "0x" + "ef" * 32,
        }
        for position in (1, 2, 3)
    )

    class BoundedTransferTransport(StaticTransport):
        def __init__(self, endpoint: str = "") -> None:
            super().__init__()
            self.endpoint = endpoint

        def rpc(self, method: str, params: tuple[object, ...]) -> object:
            if method == "eth_getLogs":
                return list(logs)
            if method == "eth_getTransactionReceipt":
                tx = str(params[0]).lower() if params else ""
                matching = tuple(item for item in logs if str(item["transactionHash"]).lower() == tx)
                return {**matching[0], "status": "0x1", "logs": list(matching)} if matching else {}
            return super().rpc(method, params)

    (tmp_path / "trust").mkdir()
    key, _key_path, _trust_path, trust = signing_material(tmp_path / "trust")
    cfg = replace(
        config(surface(), chains=(bounded_chain,)),
        tracked_assets=(AssetConfig(1, "USDC", "erc20", 6, token),),
    )
    repository = OnChainRepository(tmp_path / "runtime")
    engine = CapitalFlowEngine(
        cfg,
        repository=repository,
        adapters={
            1: EVMJsonRpcAdapter(bounded_chain, transport_factory=lambda endpoint: BoundedTransferTransport(endpoint))
        },
        evidence_signing_key=key,
        clock=FixedClock(NOW),
    )

    snapshots = tuple(engine.sync(end_block=936)[0] for _ in range(3))
    transfers = tuple(row for row in repository.raw() if row.get("event_type") == "erc20_transfer")
    expected_ids = {
        surface_bound_evidence_id(
            evm_log_evidence_id(1, str(item["transactionHash"]), int(str(item["logIndex"]), 16)), surface()
        )
        for item in logs
    }
    assert {str(row["evidence_id"]) for row in transfers} == expected_ids
    assert {"rpc_budget_exhausted"}.isdisjoint(snapshots[2].unavailable_fields)
    assert repository.checkpoints()[-1]["block_number"] == 936
    assert len(repository.evidence_signatures()) == 3

    verified = verified_capital_flow_rows(
        "aave",
        repository.raw(),
        config=cfg,
        repository=repository,
        trust=trust,
        as_of=NOW + timedelta(minutes=1),
    )
    assert len(verified) == 3

    restarted = CapitalFlowEngine(
        cfg,
        repository=repository,
        adapters={
            1: EVMJsonRpcAdapter(bounded_chain, transport_factory=lambda endpoint: BoundedTransferTransport(endpoint))
        },
        evidence_signing_key=key,
        clock=FixedClock(NOW + timedelta(minutes=2)),
    )
    restarted.sync(end_block=936)
    assert len(tuple(row for row in repository.raw() if row.get("event_type") == "erc20_transfer")) == 3
    assert len(repository.evidence_signatures()) == 3


def test_signed_transfer_reacquisition_preserves_original_endpoint_provenance(tmp_path: Path) -> None:
    """A healthy RPC failover cannot rewrite immutable evidence for an unchanged finalized log."""
    row, signature, _config, repository, _trust, _key, _trust_path = signed_transfer(tmp_path)
    changed_endpoint = replace(
        row,
        endpoint_identity="https://replacement-rpc.example",
        log_endpoint="https://replacement-rpc.example",
        receipt_endpoint="https://replacement-rpc.example",
        corroborating_endpoints=("https://corroborator-a.example", "https://corroborator-b.example"),
        acquisition_timestamp=row.acquisition_timestamp + timedelta(minutes=2),
        receipt_verified_at=row.receipt_verified_at + timedelta(minutes=2) if row.receipt_verified_at else None,
    )
    preserved = _preserved_signed_row(changed_endpoint, repository.raw()[0])
    assert preserved == row
    assert preserved.endpoint_identity == row.endpoint_identity
    assert preserved.log_endpoint == row.log_endpoint
    assert preserved.corroborating_endpoints == row.corroborating_endpoints
    assert repository.evidence_signatures() == (signature,)
    assert _preserved_signed_row(replace(changed_endpoint, raw_amount="9999999"), repository.raw()[0]) is None
    assert _preserved_signed_row(replace(changed_endpoint, block_hash="0x" + "01" * 32), repository.raw()[0]) is None


def test_verified_transfer_context_serializes_for_persistence(tmp_path) -> None:
    from hunter.execution import FixedClock
    from hunter.intelligence.engines.whale import WhaleIntelligenceEngine
    from hunter.intelligence.engines.whale.configuration import WhaleEngineConfiguration
    from hunter.plugins.contracts import PipelineContext

    key, _key_path, _trust_path, trust = signing_material(tmp_path)
    valid, _signed, cfg, repo, _same_trust, _, _ = signed_transfer(tmp_path, key=key)
    hostile = (
        valid,
        replace(valid, evidence_id="stale", block_timestamp=NOW - timedelta(days=2)),
        replace(valid, evidence_id="future", block_timestamp=NOW + timedelta(days=1)),
        replace(valid, evidence_id="unfinalized", finality_status="pending"),
        replace(valid, evidence_id="nan", normalized_amount=Decimal("NaN")),
        replace(valid, evidence_id="forged", transaction_hash="fake"),
    )
    for row in hostile:
        store_signed_transfer(repo, row, key)
    from test_whale_intelligence_engine import whale_events

    context = PipelineContext(
        values={
            "whale_events": tuple(replace(e, timestamp=NOW) for e in whale_events()),
            "capital_flow_observations": hostile,
        },
        clock=FixedClock(NOW),
    )
    engine = WhaleIntelligenceEngine(
        configuration=WhaleEngineConfiguration(project="aave"),
        capital_flow_trust=trust,
        onchain_config=cfg,
        onchain_repository=repo,
    )
    result = engine.generate_intelligence(context, engine.analyze(context, engine.collect(context)))
    assert result.signals
    transfer = next(item for item in result.evidence if item.id == f"capital-context-{valid.evidence_id}")

    from hunter.persistence.integration.artifacts import records_for_intelligence
    from hunter.persistence.serialization import record_to_json

    records = records_for_intelligence(result, pipeline_run_id="test", created_at=NOW, effective_at=NOW)
    for record in records:
        record_to_json(record)
    assert transfer.raw_data["normalized_amount"] == str(valid.normalized_amount)
    assert transfer.raw_data["block_timestamp"] == valid.block_timestamp.isoformat()


@pytest.mark.parametrize("legacy", [False, True])
def test_transfer_corroboration_recovers_after_missing_receipt(tmp_path, legacy):
    key, _, _, trust = signing_material(tmp_path)
    cfg = replace(config(), tracked_assets=(AssetConfig(1, "TEST", "stablecoin", 6, PROJECT_TOKEN),))
    repo = OnChainRepository(tmp_path / "runtime")
    base = transfer_log_transport_class()
    blocked = [True]

    class Transport(base):
        def rpc(self, method, params):
            if blocked[0] and self.endpoint == "https://third.example" and method == "eth_getTransactionReceipt":
                return None
            return super().rpc(method, params)

    endpoints = ("https://first.example", "https://second.example", "https://third.example")

    def engine():
        return CapitalFlowEngine(
            cfg,
            repository=repo,
            evidence_signing_key=key,
            clock=FixedClock(VERIFIED_AT),
            adapters={
                1: EVMJsonRpcAdapter(
                    replace(chain(), rpc_endpoints=endpoints, retry_limit=0), transport_factory=Transport
                )
            },
        )

    if legacy:
        blocked[0] = False
        engine().sync()
        from hunter.onchain.evidence import as_observation

        row = next(as_observation(r) for r in repo.raw() if r["event_type"] == "erc20_transfer")
        old = replace(row, corroborating_endpoints=("second.example",))
        repo = OnChainRepository(tmp_path / "legacy")
        repo.save_raw((old,))
        repo.save_evidence_signatures((sign_observation(old, surface(), key),))
        blocked[0] = True
    engine().sync()
    assert len(repo.evidence_signatures()) == int(legacy)
    assert not verified_capital_flow_rows(
        "aave", repo.raw(), config=cfg, repository=repo, trust=trust, as_of=VERIFIED_AT
    )
    blocked[0] = False
    engine().sync()
    assert len(repo.evidence_signatures()) == 1
    assert (
        len(verified_capital_flow_rows("aave", repo.raw(), config=cfg, repository=repo, trust=trust, as_of=VERIFIED_AT))
        == 1
    )
    before = repo.evidence_signatures()
    engine().sync()
    assert repo.evidence_signatures() == before


@pytest.mark.parametrize("attack", ["foreign_key", "forged_signature", "interrupted_write"])
def test_legacy_transfer_upgrade_security(tmp_path, attack, monkeypatch):
    key = Ed25519PrivateKey.generate()
    base, _, cfg, repo, trust, _, _ = signed_transfer(tmp_path, key=key)
    old = replace(base, corroborating_endpoints=(base.corroborating_endpoints[0],))
    repo = OnChainRepository(tmp_path / "upgrade")
    repo.save_raw((old,))
    old_sig = sign_observation(old, surface(), key)
    repo.save_evidence_signatures((old_sig,))
    new_sig = sign_observation(base, surface(), key)
    if attack == "foreign_key":
        new_sig = sign_observation(base, surface(), Ed25519PrivateKey.generate())
    elif attack == "forged_signature":
        new_sig["signature"]["value"] = "00" * 64
    if attack != "interrupted_write":
        with pytest.raises(ValueError):
            repo.save_acquired_evidence((base,), (new_sig,), surface=surface(), signing_key=key)
        assert repo.evidence_signatures() == (old_sig,)
        return
    original = repo._upsert

    def interrupted(name, *args):
        if name == "evidence_signatures.jsonl":
            raise OSError("simulated interruption")
        return original(name, *args)

    monkeypatch.setattr(repo, "_upsert", interrupted)
    with pytest.raises(OSError):
        repo.save_acquired_evidence((base,), (new_sig,), surface=surface(), signing_key=key)
    restarted = OnChainRepository(repo.root, signing_key=key)
    restarted.save_acquired_evidence((base,), (new_sig,), surface=surface(), signing_key=key)
    assert restarted.evidence_signatures() == (new_sig,)


def test_legacy_upgrade_restart_with_advancing_clock(tmp_path, monkeypatch):
    key = Ed25519PrivateKey.generate()
    base, _, cfg, repo, trust, _, _ = signed_transfer(tmp_path, key=key)
    old = replace(base, corroborating_endpoints=(base.corroborating_endpoints[0],))
    repo = OnChainRepository(tmp_path / "restart")
    repo.save_raw((old,))
    repo.save_evidence_signatures((sign_observation(old, surface(), key),))

    def interrupted(rows):
        raise OSError("interrupted after signature write")

    monkeypatch.setattr(repo, "_save_raw_unlocked", interrupted)
    with pytest.raises(OSError):
        repo.save_acquired_evidence(
            (base,), (sign_observation(base, surface(), key),), surface=surface(), signing_key=key
        )
    restarted = OnChainRepository(repo.root, signing_key=key)
    later = replace(
        base,
        acquisition_timestamp=base.acquisition_timestamp + timedelta(minutes=2),
        receipt_verified_at=base.receipt_verified_at + timedelta(minutes=2),
    )
    # Restart must finish the exact committed pair, not replace it with a later signature.
    assert restarted.evidence_signatures() == (sign_observation(base, surface(), key),)
    with pytest.raises(ValueError):
        restarted.save_acquired_evidence(
            (later,), (sign_observation(later, surface(), key),), surface=surface(), signing_key=key
        )
    assert (
        len(
            verified_capital_flow_rows(
                "aave",
                restarted.raw(),
                config=cfg,
                repository=restarted,
                trust=trust,
                as_of=NOW + timedelta(minutes=10),
            )
        )
        == 1
    )


def test_concurrent_acquisition_conflicting_signatures(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    key = Ed25519PrivateKey.generate()
    base, _, _, _, _, _, _ = signed_transfer(tmp_path, key=key)
    root = tmp_path / "concurrent"
    repos = [OnChainRepository(root), OnChainRepository(root)]
    barrier = Barrier(2)
    later = replace(base, receipt_verified_at=base.receipt_verified_at + timedelta(minutes=2))

    def write(pair):
        repo, row = pair
        barrier.wait(timeout=10)
        try:
            repo.save_acquired_evidence(
                (row,), (sign_observation(row, surface(), key),), surface=surface(), signing_key=key
            )
            return "accepted"
        except ValueError:
            return "rejected"

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(write, zip(repos, (base, later), strict=True)))
    assert sorted(outcomes) == ["accepted", "rejected"]


def test_acquisition_redo_rejects_tampering(tmp_path, monkeypatch):
    import json
    import sqlite3

    from hunter.automation.issue_agent_state import LedgerError

    key = Ed25519PrivateKey.generate()
    base, _, _, _, _, _, _ = signed_transfer(tmp_path, key=key)
    repo = OnChainRepository(tmp_path / "tamper")

    def interrupted(*args):
        raise OSError("interrupted")

    monkeypatch.setattr(repo, "_upsert", interrupted)
    with pytest.raises(OSError):
        repo.save_acquired_evidence(
            (base,), (sign_observation(base, surface(), key),), surface=surface(), signing_key=key
        )
    with sqlite3.connect(repo.root / "acquisition_redo.sqlite3") as db:
        payload = json.loads(db.execute("SELECT payload FROM pending WHERE id=1").fetchone()[0])
        payload["raw"][0]["raw_amount"] = "999999"
        db.execute("UPDATE pending SET payload=? WHERE id=1", (json.dumps(payload),))
    with pytest.raises(LedgerError):
        OnChainRepository(repo.root, signing_key=key)
    assert not repo.raw()
    assert not repo.evidence_signatures()
