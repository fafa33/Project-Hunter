"""Shared deterministic-shape Whale event fixtures, without pipeline setup."""

from __future__ import annotations

from datetime import UTC, datetime

from hunter.intelligence.engines.whale.models import WhaleEvent


def event(
    event_id: str,
    event_type: str,
    amount: float,
    direction: str,
    *,
    asset: str = "BTC",
    source: str = "fixture",
    reliability: float = 0.9,
    attribution: float = 0.8,
    confirmation: float = 0.85,
) -> WhaleEvent:
    return WhaleEvent(
        id=event_id,
        asset=asset,
        event_type=event_type,
        amount=amount,
        direction=direction,
        source=source,
        timestamp=datetime.now(UTC),
        reliability=reliability,
        wallet_attribution_quality=attribution,
        confirmation=confirmation,
        reference=f"https://example.test/{event_id}",
        raw_data={"id": event_id, "type": event_type},
    )


def whale_events() -> tuple[WhaleEvent, ...]:
    return (
        event("e1", "accumulation", 0.8, "accumulation", asset="BTC"),
        event("e2", "distribution", 0.3, "distribution", asset="ETH"),
        event("e3", "exchange_flow", 0.7, "outflow", asset="BTC"),
        event("e4", "smart_money", 0.75, "accumulation", asset="SOL"),
        event("e5", "treasury_movement", 0.6, "allocation", asset="ETH"),
        event("e6", "cross_chain_flow", 0.65, "migration", asset="USDC"),
    )
