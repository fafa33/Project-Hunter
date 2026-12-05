from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from hunter.market_validation.shadow_market_binding import (
    ContractObservation,
    MarketBinding,
    assemble_bound_market_sources,
)
from hunter.market_validation.universe_membership import AuthorizedUniverse, MembershipDecision

NOW = datetime(2026, 12, 5, tzinfo=UTC)
ADDRESS = "0x" + "1" * 40
SECOND = "0x" + "2" * 40
BINDING = MarketBinding("economic:one", "candidate:1", "a" * 64, f"eip155:1/erc20:{ADDRESS}", "ethereum", ADDRESS)
SECOND_BINDING = MarketBinding("economic:two", "candidate:2", "b" * 64, f"eip155:1/erc20:{SECOND}", "ethereum", SECOND)
UNIVERSE = AuthorizedUniverse(
    "shadow",
    NOW,
    "adr-0040-v1",
    tuple(MembershipDecision(b.candidate, b.entity, "included", "eligible") for b in (BINDING, SECOND_BINDING)),
    (),
    "digest",
    True,
)


def observation(binding: MarketBinding = BINDING, **changes: object) -> ContractObservation:
    payload = {
        "id": "test-asset",
        "name": "Token",
        "symbol": "tkn",
        "market_cap_rank": 42,
        "platforms": {binding.platform: binding.address},
        "market_data": {
            "last_updated": (NOW - timedelta(minutes=2)).isoformat(),
            "current_price": {"usd": 3.0},
            "market_cap": {"usd": 20_000_000},
            "total_volume": {"usd": 500_000},
        },
        **changes,
    }
    return ContractObservation(binding, NOW - timedelta(minutes=1), json.dumps(payload))


def test_exact_contract_reaches_canonical_sources_not_alias() -> None:
    sources, rejected = assemble_bound_market_sources(UNIVERSE, (BINDING,), (observation(),))
    assert not rejected
    assert set(sources) == {"economic:one"}
    assert {row.engine for row in sources["economic:one"]} == {"risk", "validation_health"}
    risk = next(row for row in sources["economic:one"] if row.engine == "risk")
    assert risk.raw_input_metrics["coingecko.registry_digest"] == BINDING.registry_digest
    assert risk.raw_input_metrics["coingecko.representation"] == BINDING.representation
    assert risk.raw_input_metrics["coingecko.market_cap"] == 20_000_000


@pytest.mark.parametrize(
    "item",
    [
        observation(platforms={"arbitrum-one": ADDRESS}),
        observation(platforms={"ethereum": SECOND}),
        observation(detail_platforms={"ethereum": {"contract_address": SECOND}}),
        observation(market_data={"last_updated": (NOW + timedelta(seconds=1)).isoformat()}),
        observation(market_data={"last_updated": (NOW - timedelta(days=2)).isoformat()}),
        replace(observation(), received=NOW + timedelta(seconds=1)),
        replace(observation(), received=NOW.replace(tzinfo=None)),
    ],
)
def test_wrong_chain_contract_and_temporal_mismatches_hold(item: ContractObservation) -> None:
    sources, rejected = assemble_bound_market_sources(UNIVERSE, (BINDING,), (item,))
    assert sources == {}
    assert rejected == {BINDING.entity: "unverifiable-market-observation"}


def test_cross_entity_provider_id_collision_is_rejected_in_both_orders() -> None:
    observations = (observation(), observation(SECOND_BINDING))
    for rows in (observations, observations[::-1]):
        sources, rejected = assemble_bound_market_sources(UNIVERSE, (BINDING, SECOND_BINDING), rows)
        assert not sources
        assert rejected == {b.entity: "ambiguous-provider-identity" for b in (BINDING, SECOND_BINDING)}


def test_duplicate_snapshot_and_nonmember_fail_closed() -> None:
    row = observation()
    assert assemble_bound_market_sources(UNIVERSE, (BINDING,), (row, row)) == (
        {},
        {BINDING.entity: "duplicate-observation"},
    )
    wrong = replace(BINDING, candidate="candidate:forged")
    assert assemble_bound_market_sources(UNIVERSE, (BINDING,), (replace(row, binding=wrong),)) == ({}, {})
    with pytest.raises(ValueError, match="unauthorized"):
        assemble_bound_market_sources(UNIVERSE, (wrong,), (replace(row, binding=wrong),))


def test_native_and_contract_collision_cannot_score_twice() -> None:
    native = MarketBinding(
        SECOND_BINDING.entity,
        SECOND_BINDING.candidate,
        "a" * 64,
        'native:{"chain_id":1,"native":"TEST"}',
        "native-market",
        "test-asset",
        "b" * 64,
    )
    row = ContractObservation(
        native,
        NOW - timedelta(seconds=1),
        json.dumps(
            {
                "id": native.address,
                "symbol": "test",
                "name": "Native",
                "current_price": 1,
                "market_cap": 2,
                "total_volume": 3,
                "market_cap_rank": 4,
                "last_updated": (NOW - timedelta(seconds=2)).isoformat(),
            }
        ),
    )
    sources, rejected = assemble_bound_market_sources(UNIVERSE, (native,), (row,))
    assert not rejected and set(sources) == {native.entity}
    sources, rejected = assemble_bound_market_sources(UNIVERSE, (BINDING, native), (observation(), row))
    assert not sources and set(rejected.values()) == {"ambiguous-provider-identity"}
    spoof = replace(row, response_json=row.response_json.replace('"test-asset"', '"wrapped-test-asset"'))
    assert assemble_bound_market_sources(UNIVERSE, (native,), (spoof,)) == (
        {},
        {native.entity: "unverifiable-market-observation"},
    )
    late = replace(row, received=NOW + timedelta(seconds=1))
    assert not assemble_bound_market_sources(UNIVERSE, (native,), (late,))[0]
