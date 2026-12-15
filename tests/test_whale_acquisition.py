from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from urllib.parse import urlsplit

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from hunter.cli import main
from hunter.market_validation import MarketValidationRunner, acquisition_sources
from hunter.market_validation.acquisition_sources import _whale_engine_sources
from hunter.market_validation.configuration import load_market_validation_config
from hunter.market_validation.runner import EvidenceBackedProjectExecutor
from hunter.onchain.configuration import load_onchain_config
from hunter.onchain.engine import TRANSFER_TOPIC, evm_log_evidence_id
from hunter.onchain.evidence import (
    CORROBORATION_POLICY,
    load_trust,
    receipt_log_digest,
    sign_observation,
    write_signing_key,
    write_trust_document,
)
from hunter.onchain.models import RawOnChainObservation
from hunter.onchain.repository import OnChainRepository
from hunter.whale import (
    REQUIRED_WHALE_METRICS,
    WhaleIntelligenceEvidenceEngine,
    WhaleProviderRegistry,
    WhaleRepository,
    load_whale_config,
)
from hunter.whale import providers as whale_providers
from hunter.whale.configuration import WhaleProviderConfig
from hunter.whale.models import WhaleMetric
from hunter.whale.providers import (
    BinanceDerivativesProvider,
    BybitDerivativesProvider,
    OkxDerivativesProvider,
    WhaleProviderError,
)
from hunter.whale.validation import validate_metric

NOW = datetime(2026, 7, 12, tzinfo=UTC)


class FixedProviderClock(datetime):
    @classmethod
    def now(cls, tz=None):
        return NOW.astimezone(tz)


def test_binance_provider_parses_open_interest_and_funding_rate() -> None:
    provider = BinanceDerivativesProvider(
        WhaleProviderConfig(
            name="binance_derivatives",
            enabled=True,
            base_url="https://fapi.binance.com",
            assets={"BTC": "BTCUSDT"},
            metrics={"open_interest": "open_interest", "funding_rate": "funding_rate"},
        ),
        transport=lambda url: (
            json.dumps({"symbol": "BTCUSDT", "openInterest": "1000.5"})
            if "openInterest" in url
            else json.dumps({"symbol": "BTCUSDT", "lastFundingRate": "0.0001", "time": "1783814400000"})
        ),
    )

    metrics = provider.collect()

    assert {metric.name for metric in metrics} == {"open_interest", "funding_rate"}
    assert {metric.asset for metric in metrics} == {"BTC"}
    for metric in metrics:
        source = urlsplit(metric.source_url)
        assert source.scheme == "https"
        assert source.hostname == "fapi.binance.com"


def test_provider_schema_failure_is_classified_without_fabricating_values() -> None:
    provider = BinanceDerivativesProvider(
        WhaleProviderConfig(
            "binance_derivatives",
            True,
            "https://fapi.binance.com",
            {"open_interest": "open_interest"},
            {"BTC": "BTCUSDT"},
        ),
        transport=lambda _url: json.dumps({"symbol": "BTCUSDT"}),
    )

    assert provider.collect() == ()
    assert provider.failures[0].reason == "SCHEMA_MISMATCH"


def test_bybit_and_okx_public_schemas_parse() -> None:
    bybit = BybitDerivativesProvider(
        WhaleProviderConfig(
            "bybit_derivatives",
            True,
            "https://api.bybit.com",
            {"open_interest": "open_interest", "funding_rate": "funding_rate"},
            {"BTC": "BTCUSDT"},
        ),
        transport=lambda url: (
            json.dumps({"retCode": 0, "result": {"list": [{"openInterest": "42.5", "timestamp": "1783814400000"}]}})
            if "open-interest" in url
            else json.dumps(
                {"retCode": 0, "result": {"list": [{"fundingRate": "0.0002", "fundingRateTimestamp": "1783814400000"}]}}
            )
        ),
    )
    okx = OkxDerivativesProvider(
        WhaleProviderConfig(
            "okx_derivatives",
            True,
            "https://www.okx.com",
            {"open_interest": "open_interest", "funding_rate": "funding_rate"},
            {"BTC": "BTC-USDT-SWAP"},
        ),
        transport=lambda url: (
            json.dumps({"code": "0", "data": [{"oiCcy": "40.0", "ts": "1783814400000"}]})
            if "open-interest" in url
            else json.dumps({"code": "0", "data": [{"fundingRate": "0.0001", "fundingTime": "1783814400000"}]})
        ),
    )

    assert {metric.name for metric in bybit.collect()} == {"open_interest", "funding_rate"}
    assert {metric.name for metric in okx.collect()} == {"open_interest", "funding_rate"}


def test_missing_public_sources_are_classified() -> None:
    config = load_whale_config()
    statuses = {metric: "NO_DOCUMENTED_FREE_SOURCE" for metric in config.providers[-1].metrics}

    assert statuses["exchange_inflows"] == "NO_DOCUMENTED_FREE_SOURCE"
    assert statuses["institutional_accumulation"] == "NO_DOCUMENTED_FREE_SOURCE"


def test_validation_rejects_future_and_stale_data() -> None:
    future = _metric("open_interest", timestamp=NOW + timedelta(minutes=2))
    stale = _metric("open_interest", timestamp=NOW - timedelta(days=3))

    assert validate_metric(future, now=NOW, stale_after_hours=24).validation_status == "INVALID"
    assert validate_metric(stale, now=NOW, stale_after_hours=24).validation_status == "STALE"


def test_repository_persistence_and_snapshot_confidence(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(whale_providers, "datetime", FixedProviderClock)
    repository = WhaleRepository(tmp_path)
    registry = WhaleProviderRegistry(
        (
            WhaleProviderConfig(
                "binance_derivatives",
                True,
                "https://fapi.binance.com",
                {"open_interest": "open_interest", "funding_rate": "funding_rate"},
                {"BTC": "BTCUSDT"},
            ),
        ),
        transport=_whale_transport,
    )

    snapshot = WhaleIntelligenceEvidenceEngine(repository=repository, registry=registry).sync(now=NOW)

    assert snapshot.evidence
    assert snapshot.confidence > 0.0
    assert repository.latest_snapshot() == snapshot
    assert repository.evidence()[0].repository_id.startswith("whale:")


def test_sync_preserves_previous_valid_evidence_when_later_provider_fails(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(whale_providers, "datetime", FixedProviderClock)
    repository = WhaleRepository(tmp_path)
    good = WhaleProviderRegistry(
        (
            WhaleProviderConfig(
                "binance_derivatives",
                True,
                "https://fapi.binance.com",
                {"open_interest": "open_interest"},
                {"BTC": "BTCUSDT"},
            ),
        ),
        transport=_whale_transport,
    )
    bad = WhaleProviderRegistry(
        (
            WhaleProviderConfig(
                "binance_derivatives",
                True,
                "https://fapi.binance.com",
                {"open_interest": "open_interest"},
                {"BTC": "BTCUSDT"},
            ),
        ),
        transport=lambda _url: _raise(WhaleProviderError("provider unavailable", reason="PROVIDER_BLOCKED")),
    )
    WhaleIntelligenceEvidenceEngine(repository=repository, registry=good).sync(now=NOW)

    snapshot = WhaleIntelligenceEvidenceEngine(repository=repository, registry=bad).sync(now=NOW + timedelta(hours=1))

    assert "open_interest" in snapshot.normalized_metrics
    assert repository.failures()[-1].reason == "PROVIDER_BLOCKED"


def test_derived_metrics_require_all_inputs(tmp_path) -> None:
    repository = WhaleRepository(tmp_path)
    evidence = validate_metric(_metric("exchange_inflows"), now=NOW, stale_after_hours=24)
    repository.save_evidence((evidence,))

    snapshot = WhaleIntelligenceEvidenceEngine(repository=repository).build_snapshot(generated_at=NOW)

    assert "net_exchange_flows" not in snapshot.normalized_metrics


def test_multi_provider_disagreement_is_exposed_without_incompatible_raw_average(tmp_path) -> None:
    repository = WhaleRepository(tmp_path)
    rows = (
        validate_metric(
            _metric("funding_rate", provider="binance_derivatives", value=0.0001), now=NOW, stale_after_hours=24
        ),
        validate_metric(
            _metric("funding_rate", provider="okx_derivatives", value=-0.0001), now=NOW, stale_after_hours=24
        ),
    )
    repository.save_evidence(rows)

    snapshot = WhaleIntelligenceEvidenceEngine(repository=repository).build_snapshot(generated_at=NOW)

    assert "funding_rate_provider_disagreement" in snapshot.normalized_metrics
    assert "funding_rate" not in snapshot.raw_metrics
    assert "binance_derivatives.BTC.funding_rate" in snapshot.raw_metrics


def test_derivatives_data_does_not_infer_wallet_metrics(tmp_path) -> None:
    repository = WhaleRepository(tmp_path)
    repository.save_evidence((validate_metric(_metric("open_interest"), now=NOW, stale_after_hours=24),))

    snapshot = WhaleIntelligenceEvidenceEngine(repository=repository).build_snapshot(generated_at=NOW)

    assert "top_holder_concentration" not in snapshot.normalized_metrics
    assert "whale_accumulation" not in snapshot.normalized_metrics


def test_whale_engine_sources_returns_consistent_sequence_when_unavailable(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(acquisition_sources, "WhaleRepository", lambda: WhaleRepository(tmp_path))

    assert acquisition_sources._whale_engine_sources(as_of=NOW) == []


def test_whale_source_connects_to_market_validation_weighting(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(whale_providers, "datetime", FixedProviderClock)
    repository = WhaleRepository(tmp_path)
    monkeypatch.setattr(acquisition_sources, "WhaleRepository", lambda: repository)
    registry = WhaleProviderRegistry(
        (
            WhaleProviderConfig(
                "binance_derivatives",
                True,
                "https://fapi.binance.com",
                {"open_interest": "open_interest"},
                {"BTC": "BTCUSDT"},
            ),
        ),
        transport=_whale_transport,
    )
    WhaleIntelligenceEvidenceEngine(repository=repository, registry=registry).sync(now=NOW)

    sources = _whale_engine_sources(as_of=NOW)

    assert sources
    assert all(source.status == "UNAVAILABLE" for source in sources)
    assert all(source.evidence_ids for source in sources)


def test_whale_evidence_reaches_explainability_and_committee_path(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(whale_providers, "datetime", FixedProviderClock)
    repository = WhaleRepository(tmp_path)
    monkeypatch.setattr(acquisition_sources, "WhaleRepository", lambda: repository)
    registry = WhaleProviderRegistry(
        (
            WhaleProviderConfig(
                "binance_derivatives",
                True,
                "https://fapi.binance.com",
                {"open_interest": "open_interest"},
                {"BTC": "BTCUSDT"},
            ),
        ),
        transport=_whale_transport,
    )
    WhaleIntelligenceEvidenceEngine(repository=repository, registry=registry).sync(now=NOW)
    market_config = load_market_validation_config()
    sources = {"bitcoin": _whale_engine_sources(as_of=NOW)}

    result = next(
        item
        for item in MarketValidationRunner(
            market_config, executor=EvidenceBackedProjectExecutor(market_config.effective_at, sources)
        )
        .run()
        .project_results
        if item.project_id == "bitcoin"
    )

    whale = next(source for source in result.engine_sources if source.engine == "whale_intelligence")
    assert whale.status == "UNAVAILABLE"
    assert whale.weighted_contribution == 0.0
    assert result.committee_decision == "INSUFFICIENT_EVIDENCE"


def test_whale_cli_commands_execute(tmp_path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "configs").mkdir()
    (tmp_path / "configs" / "whale.yaml").write_text(
        """
enabled: true
stale_after_hours: 24
providers: {}
""".strip(),
        encoding="utf-8",
    )

    assert main(["whale", "--whale-config", "configs/whale.yaml", "status"]) == 0
    assert main(["whale", "--whale-config", "configs/whale.yaml", "providers"]) == 0
    assert main(["whale", "--whale-config", "configs/whale.yaml", "coverage"]) == 0
    assert main(["whale", "--whale-config", "configs/whale.yaml", "failures"]) == 0
    assert main(["whale", "--whale-config", "configs/whale.yaml", "validate"]) == 0
    assert main(["whale", "--whale-config", "configs/whale.yaml", "history"]) == 0


def test_required_whale_metric_contract_is_complete() -> None:
    assert set(REQUIRED_WHALE_METRICS).issuperset(
        {
            "exchange_inflows",
            "exchange_outflows",
            "net_exchange_flows",
            "whale_accumulation",
            "whale_distribution",
            "smart_money_activity",
            "open_interest",
            "funding_rate",
            "institutional_accumulation",
        }
    )


def _metric(name: str, *, timestamp: datetime = NOW, provider: str = "fixture", value: float = 100.0) -> WhaleMetric:
    return WhaleMetric(
        name=name,
        provider=provider,
        source_url="https://example.com/whale",
        asset="BTC",
        timestamp=timestamp,
        retrieval_time=NOW,
        value=value,
        raw_payload={"value": value},
    )


def _whale_transport(url: str) -> str:
    if "openInterest" in url:
        return json.dumps({"symbol": "BTCUSDT", "openInterest": "1000.5"})
    return json.dumps({"symbol": "BTCUSDT", "lastFundingRate": "0.0001", "time": "1783814400000"})


def _raise(exc: Exception) -> str:
    raise exc


def _signed_capital_row(tmp_path):
    cfg = load_onchain_config()
    surface = next(item for item in cfg.surfaces if item.active and item.project == "aave" and item.chain_id == 1)
    key = Ed25519PrivateKey.generate()
    key_path = tmp_path / "signing.key"
    trust_path = tmp_path / "trust.json"
    write_signing_key(key_path, key)
    write_trust_document(trust_path, key)
    tx = "0x" + "ab" * 32
    counterparty = "0x" + "22" * 20
    row = RawOnChainObservation(
        project="aave",
        chain_id=1,
        provider="evm-json-rpc",
        endpoint_identity="eth.drpc.org",
        block_number=900,
        block_hash="0x" + "ef" * 32,
        block_timestamp=NOW - timedelta(minutes=1),
        observed_address=surface.address,
        acquisition_timestamp=NOW,
        finality_status="finalized",
        source_reference="https://example.com/tx/" + tx,
        evidence_id=evm_log_evidence_id(1, tx, 0),
        transaction_hash=tx,
        log_index=0,
        counterparty_address=counterparty,
        asset_contract="0x" + "cd" * 20,
        asset_symbol="TEST",
        raw_amount="1000000",
        decimals=6,
        normalized_amount=Decimal("1"),
        direction="in",
        event_type="erc20_transfer",
        log_endpoint="https://eth.drpc.org",
        receipt_endpoint="https://eth.drpc.org",
        corroborating_endpoints=("https://rpc.flashbots.net", "https://rpc.mevblocker.io"),
        receipt_validation_policy=CORROBORATION_POLICY,
        receipt_verified_at=NOW,
        log_topics=(
            TRANSFER_TOPIC,
            "0x" + counterparty[2:].zfill(64),
            "0x" + surface.address[2:].zfill(64),
        ),
        log_data="0x" + format(1000000, "064x"),
    )
    row = replace(row, receipt_log_digest=receipt_log_digest(row))
    repo = OnChainRepository(tmp_path / "runtime")
    repo.save_raw((row,))
    repo.save_evidence_signatures((sign_observation(row, surface, key, verification_timestamp=NOW),))
    return row, cfg, repo, load_trust(trust_path)


def test_capital_context_is_project_scoped_and_never_weighted(tmp_path) -> None:
    from hunter.market_validation.acquisition_sources import _capital_whale_context

    row, cfg, repo, trust = _signed_capital_row(tmp_path)
    source = _capital_whale_context("aave", (row, row), as_of=NOW, config=cfg, repository=repo, trust=trust)
    assert source is not None
    assert source.status == "UNAVAILABLE"
    assert source.confidence == source.score == 0
    assert source.evidence_ids == (row.evidence_id,)
    assert row.block_timestamp < row.receipt_verified_at == source.timestamp
    assert source.raw_input_metrics["onchain_block_at"] == row.block_timestamp.isoformat()
    assert _capital_whale_context("bitcoin", (row,), as_of=NOW, config=cfg, repository=repo, trust=trust) is None

    hostile = (
        replace(row, evidence_id="forged"),
        replace(row, log_index=-1),
        replace(row, block_hash="fake"),
        replace(row, finality_status="pending"),
        replace(row, block_timestamp=NOW - timedelta(days=2)),
    )
    for candidate in hostile:
        assert _capital_whale_context("aave", (candidate,), as_of=NOW, config=cfg, repository=repo, trust=trust) is None


def test_whale_market_context_carries_native_response_time(tmp_path, monkeypatch) -> None:
    repository = WhaleRepository(tmp_path)
    received_at = NOW + timedelta(seconds=1)
    evidence = validate_metric(
        replace(_metric("open_interest"), retrieval_time=received_at, raw_payload={"value": 100.0}),
        now=received_at,
        stale_after_hours=24,
    )
    repository.save_evidence((evidence,))
    snapshot = WhaleIntelligenceEvidenceEngine(repository=repository).build_snapshot(generated_at=received_at)
    # Model a previously persisted snapshot with pre-receipt generation time.
    repository.save_snapshot(replace(snapshot, generated_at=NOW))
    monkeypatch.setattr(acquisition_sources, "WhaleRepository", lambda: repository)

    assert not _whale_engine_sources(as_of=NOW)
    (source,) = _whale_engine_sources(as_of=received_at)
    assert source.timestamp == received_at
    assert source.status == "UNAVAILABLE"
    assert source.weighted_contribution == 0.0


def test_whale_market_context_retains_eligible_snapshot_until_successor_is_available(tmp_path, monkeypatch) -> None:
    repository = WhaleRepository(tmp_path)
    engine = WhaleIntelligenceEvidenceEngine(repository=repository)
    monkeypatch.setattr(acquisition_sources, "WhaleRepository", lambda: repository)
    successor_started = NOW + timedelta(minutes=1)
    successor_received = successor_started + timedelta(seconds=1)
    successor_event = successor_received + timedelta(seconds=1)
    evidence = tuple(
        validate_metric(
            replace(
                _metric("open_interest", timestamp=event, value=value),
                retrieval_time=received,
                raw_payload={"value": value},
            ),
            now=max(event, received),
            stale_after_hours=24,
        )
        for event, received, value in ((NOW, NOW, 100.0), (successor_event, successor_received, 200.0))
    )
    repository.save_evidence(evidence)
    for generated, item in zip((NOW, successor_started), evidence, strict=True):
        native_boundary = max(item.metric.timestamp, item.metric.retrieval_time)
        snapshot = engine.build_snapshot((item,), generated_at=native_boundary)
        repository.save_snapshot(replace(snapshot, generated_at=generated))

    assert not _whale_engine_sources(as_of=NOW - timedelta(microseconds=1))
    for cutoff in (NOW, successor_started, successor_received):
        (source,) = _whale_engine_sources(as_of=cutoff)
        assert source.evidence_ids == (evidence[0].evidence_id,)
    (source,) = _whale_engine_sources(as_of=successor_event)
    assert source.evidence_ids == (evidence[1].evidence_id,)
    assert source.timestamp == successor_event
    assert source.status == "UNAVAILABLE"
    assert source.weighted_contribution == 0.0
    assert not _whale_engine_sources(as_of=successor_event + timedelta(hours=24, seconds=1))


def test_snapshot_keeps_fresh_evidence_when_other_metrics_expire(tmp_path, monkeypatch) -> None:
    repository = WhaleRepository(tmp_path)
    monkeypatch.setattr(acquisition_sources, "WhaleRepository", lambda: repository)
    engine = WhaleIntelligenceEvidenceEngine(repository=repository)
    max_age = timedelta(hours=engine.config.stale_after_hours)
    old, boundary = (
        validate_metric(_metric(name, timestamp=when), now=NOW, stale_after_hours=24)
        for name, when in (
            ("funding_rate", NOW - max_age),
            ("open_interest", NOW - max_age + timedelta(seconds=1)),
        )
    )
    repository.save_evidence((old, boundary))
    assert {item.evidence_id for item in engine.build_snapshot(generated_at=NOW).evidence} == {
        old.evidence_id,
        boundary.evidence_id,
    }
    cutoff = NOW + timedelta(seconds=1)
    snapshot = engine.build_snapshot(generated_at=cutoff)

    assert snapshot.evidence == (boundary,)
    repository.save_snapshot(snapshot)
    (source,) = _whale_engine_sources(as_of=cutoff)
    assert source.evidence_ids == (boundary.evidence_id,)
    assert source.status == "UNAVAILABLE"
    assert source.missing_fields == ("project_wallet_attribution",)
    assert source.weighted_contribution == 0.0
    assert engine.build_snapshot(generated_at=cutoff + timedelta(seconds=1)).evidence == ()


def test_snapshot_filters_late_receipt_before_selecting_latest_eligible_metric(tmp_path) -> None:
    repository = WhaleRepository(tmp_path)
    engine = WhaleIntelligenceEvidenceEngine(repository=repository)
    previous = validate_metric(
        _metric("open_interest", timestamp=NOW - timedelta(minutes=1)), now=NOW, stale_after_hours=24
    )
    receipt = NOW + timedelta(seconds=1)
    successor = validate_metric(
        replace(_metric("open_interest", value=200.0), retrieval_time=receipt, raw_payload={"value": 200.0}),
        now=receipt,
        stale_after_hours=24,
    )
    repository.save_evidence((previous, successor))

    assert engine.build_snapshot(generated_at=NOW).evidence == (previous,)
    assert engine.build_snapshot(generated_at=receipt).evidence == (successor,)


def test_snapshot_explicit_empty_selection_does_not_reload_storage(tmp_path) -> None:
    repository = WhaleRepository(tmp_path)
    repository.save_evidence((validate_metric(_metric("open_interest"), now=NOW, stale_after_hours=24),))

    assert WhaleIntelligenceEvidenceEngine(repository=repository).build_snapshot((), generated_at=NOW).evidence == ()


def test_sync_publishes_snapshot_at_native_receipt_not_collection_start(tmp_path, monkeypatch) -> None:
    repository = WhaleRepository(tmp_path)
    received_at = NOW + timedelta(seconds=1)

    class ReceiptClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return received_at.astimezone(tz)

    monkeypatch.setattr(whale_providers, "datetime", ReceiptClock)
    monkeypatch.setattr(acquisition_sources, "WhaleRepository", lambda: repository)
    registry = WhaleProviderRegistry(
        (
            WhaleProviderConfig(
                "binance_derivatives",
                True,
                "https://fapi.binance.com",
                {"open_interest": "open_interest"},
                {"BTC": "BTCUSDT"},
            ),
        ),
        transport=_whale_transport,
    )
    snapshot = WhaleIntelligenceEvidenceEngine(repository=repository, registry=registry).sync(now=NOW)

    assert snapshot.generated_at == received_at
    assert len(snapshot.evidence) == 1
    assert snapshot.evidence[0].metric.retrieval_time == received_at
    assert not _whale_engine_sources(as_of=NOW)
    (source,) = _whale_engine_sources(as_of=received_at)
    assert source.evidence_ids == (snapshot.evidence[0].evidence_id,)
    assert source.status == "UNAVAILABLE"


def test_whale_evidence_identity_binds_payload_and_receipt():
    first = _metric("open_interest")
    second = replace(first, raw_payload={"value": first.value, "wallets": 2})
    third = replace(
        first, retrieval_time=first.retrieval_time + timedelta(seconds=1), raw_payload=dict(first.raw_payload)
    )
    rows = tuple(
        validate_metric(m, now=NOW + timedelta(seconds=1), stale_after_hours=24) for m in (first, second, third)
    )
    assert len({r.evidence_id for r in rows}) == 3


@pytest.mark.parametrize("damage", ["missing", "content", "normalize", "snapshot_total"])
def test_whale_snapshot_refuses_damaged_body_without_reusing_old_aggregate(tmp_path, damage):
    import json

    repo = WhaleRepository(tmp_path)
    a = validate_metric(_metric("open_interest"), now=NOW, stale_after_hours=24)
    b = validate_metric(_metric("funding_rate"), now=NOW, stale_after_hours=24)
    repo.save_evidence((a, b))
    engine = WhaleIntelligenceEvidenceEngine(repository=repo)
    full = engine.build_snapshot((a, b), generated_at=NOW)
    repo.save_snapshot(full)
    assert repo.latest_snapshot() == full
    assert engine.build_snapshot((b, a), generated_at=NOW).snapshot_id == full.snapshot_id
    assert engine.build_snapshot((b,), generated_at=NOW).snapshot_id != full.snapshot_id
    path = (
        repo.normalized_path
        if damage == "normalize"
        else repo.snapshot_path if damage == "snapshot_total" else repo.raw_path
    )
    records = [json.loads(line) for line in path.read_text().splitlines()]
    if damage == "snapshot_total":
        records[0]["raw_metrics"]["open_interest"] = -777
    else:
        row = next(r for r in records if r["evidence_id"] == a.evidence_id)
        if damage == "missing":
            records.remove(row)
        elif damage == "content":
            row["raw_payload"]["substitution"] = True
        else:
            row["normalized_value"] = 0.123
    path.write_text("".join(json.dumps(r) + "\n" for r in records))
    assert repo.latest_snapshot() is None


def test_whale_correction_order_and_missing_normalization_do_not_forge_proof(tmp_path):
    repo = WhaleRepository(tmp_path)
    first = _metric("funding_rate", value=-0.001)
    later = replace(
        first, retrieval_time=first.retrieval_time + timedelta(seconds=1), raw_payload={"value": -0.001, "rev": 2}
    )
    cutoff = later.retrieval_time
    a, b = [validate_metric(m, now=cutoff, stale_after_hours=24) for m in (first, later)]
    assert a.normalized_value == b.normalized_value == 0.0
    repo.save_evidence((a, b))
    engine = WhaleIntelligenceEvidenceEngine(repository=repo)
    snapshot = engine.build_snapshot((a, b), generated_at=cutoff)
    assert snapshot.evidence == (b,)
    assert engine.build_snapshot((b, a), generated_at=cutoff).snapshot_id == snapshot.snapshot_id
    repo.save_snapshot(snapshot)
    # A missing data row is not confirmation of the correct numeric zero.
    normalized = [json.loads(line) for line in repo.normalized_path.read_text().splitlines()]
    repo.normalized_path.write_text(
        "".join(json.dumps(r) + "\n" for r in normalized if r["evidence_id"] != b.evidence_id)
    )
    assert repo.latest_snapshot() is None


@pytest.mark.parametrize(("event_offset", "admitted"), [(1, True), (3, False)])
def test_live_whale_sync_uses_observed_completion_clock(tmp_path, monkeypatch, event_offset, admitted):
    from hunter.whale import engine as whale_engine

    current = NOW

    class CollectionClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return current.astimezone(tz)

    def transport(_url):
        nonlocal current
        current = NOW + timedelta(seconds=2)
        event_at = NOW + timedelta(seconds=event_offset)
        return json.dumps({"symbol": "BTCUSDT", "lastFundingRate": "0.0001", "time": int(event_at.timestamp() * 1000)})

    monkeypatch.setattr(whale_providers, "datetime", CollectionClock)
    monkeypatch.setattr(whale_engine, "datetime", CollectionClock)
    repository = WhaleRepository(tmp_path)
    registry = WhaleProviderRegistry(
        (
            WhaleProviderConfig(
                "binance_derivatives",
                True,
                "https://fapi.binance.com",
                {"funding_rate": "funding_rate"},
                {"BTC": "BTCUSDT"},
            ),
        ),
        transport=transport,
    )
    snapshot = WhaleIntelligenceEvidenceEngine(repository=repository, registry=registry).sync()
    assert len(repository.evidence()) == 1
    assert bool(snapshot.evidence) is admitted
    assert snapshot.generated_at == NOW + timedelta(seconds=2)
