"""Durable, single-lane pacing and fresh checkpoint reuse for CoinGecko Shadow."""

from __future__ import annotations

import fcntl
import json
import math
import os
import stat
import tempfile
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from itertools import islice
from pathlib import Path
from typing import IO, Any
from urllib.parse import urlencode

from hunter.acquisition.exceptions import ProviderUnavailableError
from hunter.acquisition.providers.coingecko import COINGECKO_NATIVE_MARKET_BATCH_LIMIT, CoinGeckoHTTPError
from hunter.discovery.capacity import CapacityBudgetExhausted, CapacityLedger
from hunter.market_validation.shadow_market_binding import (
    _MARKET_URL,
    _NATIVE_MARKETS,
    ContractObservation,
    MarketBinding,
    _market_raw,
)

_MAX_RUN_WAIT = 300


def _utcnow() -> datetime:
    return datetime.now(UTC)


def _local_open(path: Path, flags: int) -> IO[str]:
    fd = os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        os.close(fd)
        raise ValueError("Shadow collection state must be a private regular file owned by the operator")
    return os.fdopen(fd, "r+" if flags & os.O_RDWR else "r", encoding="utf-8")


class Checkpoint:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.anchor = ""
        self.last_attempted: MarketBinding | None = None
        self.observations: dict[MarketBinding, ContractObservation] = {}
        try:
            stream = _local_open(path, os.O_RDONLY)
        except FileNotFoundError:
            return
        with stream:
            doc = json.load(stream)
        if doc["version"] != 1:
            raise ValueError("unexpected Shadow collection state version")
        self.anchor = str(doc["anchor"])
        if doc.get("last_attempted") is not None:
            self.last_attempted = MarketBinding(**doc["last_attempted"])
        rows = decode_observations(doc["observations"])
        self.observations = {item.binding: item for item in rows}
        if len(rows) != len(self.observations):
            raise ValueError("duplicate Shadow checkpoint row")

    def save(self) -> None:
        payload = {
            "version": 1,
            "anchor": self.anchor,
            "last_attempted": asdict(self.last_attempted) if self.last_attempted is not None else None,
            "observations": [asdict(item) for item in self.observations.values()],
        }
        fd, name = tempfile.mkstemp(prefix=".collection-", dir=self.path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as file:
                json.dump(payload, file, default=str, sort_keys=True, allow_nan=False)
                file.flush()
                os.fsync(file.fileno())
            os.replace(name, self.path)
            dir_fd = os.open(self.path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        finally:
            Path(name).unlink(missing_ok=True)

    @classmethod
    @contextmanager
    def locked(cls, directory: Path) -> Iterator[Checkpoint]:
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        if directory.is_symlink() or directory.stat().st_uid != os.getuid():
            raise ValueError("untrusted Shadow collection checkpoint directory")
        if directory.stat().st_mode & 0o022:
            raise ValueError("Shadow collection checkpoint directory is writable by other users")
        with _local_open(directory / ".coingecko-collection.lock", os.O_CREAT | os.O_RDWR) as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise ValueError("another Shadow CoinGecko collector already holds the lane") from exc
            yield cls(directory / ".coingecko-collection.json")


def decode_observations(rows: list[dict[str, Any]]) -> tuple[ContractObservation, ...]:
    return tuple(
        ContractObservation(
            MarketBinding(**row["binding"]), datetime.fromisoformat(row["received"]), row["response_json"]
        )
        for row in rows
    )


def _usable(item: ContractObservation, at: datetime) -> bool:
    try:
        # Keep a buffer so a response does not expire during our bounded wait.
        _market_raw(item, at)
        _market_raw(item, at + timedelta(seconds=_MAX_RUN_WAIT))
    except (ValueError, KeyError, TypeError, AttributeError, OverflowError):
        return False
    return True


@dataclass(frozen=True)
class Collection:
    observations: tuple[ContractObservation, ...]
    errors: dict[str, str]
    reused_count: int
    provider_call_count: int
    remaining: int
    next_allowed_at: str | None
    rate_limit_events: tuple[dict[str, Any], ...]


def collect_paced(
    checkpoint: Checkpoint,
    bindings: tuple[MarketBinding, ...],
    *,
    anchor_digest: str,
    fetch: Callable[[MarketBinding], ContractObservation],
    request_limit: int,
    fetch_native: Callable[[tuple[MarketBinding, ...]], tuple[ContractObservation, ...]] | None = None,
    wait_budget_seconds: int,
    seed: tuple[ContractObservation, ...] = (),
    clock: Callable[[], datetime] = _utcnow,
    ledger: CapacityLedger,
) -> Collection:
    ledger.require_shared_coingecko_quota()
    if not 1 <= request_limit <= 50 or not 0 <= wait_budget_seconds <= _MAX_RUN_WAIT:
        raise ValueError("invalid Shadow request or wait budget")
    if len(set(bindings)) != len(bindings):
        raise ValueError("duplicate authorized contract binding")
    allowed = set(bindings)
    now = clock()
    deadline = now.timestamp() + wait_budget_seconds
    if checkpoint.anchor != anchor_digest:
        checkpoint.anchor = anchor_digest
        checkpoint.observations.clear()
        checkpoint.last_attempted = None
    rows = Counter(item.binding for item in seed)
    if any(n != 1 for n in rows.values()):
        raise ValueError("duplicate response in previous Shadow snapshot")
    checkpoint.observations = {
        binding: item for binding, item in checkpoint.observations.items() if binding in allowed and _usable(item, now)
    }
    for item in seed:
        if item.binding in allowed and _usable(item, now):
            cached = checkpoint.observations.get(item.binding)
            if cached is None or cached.received < item.received:
                checkpoint.observations[item.binding] = item
    reused_count = len(checkpoint.observations)
    cursor = checkpoint.last_attempted
    if cursor is not None and cursor in allowed:
        start = bindings.index(cursor) + 1
        scheduled = bindings[start:] + bindings[:start]
    else:
        checkpoint.last_attempted = None
        scheduled = bindings
    checkpoint.save()
    sent = 0
    native_pending = (b for b in scheduled if b.platform == _NATIVE_MARKETS and b not in checkpoint.observations)
    native_grouped: set[MarketBinding] = set()
    errors: dict[str, str] = {}
    rate_limit_events: list[dict[str, Any]] = []
    deferred = False
    retry_at = None
    for binding in scheduled:
        if binding in checkpoint.observations:
            continue
        native = binding.platform == _NATIVE_MARKETS
        group = (binding,)
        if native:
            if binding in native_grouped:
                continue
            if fetch_native is None:
                raise ValueError("native market collector not configured")
            group = tuple(islice(native_pending, COINGECKO_NATIVE_MARKET_BATCH_LIMIT))
            # Do not retry omitted members later in this run; the checkpoint leaves them eligible on resume.
            native_grouped.update(group)
        endpoint = "coins_markets" if native else "coins_contract"
        url = (
            _MARKET_URL
            + "?"
            + urlencode(
                {
                    "ids": ",".join(sorted(b.address for b in group)),
                    "vs_currency": "usd",
                    "per_page": len(group),
                    "page": 1,
                    "sparkline": "false",
                }
            )
            if native
            else f"https://api.coingecko.com/api/v3/coins/{binding.platform}/contract/{binding.address}"
        )
        rate_retries = 0
        while sent < request_limit:
            now_epoch = clock().timestamp()
            if sent and now_epoch > deadline:
                deferred = True
                break
            try:
                slot = ledger.reserve(
                    "coingecko",
                    endpoint,
                    url,
                    **({"batch_size": len(group)} if native else {}),
                    retry=rate_retries > 0,
                    wait_seconds=max(0.0, deadline - now_epoch),
                )
            except CapacityBudgetExhausted as exc:
                deferred = True
                retry_at = exc.retry_at
                break
            sent += 1
            # A reserved attempt advances fairness even if the lookup has no usable observation.
            checkpoint.last_attempted = binding
            checkpoint.save()
            try:
                returned = fetch_native(group) if native and fetch_native is not None else (fetch(binding),)
                returned_by_binding = {item.binding: item for item in returned}
                if len(returned_by_binding) != len(returned) or returned_by_binding.keys() - set(group):
                    raise ValueError("provider returned a duplicate or unauthorized binding")
                ledger.complete(slot.reservation_id, status_code=200, outcome="success")
                for requested in group:
                    item = returned_by_binding.get(requested)
                    if item is None or not _usable(item, clock()):
                        errors[requested.entity] = "unverifiable-market-observation"
                        continue
                    checkpoint.observations[requested] = item
                    errors.pop(requested.entity, None)
                checkpoint.save()
                break
            except CoinGeckoHTTPError as exc:
                errors.update({b.entity: f"http-{exc.status_code}" for b in group})
                retry_after = exc.retry_after
                if retry_after is not None and (not math.isfinite(retry_after) or retry_after < 0):
                    retry_after = None
                duration = ledger.complete(
                    slot.reservation_id,
                    status_code=exc.status_code,
                    outcome="throttled" if exc.status_code == 429 else "failure",
                    retry_after_seconds=retry_after,
                )
                if exc.status_code != 429:
                    break
                rate_limit_events.append(
                    {
                        "entity": binding.entity,
                        "occurred_at": clock().isoformat(),
                        "http_status": 429,
                        "request_number": sent,
                        "retry_after_seconds": retry_after,
                        "policy_wait_seconds": duration,
                        "provider_quota_headers": exc.quota_headers,
                    }
                )
                rate_retries += 1
                if rate_retries >= 2:
                    break
            except (ProviderUnavailableError, ValueError):
                ledger.complete(slot.reservation_id, outcome="failure")
                errors.update({b.entity: "provider-unavailable" for b in group})
                break
        if sent >= request_limit or deferred or (rate_retries and binding.entity in errors):
            break
    remaining = len(bindings) - len(checkpoint.observations)
    next_allowed = (ledger.coingecko_not_before() or retry_at) if remaining else None
    next_allowed_at = next_allowed.isoformat() if next_allowed else None
    return Collection(
        tuple(checkpoint.observations[b] for b in bindings if b in checkpoint.observations),
        errors,
        reused_count,
        sent,
        remaining,
        next_allowed_at,
        tuple(rate_limit_events),
    )
