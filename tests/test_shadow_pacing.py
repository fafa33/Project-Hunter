from __future__ import annotations

import json
import urllib.error
from datetime import UTC, datetime, timedelta
from email.message import Message
from pathlib import Path

import pytest

from hunter.acquisition.exceptions import ProviderUnavailableError
from hunter.acquisition.providers.coingecko import (
    CoinGeckoClient,
    CoinGeckoHTTPError,
    CoinGeckoProvider,
    CoinGeckoProviderConfig,
)
from hunter.discovery.capacity import COINGECKO_KEYLESS_MIN_SPACING_SECONDS, CapacityLedger, load_capacity_inventory
from hunter.discovery.providers import CoinGeckoDiscoveryProvider
from hunter.discovery.repository import CandidateRegistryRepository
from hunter.market_validation.shadow_market_binding import ContractObservation, MarketBinding
from hunter.market_validation.shadow_pacing import Checkpoint
from hunter.market_validation.shadow_pacing import collect_paced as _collect_paced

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


def _ledger(path, clock, sleep):
    return CapacityLedger(
        CandidateRegistryRepository(path / "discovery.sqlite"),
        load_capacity_inventory(),
        clock=clock,
        sleeper=sleep,
        max_wait_seconds=300,
        max_wait_cycles=300,
    )


def collect_paced(state, bindings, *, clock, sleep, **kwargs):
    return _collect_paced(
        state,
        bindings,
        clock=clock,
        ledger=_ledger(state.path.parent, clock, sleep),
        **kwargs,
    )


PACE = timedelta(seconds=COINGECKO_KEYLESS_MIN_SPACING_SECONDS)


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
    assert first.provider_call_count == 2 and first.remaining == 1
    assert first.next_allowed_at == (START + PACE * 2).isoformat()
    with Checkpoint.locked(tmp_path) as state:
        second = collect_paced(state, bindings, wait_budget_seconds=13, **args)
    assert second.provider_call_count == 1 and second.reused_count == 2 and not second.remaining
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
    assert not early.provider_call_count and len(calls) == 2
    with Checkpoint.locked(tmp_path) as state:
        resumed = collect_paced(state, rows, wait_budget_seconds=200, **args)
    assert resumed.reused_count == 1 and resumed.provider_call_count == 1 and not resumed.errors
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
        assert collect_paced(state, rows, anchor_digest="first", **args).provider_call_count == 1
    with Checkpoint.locked(tmp_path) as state:
        second = collect_paced(state, rows, anchor_digest="new", **args)
    assert not second.observations and not second.provider_call_count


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
    assert not result.reused_count and not result.provider_call_count


def test_uncertain_previous_send_blocks_other_lane_until_abandoned_slot_expires(tmp_path: Path) -> None:
    clock = Clock()
    row = binding(1)
    ledger = _ledger(tmp_path, clock.now, clock.sleep)
    ledger.reserve("coingecko", "coins_markets", "https://api.coingecko.com/api/v3/coins/markets")
    with Checkpoint.locked(tmp_path) as state:
        result = collect_paced(
            state,
            (row,),
            anchor_digest="anchor",
            request_limit=1,
            wait_budget_seconds=0,
            fetch=lambda item: pytest.fail("an outstanding Discovery call must block Shadow"),
            clock=clock.now,
            sleep=clock.sleep,
        )
    assert result.provider_call_count == 0
    clock.sleep(61)
    with Checkpoint.locked(tmp_path) as state:
        recovered = collect_paced(
            state,
            (row,),
            anchor_digest="anchor",
            request_limit=1,
            wait_budget_seconds=0,
            fetch=lambda item: observation(item, clock.now()),
            clock=clock.now,
            sleep=clock.sleep,
        )
    assert recovered.provider_call_count == 1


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
    assert result.provider_call_count == 7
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


def test_discovery_429_blocks_shadow_and_shadow_429_blocks_discovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = Clock()
    discovery_ledger = CapacityLedger(
        CandidateRegistryRepository(tmp_path / "discovery.sqlite"),
        load_capacity_inventory(),
        clock=clock.now,
        sleeper=clock.sleep,
        max_wait_seconds=60,
    )
    discovery = CoinGeckoDiscoveryProvider(ledger=discovery_ledger, max_attempts=1, sleeper=clock.sleep)
    discovery_requests = []
    shadow_requests = []

    def reject_discovery(*_args: object, **_kwargs: object) -> None:
        discovery_requests.append(clock.now())
        headers = Message()
        headers["Retry-After"] = "75"
        raise urllib.error.HTTPError(
            "https://api.coingecko.com/api/v3/coins/list", 429, "Too Many Requests", headers, None
        )

    def reject_shadow(_: MarketBinding) -> ContractObservation:
        shadow_requests.append(clock.now())
        raise CoinGeckoHTTPError(429, "Too Many Requests", retry_after=180)

    monkeypatch.setattr("hunter.discovery.providers.urllib.request.urlopen", reject_discovery)
    with pytest.raises(ProviderUnavailableError, match="HTTP 429"):
        discovery.enumerate_universe()
    with Checkpoint.locked(tmp_path) as state:
        stopped = collect_paced(
            state,
            (binding(1),),
            anchor_digest="anchor",
            request_limit=1,
            wait_budget_seconds=0,
            fetch=reject_shadow,
            clock=clock.now,
            sleep=clock.sleep,
        )
        assert stopped.provider_call_count == 0
        assert stopped.next_allowed_at == (START + timedelta(seconds=75)).isoformat()
        clock.sleep(75)
        next_call = collect_paced(
            state,
            (binding(1),),
            anchor_digest="anchor",
            request_limit=1,
            wait_budget_seconds=0,
            fetch=reject_shadow,
            clock=clock.now,
            sleep=clock.sleep,
        )
    assert next_call.provider_call_count == 1
    assert next_call.next_allowed_at == (START + timedelta(seconds=255)).isoformat()
    with pytest.raises(ProviderUnavailableError, match="capacity budget"):
        discovery.enumerate_universe()
    assert discovery_requests == [START]
    assert shadow_requests == [START + timedelta(seconds=75)]
    assert discovery_ledger.summary()["totals"]["throttles"] == 2


def test_atomic_claim_across_distinct_repository_connections(tmp_path: Path) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from hunter.discovery.capacity import CapacityBudgetExhausted

    clock = Clock()
    first = _ledger(tmp_path, clock.now, clock.sleep)
    second = _ledger(tmp_path, clock.now, clock.sleep)
    barrier = Barrier(2)

    def try_reserve(ledger, endpoint):
        barrier.wait()
        try:
            ledger.reserve("coingecko", endpoint, "https://api.coingecko.com/api/v3", wait_seconds=0)
        except CapacityBudgetExhausted:
            return False
        return True

    with ThreadPoolExecutor(max_workers=2) as pool:
        a = pool.submit(try_reserve, first, "coins_markets")
        b = pool.submit(try_reserve, second, "coins_contract")
        assert sorted((a.result(), b.result())) == [False, True]
    assert first.summary()["totals"]["requests"] == 1


@pytest.mark.parametrize("negative", ["http-404", "unverifiable"])
def test_failed_contract_rotates_past_restart_under_single_call_budget(tmp_path, negative):
    clock = Clock()
    rows = (binding(1), binding(2))
    attempted = []

    def fetch(row):
        attempted.append(row)
        if row == rows[0]:
            if negative == "http-404":
                raise CoinGeckoHTTPError(404, "not found")
            return observation(rows[1], clock.now())
        return observation(row, clock.now())

    def collect(anchor_digest):
        with Checkpoint.locked(tmp_path) as state:
            return collect_paced(
                state,
                rows,
                clock=clock.now,
                sleep=clock.sleep,
                fetch=fetch,
                anchor_digest=anchor_digest,
                request_limit=1,
                wait_budget_seconds=20,
            )

    assert not collect("anchor-1").observations
    second = collect("anchor-1")
    assert tuple(item.binding for item in second.observations) == (rows[1],)
    assert attempted == list(rows)
    assert collect("anchor-1").errors  # An unsuccessful lookup was not cached as evidence.
    assert attempted[-1] == rows[0]
    assert not collect("anchor-2").observations  # New authorization discards old cursor and evidence.
    assert attempted[-1] == rows[0]


@pytest.mark.parametrize("phase", ["connect", "read"])
def test_transport_timeout_completes_shared_reservation_and_continues(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, phase: str
) -> None:
    clock = Clock()
    first, second = binding(1), binding(2)
    calls = []

    class Response:
        def __init__(self, row: MarketBinding) -> None:
            self.row = row

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return None

        def read(self) -> bytes:
            if self.row == first:
                raise TimeoutError("read timed out")
            return observation(self.row, clock.now()).response_json.encode("utf-8")

    def open_url(request, *, timeout):
        row = first if request.full_url.endswith(first.address) else second
        calls.append((row, clock.now()))
        if row == first and phase == "connect":
            raise TimeoutError("connection timed out")
        return Response(row)

    monkeypatch.setattr("urllib.request.urlopen", open_url)
    client = CoinGeckoClient(CoinGeckoProviderConfig())

    def fetch(row: MarketBinding) -> ContractObservation:
        payload = client.get_json(f"/coins/{row.platform}/contract/{row.address}", {})
        return ContractObservation(row, clock.now(), json.dumps(payload))

    ledger = _ledger(tmp_path, clock.now, clock.sleep)
    with Checkpoint.locked(tmp_path) as state:
        result = _collect_paced(
            state,
            (first, second),
            anchor_digest="anchor",
            fetch=fetch,
            request_limit=2,
            wait_budget_seconds=20,
            clock=clock.now,
            ledger=ledger,
        )

    assert result.provider_call_count == 2
    assert result.errors == {first.entity: "provider-unavailable"}
    assert tuple(item.binding for item in result.observations) == (second,)
    assert result.remaining == 1
    assert calls == [(first, START), (second, START + PACE)]
    assert ledger.summary()["totals"]["failures"] == 1
    assert ledger.coingecko_not_before() == START + 2 * PACE


def test_native_batch_uses_one_attempt_and_checkpoint_with_contracts(tmp_path):
    import sqlite3

    clock = Clock()
    native = tuple(
        MarketBinding(
            f"economic:{i}",
            f"candidate:{i}",
            "a" * 64,
            'native:{"chain_id":1,"native":"TEST"}',
            "native-market",
            f"native-{i}",
            "b" * 64,
        )
        for i in (2, 3)
    )
    calls = []

    def fetch_native(rows):
        calls.append(("markets", clock.now(), len(rows)))
        return tuple(
            ContractObservation(
                b,
                clock.now(),
                json.dumps(
                    {
                        "id": b.address,
                        "symbol": "same-display-label",
                        "name": "Native",
                        "current_price": 1,
                        "market_cap": 9,
                        "total_volume": 8,
                        "market_cap_rank": 1,
                        "last_updated": (clock.now() - timedelta(minutes=1)).isoformat(),
                    }
                ),
            )
            for b in rows
        )

    def fetch_contract(row):
        calls.append(("contract", clock.now(), 1))
        return observation(row, clock.now())

    args = dict(
        anchor_digest="anchor-1",
        fetch=fetch_contract,
        fetch_native=fetch_native,
        request_limit=1,
        clock=clock.now,
        sleep=clock.sleep,
        wait_budget_seconds=20,
    )
    rows = (native[0], binding(1), native[1])
    with Checkpoint.locked(tmp_path) as state:
        first = collect_paced(state, rows, **args)
    assert first.observations == fetch_native(native)
    calls.pop()
    with Checkpoint.locked(tmp_path) as state:
        second = collect_paced(state, rows, **args)
    assert second.reused_count == 2 and second.remaining == 0
    assert calls == [("markets", START, 2), ("contract", START + PACE, 1)]
    with sqlite3.connect(tmp_path / "discovery.sqlite") as db:
        assert db.execute(
            "SELECT endpoint, batch_size, quota_key FROM capacity_requests ORDER BY attempted_at"
        ).fetchall() == [("coins_markets", 2, "coingecko_keyless"), ("coins_contract", None, "coingecko_keyless")]


@pytest.mark.parametrize("request_limit", [1, 2])
def test_native_batch_limit_makes_progress_with_51_bindings(tmp_path, request_limit):
    clock = Clock()
    calls = []

    class Transport:
        def get_json(self, path, params):
            assert path == "/coins/markets"
            ids = params["ids"].split(",")
            assert len(ids) == params["per_page"]
            calls.append((clock.now(), tuple(ids)))
            return [
                {
                    "id": coin_id,
                    "symbol": "test",
                    "name": "Native",
                    "current_price": 1,
                    "market_cap": 9,
                    "total_volume": 8,
                    "market_cap_rank": 1,
                    "last_updated": (clock.now() - timedelta(minutes=1)).isoformat(),
                }
                for coin_id in ids
            ]

    provider = CoinGeckoProvider(CoinGeckoProviderConfig(min_interval_seconds=0), transport=Transport())
    bindings = tuple(
        MarketBinding(
            f"economic:{i}",
            f"candidate:{i}",
            "a" * 64,
            'native:{"chain_id":1,"native":"TEST"}',
            "native-market",
            f"native-{i:02d}",
            "b" * 64,
        )
        for i in range(51)
    )

    def fetch_native(rows):
        payload = provider.native_market_response(tuple(row.address for row in rows))
        return tuple(
            ContractObservation(b, clock.now(), json.dumps(data)) for b, data in zip(rows, payload, strict=True)
        )

    def unexpected_contract(row):
        pytest.fail(f"unexpected contract request: {row}")

    args = dict(
        anchor_digest="anchor-1",
        fetch=unexpected_contract,
        fetch_native=fetch_native,
        request_limit=request_limit,
        clock=clock.now,
        sleep=clock.sleep,
        wait_budget_seconds=20,
    )
    with Checkpoint.locked(tmp_path) as state:
        result = collect_paced(state, bindings, **args)
    assert result.provider_call_count == request_limit
    if request_limit == 1:
        assert result.remaining == 1
        with Checkpoint.locked(tmp_path) as state:
            result = collect_paced(state, bindings, **args)
        assert result.reused_count == 50 and result.provider_call_count == 1
    assert result.remaining == 0
    assert tuple(item.binding for item in result.observations) == bindings
    assert calls == [
        (START, tuple(row.address for row in bindings[:50])),
        (START + PACE, (bindings[50].address,)),
    ]


@pytest.mark.parametrize(("status", "accept"), [(200, True), (1300, False)])
def test_shadow_transport_does_not_confuse_status_with_batch_size(monkeypatch, status, accept):
    from io import BytesIO

    class Response(BytesIO):
        def geturl(self):
            return "https://api.coingecko.com/api/v3/coins/markets?per_page=13"

    response = Response(b"[]")
    response.status = status
    calls = []

    class Opener:
        def open(self, request, **kwargs):
            calls.append(request.full_url)
            return response

    def build(handler):
        assert handler.redirect_request(None, None, 302, "", None, "https://other.invalid") is None
        return Opener()

    monkeypatch.setattr("urllib.request.build_opener", build)
    client = CoinGeckoClient(CoinGeckoProviderConfig(strict_shadow_transport=True))
    if accept:
        assert client.get_json("/coins/markets", {"per_page": 13}) == []
    else:
        with pytest.raises(ProviderUnavailableError, match="origin or status"):
            client.get_json("/coins/markets", {"per_page": 13})
    assert len(calls) == 1
