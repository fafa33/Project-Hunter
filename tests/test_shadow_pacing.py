from __future__ import annotations

import json
import urllib.error
from datetime import UTC, datetime, timedelta
from email.message import Message
from pathlib import Path

import pytest

from hunter.acquisition.providers.coingecko import CoinGeckoClient, CoinGeckoHTTPError, CoinGeckoProviderConfig
from hunter.market_validation.shadow_market_binding import ContractObservation, MarketBinding
from hunter.market_validation.shadow_pacing import MIN_INTERVAL_SECONDS, Checkpoint, collect_paced

START = datetime(2026, 12, 5, tzinfo=UTC)


def binding(num: int) -> MarketBinding:
    address = f"0x{num:040x}"
    return MarketBinding(
        f"economic:{num}",
        f"candidate:{num}",
        f"{num:064x}",
        f"eip155:1/erc20:{address}",
        "ethereum",
        address,
    )


def observation(row: MarketBinding, received: datetime) -> ContractObservation:
    return ContractObservation(
        row,
        received,
        json.dumps(
            {
                "id": row.entity.replace(":", "-"),
                "name": "Token",
                "symbol": "tok",
                "market_cap_rank": 1,
                "platforms": {row.platform: row.address},
                "market_data": {
                    "last_updated": (received - timedelta(minutes=1)).isoformat(),
                    "current_price": {"usd": 1},
                    "market_cap": {"usd": 10},
                    "total_volume": {"usd": 3},
                },
            }
        ),
    )


class Clock:
    def __init__(self) -> None:
        self.at = START

    def now(self) -> datetime:
        return self.at

    def sleep(self, seconds: float) -> None:
        self.at += timedelta(seconds=seconds)


PACE = timedelta(seconds=MIN_INTERVAL_SECONDS)


def test_pacing_is_applied_before_network_and_persists_across_run(tmp_path: Path) -> None:
    clock = Clock()
    calls = []

    def fetch(row: MarketBinding) -> ContractObservation:
        calls.append((row.entity, clock.now()))
        return observation(row, clock.now())

    args = dict(
        anchor_digest="anchor-1",
        fetch=fetch,
        request_limit=3,
        clock=clock.now,
        sleep=clock.sleep,
    )
    bindings = (binding(1), binding(2), binding(3))
    with Checkpoint.locked(tmp_path) as state:
        first = collect_paced(state, bindings, wait_budget_seconds=13, **args)
    assert first.requests_sent == 2 and first.remaining == 1
    assert first.next_allowed_at == (START + PACE * 2).isoformat()
    with Checkpoint.locked(tmp_path) as state:
        second = collect_paced(state, bindings, wait_budget_seconds=13, **args)
    assert second.requests_sent == 1 and second.reused_count == 2 and not second.remaining
    assert calls == [(b.entity, START + PACE * i) for i, b in enumerate(bindings)]


def test_retry_after_defers_only_rejected_contract_and_does_not_repeat_success(tmp_path: Path) -> None:
    clock = Clock()
    calls = []

    def fetch(row: MarketBinding) -> ContractObservation:
        calls.append((row, clock.now()))
        if row == binding(2) and len(calls) == 2:
            raise CoinGeckoHTTPError(
                429, "Too Many Requests", retry_after=180, quota_headers={"x-ratelimit-remaining": "0"}
            )
        return observation(row, clock.now())

    args = dict(anchor_digest="anchor-1", fetch=fetch, request_limit=5, clock=clock.now, sleep=clock.sleep)
    rows = (binding(1), binding(2))
    with Checkpoint.locked(tmp_path) as state:
        first = collect_paced(state, rows, wait_budget_seconds=100, **args)
    assert first.errors == {rows[1].entity: "http-429"}
    assert first.next_allowed_at == (START + PACE + timedelta(seconds=180)).isoformat()
    assert first.rate_limit_events[0]["retry_after_seconds"] == 180
    assert first.rate_limit_events[0]["provider_quota_headers"] == {"x-ratelimit-remaining": "0"}
    with Checkpoint.locked(tmp_path) as state:
        early = collect_paced(state, rows, wait_budget_seconds=0, **args)
    assert not early.requests_sent and len(calls) == 2
    with Checkpoint.locked(tmp_path) as state:
        resumed = collect_paced(state, rows, wait_budget_seconds=200, **args)
    assert resumed.reused_count == 1 and resumed.requests_sent == 1 and not resumed.errors
    assert calls == [
        (rows[0], START),
        (rows[1], START + PACE),
        (rows[1], START + PACE + timedelta(seconds=180)),
    ]


def test_missing_retry_header_backs_off_exponentially_with_bounded_retry(tmp_path: Path) -> None:
    clock = Clock()
    calls = []

    def reject(_: MarketBinding) -> ContractObservation:
        calls.append(clock.now())
        raise CoinGeckoHTTPError(429, "Too Many Requests")

    with Checkpoint.locked(tmp_path) as state:
        result = collect_paced(
            state,
            (binding(1), binding(2)),
            anchor_digest="anchor",
            fetch=reject,
            request_limit=8,
            wait_budget_seconds=300,
            clock=clock.now,
            sleep=clock.sleep,
        )
    assert calls == [START, START + timedelta(seconds=60)]
    assert result.remaining == 2 and result.next_allowed_at == (START + timedelta(seconds=180)).isoformat()
    assert [event["policy_wait_seconds"] for event in result.rate_limit_events] == [60, 120]
    with Checkpoint.locked(tmp_path) as state:
        resumed = collect_paced(
            state,
            (binding(1),),
            anchor_digest="anchor",
            fetch=reject,
            request_limit=1,
            wait_budget_seconds=300,
            clock=clock.now,
            sleep=clock.sleep,
        )
    assert resumed.rate_limit_events[0]["policy_wait_seconds"] == 240


def test_lane_prevents_parallel_collectors_and_anchor_change_keeps_cooldown(tmp_path: Path) -> None:
    clock = Clock()
    rows = (binding(1),)
    args = dict(
        fetch=lambda row: observation(row, clock.now()),
        request_limit=1,
        wait_budget_seconds=0,
        clock=clock.now,
        sleep=clock.sleep,
    )
    with Checkpoint.locked(tmp_path) as state:
        with pytest.raises(ValueError, match="another Shadow"):
            with Checkpoint.locked(tmp_path):
                pytest.fail("another collector acquired the same lane")
        assert collect_paced(state, rows, anchor_digest="first", **args).requests_sent == 1
    with Checkpoint.locked(tmp_path) as state:
        second = collect_paced(state, rows, anchor_digest="new", **args)
    assert not second.observations and not second.requests_sent


def test_stale_seed_is_not_reused_and_crash_does_not_release_reserved_slot(tmp_path: Path) -> None:
    clock = Clock()
    rows = (binding(1),)

    def interrupted(_: MarketBinding) -> ContractObservation:
        raise RuntimeError("interrupted")

    args = dict(
        anchor_digest="anchor",
        request_limit=1,
        wait_budget_seconds=0,
        clock=clock.now,
        sleep=clock.sleep,
    )
    with Checkpoint.locked(tmp_path) as state:
        with pytest.raises(RuntimeError, match="interrupted"):
            collect_paced(
                state, rows, fetch=interrupted, seed=(observation(rows[0], START - timedelta(days=2)),), **args
            )
    with Checkpoint.locked(tmp_path) as state:
        result = collect_paced(state, rows, fetch=interrupted, **args)
    assert not result.reused_count and not result.requests_sent


def test_uncertain_previous_send_reestablishes_full_cooldown(tmp_path: Path) -> None:
    clock = Clock()
    row = binding(1)
    with Checkpoint.locked(tmp_path) as state:
        state.anchor = "anchor"
        state.not_before = (clock.now() + timedelta(seconds=1)).timestamp()
        state.in_flight = True
        state.save()
    with Checkpoint.locked(tmp_path) as state:
        result = collect_paced(
            state,
            (row,),
            anchor_digest="anchor",
            request_limit=1,
            wait_budget_seconds=0,
            fetch=lambda item: pytest.fail("an uncertain reservation must not allow immediate fetch"),
            clock=clock.now,
            sleep=clock.sleep,
        )
    assert result.requests_sent == 0
    assert result.next_allowed_at == (START + PACE).isoformat()


def test_sixth_request_cannot_enter_any_sixty_second_window(tmp_path: Path) -> None:
    clock = Clock()
    calls = []

    def fetch(row: MarketBinding) -> ContractObservation:
        calls.append(clock.now())
        return observation(row, clock.now())

    with Checkpoint.locked(tmp_path) as state:
        result = collect_paced(
            state,
            tuple(binding(i) for i in range(1, 8)),
            anchor_digest="anchor",
            fetch=fetch,
            request_limit=7,
            wait_budget_seconds=75,
            clock=clock.now,
            sleep=clock.sleep,
        )
    assert result.requests_sent == 7
    assert all(calls[i + 5] - calls[i] > timedelta(minutes=1) for i in range(len(calls) - 5))


def test_http_429_keeps_only_numeric_quota_headers(monkeypatch: pytest.MonkeyPatch) -> None:
    def respond(*_args: object, **_kwargs: object) -> None:
        headers = Message()
        headers["Retry-After"] = "75"
        headers["X-RateLimit-Limit"] = "5"
        headers["X-RateLimit-Remaining"] = "0"
        headers["X-RateLimit-Reset"] = "malformed"
        headers["Set-Cookie"] = "secret=never-log-this"
        raise urllib.error.HTTPError("https://example.invalid", 429, "Too Many Requests", headers, None)

    monkeypatch.setattr("hunter.acquisition.providers.coingecko.urllib.request.urlopen", respond)
    with pytest.raises(CoinGeckoHTTPError) as error:
        CoinGeckoClient(CoinGeckoProviderConfig()).get_json("/coins/ethereum/contract/unused", {})
    assert error.value.retry_after == 75
    assert error.value.quota_headers == {"x-ratelimit-limit": "5", "x-ratelimit-remaining": "0"}
