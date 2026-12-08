from __future__ import annotations

import json
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from time import perf_counter
from typing import Any, Protocol

from hunter.onchain.models import ChainConfig, ProviderState


class EVMTransport(Protocol):
    def rpc(self, method: str, params: tuple[object, ...]) -> object:
        raise NotImplementedError


class EVMProviderUnavailable(Exception):
    def __init__(self, message: str, *, failure_type: str = "unavailable") -> None:
        super().__init__(message)
        self.failure_type = failure_type


class RpcAttemptBudgetExhausted(EVMProviderUnavailable):
    def __init__(self) -> None:
        super().__init__("rpc attempt budget exhausted", failure_type="local_budget_exhausted")


@dataclass(slots=True)
class RpcAttemptMeter:
    limit: int
    used: int = 0

    def charge(self) -> None:
        if self.used >= self.limit:
            raise RpcAttemptBudgetExhausted()
        self.used += 1


@dataclass(frozen=True, slots=True)
class ScannedLogRange:
    """One uncapped provider response per filter, not proof of chain completeness."""

    from_block: int
    to_block: int
    rows_by_stream: tuple[tuple[str, tuple[dict[str, Any], ...]], ...]


def scan_capped_log_ranges(
    read: Callable[[int, int, str], list[Any] | tuple[Any, ...]],
    *,
    from_block: int,
    to_block: int,
    max_block_range: int,
    result_cap: int,
    streams: tuple[str, ...],
    meter: RpcAttemptMeter,
) -> tuple[ScannedLogRange, ...]:
    """Partition an inclusive range; never declare partial or capped results successful.

    The caller binds each stream to a fixed address/topic filter and decodes one
    successful provider response per read (no internal retries). A provider error
    is not an empty response. This helper does not establish finality, source
    completeness, provenance, or economic attribution.
    """
    if (
        any(type(n) is not int for n in (from_block, to_block, max_block_range, result_cap))
        or not 0 <= from_block <= to_block
        or max_block_range < 1
        or result_cap < 1
        or not streams
        or any(not isinstance(stream, str) or not stream.strip() for stream in streams)
        or len(set(streams)) != len(streams)
    ):
        raise ValueError("invalid capped log scan scope")

    def invalid(message: str) -> EVMProviderUnavailable:
        return EVMProviderUnavailable(message, failure_type="invalid_response")

    def uint(value: object) -> int:
        if not isinstance(value, str) or not value.startswith("0x") or not value[2:]:
            raise invalid("invalid log position")
        if any(c not in "0123456789abcdefABCDEF" for c in value[2:]):
            raise invalid("invalid log position")
        return int(value, 16)

    def hash32(value: object) -> str:
        if not isinstance(value, str) or len(value) != 66 or not value.startswith("0x"):
            raise invalid("invalid log hash")
        uint(value)
        return value.lower()

    def scan(lo: int, hi: int) -> Iterator[ScannedLogRange]:
        complete: list[tuple[str, tuple[dict[str, Any], ...]]] = []
        block_hashes: dict[int, str] = {}
        event_ids: dict[tuple[int, int], dict[str, Any]] = {}
        for stream in streams:
            meter.charge()
            rows = read(lo, hi, stream)
            if not isinstance(rows, (list, tuple)):
                raise invalid("invalid log query response")
            if len(rows) >= result_cap:
                if lo == hi:
                    raise EVMProviderUnavailable("single block may be truncated", failure_type="truncated")
                mid = lo + (hi - lo) // 2
                yield from scan(lo, mid)
                yield from scan(mid + 1, hi)
                return
            seen: set[tuple[int, int]] = set()
            checked: list[dict[str, Any]] = []
            for item in rows:
                if not isinstance(item, dict) or item.get("removed", False) is not False:
                    raise invalid("invalid or removed log")
                height = uint(item.get("blockNumber"))
                index = uint(item.get("logIndex"))
                block_hash = hash32(item.get("blockHash"))
                hash32(item.get("transactionHash"))
                position = (height, index)
                if not lo <= height <= hi or position in seen:
                    raise invalid("out-of-range or duplicate log")
                if block_hashes.setdefault(height, block_hash) != block_hash:
                    raise invalid("conflicting block hash")
                if event_ids.setdefault(position, item) != item:
                    raise invalid("conflicting log identity")
                seen.add(position)
                checked.append(dict(item))
            complete.append((stream, tuple(checked)))
        yield ScannedLogRange(lo, hi, tuple(complete))

    return tuple(
        segment
        for start in range(from_block, to_block + 1, max_block_range)
        for segment in scan(start, min(start + max_block_range - 1, to_block))
    )


@dataclass
class UrlLibEVMTransport:
    endpoint: str
    timeout_seconds: int

    def rpc(self, method: str, params: tuple[object, ...]) -> object:
        payload = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": list(params)}).encode()
        request = urllib.request.Request(
            self.endpoint,
            data=payload,
            headers={"content-type": "application/json", "user-agent": "Project-Hunter/2.5 onchain-acquisition"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout_seconds) as response:
                raw = json.loads(response.read().decode("utf-8"))
        except TimeoutError as exc:
            raise EVMProviderUnavailable(str(exc), failure_type="timed_out") from exc
        except urllib.error.HTTPError as exc:
            if exc.code == 403:
                raise EVMProviderUnavailable(str(exc), failure_type="forbidden") from exc
            if exc.code == 429:
                raise EVMProviderUnavailable(str(exc), failure_type="rate_limited") from exc
            raise EVMProviderUnavailable(str(exc), failure_type="unavailable") from exc
        except (urllib.error.URLError, json.JSONDecodeError) as exc:
            raise EVMProviderUnavailable(str(exc), failure_type="invalid_response") from exc
        if raw.get("error"):
            raise EVMProviderUnavailable(str(raw["error"]), failure_type=_failure_type(str(raw["error"])))
        return raw.get("result")


class EVMJsonRpcAdapter:
    def __init__(
        self,
        config: ChainConfig,
        *,
        transport: EVMTransport | None = None,
        transport_factory: Callable[[str], EVMTransport] | None = None,
    ) -> None:
        self.config = config
        self._single_transport = transport
        self._transport_factory = transport_factory or (
            lambda endpoint: UrlLibEVMTransport(endpoint, config.timeout_seconds)
        )
        self._active_endpoint = config.rpc_endpoint
        self._cooldown_until: dict[str, datetime] = {}
        self._cooldown_failure_type: dict[str, str] = {}
        self._last_successful_provider: str | None = None
        self._last_successful_request: datetime | None = None
        self._request_meter: RpcAttemptMeter | None = None

    @property
    def provider(self) -> str:
        return "evm-json-rpc"

    @property
    def endpoint_identity(self) -> str:
        return endpoint_identity(self._active_endpoint)

    @property
    def request_meter(self) -> RpcAttemptMeter | None:
        return self._request_meter

    @contextmanager
    def request_budget(self, limit: int) -> Iterator[RpcAttemptMeter]:
        previous = self._request_meter
        if previous is None:
            meter = RpcAttemptMeter(limit)
        else:
            remaining = max(0, previous.limit - previous.used)
            meter = RpcAttemptMeter(previous.used + min(limit, remaining), used=previous.used)
        self._request_meter = meter
        try:
            yield meter
        finally:
            if previous is not None:
                previous.used = meter.used
            self._request_meter = previous

    def state(self) -> ProviderState:
        states = self.check_providers()
        healthy = next((state for state in states if state.status in {"healthy", "degraded"}), None)
        if healthy is not None:
            return healthy
        return (
            states[0]
            if states
            else _provider_state(self.config, self.provider, self.config.rpc_endpoint, "unavailable", "no providers")
        )

    def check_providers(self) -> tuple[ProviderState, ...]:
        return tuple(self._check_provider(endpoint) for endpoint in self._ordered_endpoints())

    def reset_cooldown(self) -> None:
        self._cooldown_until.clear()
        self._cooldown_failure_type.clear()

    def chain_id(self) -> int:
        result = self._rpc("eth_chainId", ())
        if not isinstance(result, str):
            raise EVMProviderUnavailable("eth_chainId returned invalid payload", failure_type="invalid_response")
        return int(result, 16)

    def latest_finalized_block(self) -> int:
        latest = self._rpc("eth_blockNumber", ())
        if not isinstance(latest, str):
            raise EVMProviderUnavailable("eth_blockNumber returned invalid payload", failure_type="invalid_response")
        return max(int(latest, 16) - self.config.finality_depth, 0)

    def finalized_block_number(self) -> int:
        result = self._rpc("eth_getBlockByNumber", ("finalized", False))
        if not isinstance(result, dict) or not isinstance(result.get("number"), str):
            raise EVMProviderUnavailable("finalized block is unavailable", failure_type="invalid_response")
        return int(str(result["number"]), 16)

    def block(self, number: int) -> dict[str, Any]:
        result = self._rpc("eth_getBlockByNumber", (hex(number), False))
        if not isinstance(result, dict):
            raise EVMProviderUnavailable("eth_getBlockByNumber returned no block", failure_type="invalid_response")
        return result

    def transaction_receipt(self, tx: str) -> dict[str, Any]:
        result = self._rpc("eth_getTransactionReceipt", (tx,))
        if not isinstance(result, dict):
            raise EVMProviderUnavailable("missing transaction receipt", failure_type="invalid_response")
        return result

    def corroborating_receipts(
        self, tx: str, *, exclude: tuple[str, ...], max_results: int | None = None
    ) -> tuple[tuple[str, dict[str, Any]], ...]:
        results: list[tuple[str, dict[str, Any]]] = []
        seen = set(exclude)
        for endpoint in self._ordered_endpoints():
            if max_results is not None and len(results) >= max_results:
                break
            name = endpoint_identity(endpoint)
            if name in seen:
                continue
            seen.add(name)
            cooldown = self._cooldown_until.get(endpoint)
            if cooldown and cooldown > datetime.now(UTC):
                continue
            try:
                if self._rpc_endpoint(endpoint, "eth_chainId", ()) != hex(self.config.chain_id):
                    continue
                receipt = self._rpc_endpoint(endpoint, "eth_getTransactionReceipt", (tx,))
                if isinstance(receipt, dict):
                    results.append((name, receipt))
            except RpcAttemptBudgetExhausted:
                raise
            except EVMProviderUnavailable:
                continue
        return tuple(results)

    def block_timestamp(self, number: int) -> datetime:
        block = self.block(number)
        timestamp = int(str(block["timestamp"]), 16)
        return datetime.fromtimestamp(timestamp, tz=UTC)

    def native_balance(self, address: str, block_number: int) -> int:
        result = self._rpc("eth_getBalance", (address, hex(block_number)))
        if not isinstance(result, str):
            raise EVMProviderUnavailable("eth_getBalance returned invalid payload", failure_type="invalid_response")
        return int(result, 16)

    def code(self, address: str, block_number: int) -> str:
        result = self._rpc("eth_getCode", (address, hex(block_number)))
        if not isinstance(result, str):
            raise EVMProviderUnavailable("eth_getCode returned invalid payload", failure_type="invalid_response")
        return result.lower()

    def contract_call(self, address: str, data: str, block_number: int) -> str:
        result = self._rpc("eth_call", ({"to": address, "data": data}, hex(block_number)))
        if not isinstance(result, str):
            raise EVMProviderUnavailable("eth_call returned invalid payload", failure_type="invalid_response")
        return result.lower()

    def logs(
        self, *, address: str | None, from_block: int, to_block: int, topics: tuple[str | None, ...]
    ) -> tuple[dict[str, Any], ...]:
        if to_block - from_block + 1 > self.config.max_block_range:
            raise EVMProviderUnavailable(
                "requested block range exceeds configured maximum", failure_type="invalid_response"
            )
        result = self._rpc(
            "eth_getLogs",
            (
                {
                    "fromBlock": hex(from_block),
                    "toBlock": hex(to_block),
                    **({"address": address} if address else {}),
                    "topics": list(topics),
                },
            ),
        )
        if not isinstance(result, list) or not all(isinstance(item, dict) for item in result):
            raise EVMProviderUnavailable("eth_getLogs returned invalid payload", failure_type="invalid_response")
        return tuple(result)

    def _check_provider(self, endpoint: str) -> ProviderState:
        now = datetime.now(tz=UTC)
        cooldown = self._cooldown_until.get(endpoint)
        if cooldown and cooldown > now:
            failure_type = self._cooldown_failure_type.get(endpoint, "rate_limited")
            return _provider_state(
                self.config,
                self.provider,
                endpoint,
                _status(failure_type),
                "provider in cooldown",
                failure_type=failure_type,
                cooldown_until=cooldown,
                last_successful_request=(
                    self._last_successful_request if endpoint == self._last_successful_provider else None
                ),
            )
        started = perf_counter()
        try:
            chain_id = self._rpc_endpoint(endpoint, "eth_chainId", ())
            latest = self._rpc_endpoint(endpoint, "eth_blockNumber", ())
        except RpcAttemptBudgetExhausted:
            raise
        except EVMProviderUnavailable as exc:
            cooldown_until = _cooldown(now, exc.failure_type)
            if cooldown_until is not None:
                self._cooldown_until[endpoint] = cooldown_until
                self._cooldown_failure_type[endpoint] = exc.failure_type
            return ProviderState(
                chain_id=self.config.chain_id,
                network=self.config.network,
                provider=self.provider,
                endpoint_identity=endpoint_identity(endpoint),
                status=_status(exc.failure_type),
                message=str(exc),
                checked_at=now,
                latency_ms=int((perf_counter() - started) * 1000),
                failure_type=exc.failure_type,
                cooldown_until=cooldown_until,
            )
        latency = int((perf_counter() - started) * 1000)
        if not isinstance(chain_id, str) or not isinstance(latest, str):
            return _provider_state(
                self.config,
                self.provider,
                endpoint,
                "invalid_response",
                "invalid health-check payload",
                latency_ms=latency,
            )
        chain_id_int = int(chain_id, 16)
        latest_int = int(latest, 16)
        if chain_id_int != self.config.chain_id:
            return _provider_state(
                self.config,
                self.provider,
                endpoint,
                "wrong_chain",
                f"expected chain {self.config.chain_id}, got {chain_id_int}",
                latency_ms=latency,
                latest_block=latest_int,
                chain_id_response=chain_id_int,
                failure_type="wrong_chain",
            )
        self._last_successful_provider = endpoint
        self._last_successful_request = now
        return ProviderState(
            chain_id=self.config.chain_id,
            network=self.config.network,
            provider=self.provider,
            endpoint_identity=endpoint_identity(endpoint),
            status="healthy",
            message="latest finalized block available",
            checked_at=now,
            latency_ms=latency,
            latest_block=max(latest_int - self.config.finality_depth, 0),
            chain_id_response=chain_id_int,
            capabilities=("latest_block", "native_balance", "logs"),
            last_successful_request=now,
        )

    def _rpc(self, method: str, params: tuple[object, ...]) -> object:
        errors: list[Exception] = []
        for endpoint in self._ordered_endpoints():
            cooldown = self._cooldown_until.get(endpoint)
            if cooldown and cooldown > datetime.now(tz=UTC):
                continue
            try:
                result = self._rpc_endpoint(endpoint, method, params)
                self._active_endpoint = endpoint
                self._last_successful_provider = endpoint
                self._last_successful_request = datetime.now(tz=UTC)
                return result
            except RpcAttemptBudgetExhausted:
                raise
            except EVMProviderUnavailable as exc:
                errors.append(exc)
                cooldown_until = _cooldown(datetime.now(tz=UTC), exc.failure_type)
                if cooldown_until is not None:
                    self._cooldown_until[endpoint] = cooldown_until
                    self._cooldown_failure_type[endpoint] = exc.failure_type
        raise EVMProviderUnavailable(str(errors[-1]) if errors else "provider unavailable")

    def _rpc_endpoint(self, endpoint: str, method: str, params: tuple[object, ...]) -> object:
        errors: list[EVMProviderUnavailable] = []
        for attempt in range(self.config.retry_limit + 1):
            try:
                if self._request_meter is not None:
                    self._request_meter.charge()
                transport = self._single_transport or self._transport_factory(endpoint)
                return transport.rpc(method, params)
            except RpcAttemptBudgetExhausted:
                raise
            except EVMProviderUnavailable as exc:
                errors.append(exc)
                if attempt < self.config.retry_limit:
                    time.sleep(min(2**attempt, 2))
        raise errors[-1] if errors else EVMProviderUnavailable("provider unavailable")

    def _ordered_endpoints(self) -> tuple[str, ...]:
        return self.config.rpc_endpoints or (self.config.rpc_endpoint,)


def endpoint_identity(endpoint: str) -> str:
    value = endpoint.strip()
    parsed = urllib.parse.urlparse(value if "://" in value else f"//{value}")
    host = (parsed.hostname or value).lower()
    port = parsed.port
    return f"{host}:{port}" if port else host


def _provider_state(
    config: ChainConfig,
    provider: str,
    endpoint: str,
    status: str,
    message: str,
    *,
    latency_ms: int | None = None,
    latest_block: int | None = None,
    chain_id_response: int | None = None,
    failure_type: str | None = None,
    cooldown_until: datetime | None = None,
    last_successful_request: datetime | None = None,
) -> ProviderState:
    return ProviderState(
        chain_id=config.chain_id,
        network=config.network,
        provider=provider,
        endpoint_identity=endpoint_identity(endpoint),
        status=status,
        message=message,
        latency_ms=latency_ms,
        latest_block=latest_block,
        chain_id_response=chain_id_response,
        failure_type=failure_type,
        cooldown_until=cooldown_until,
        last_successful_request=last_successful_request,
    )


def _failure_type(message: str) -> str:
    lowered = message.lower()
    if "403" in lowered or "forbidden" in lowered:
        return "forbidden"
    if "429" in lowered or "rate" in lowered:
        return "rate_limited"
    if "timeout" in lowered or "timed out" in lowered:
        return "timed_out"
    if "chain" in lowered:
        return "wrong_chain"
    return "unavailable"


def _status(failure_type: str) -> str:
    if failure_type in {"forbidden", "rate_limited", "timed_out", "wrong_chain", "invalid_response"}:
        return failure_type
    return "unavailable"


def _cooldown(now: datetime, failure_type: str) -> datetime | None:
    if failure_type == "rate_limited":
        return now + timedelta(minutes=10)
    if failure_type in {"forbidden", "timed_out"}:
        return now + timedelta(minutes=5)
    return None
