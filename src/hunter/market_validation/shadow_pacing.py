"""Durable, single-lane pacing and fresh checkpoint reuse for CoinGecko Shadow."""

from __future__ import annotations

import fcntl
import json
import math
import os
import stat
import tempfile
import time
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import IO, Any

from hunter.acquisition.exceptions import ProviderUnavailableError
from hunter.acquisition.providers.coingecko import CoinGeckoHTTPError
from hunter.market_validation.shadow_market_binding import ContractObservation, MarketBinding, _market_raw

# About five keyless calls per minute, without bursts or a sixth at the window boundary.
KEYLESS_TARGET_CALLS_PER_MINUTE = 5
MIN_INTERVAL_SECONDS = 60 / KEYLESS_TARGET_CALLS_PER_MINUTE + 0.1
_FIRST_429_COOLDOWN_SECONDS = 60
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
        self.not_before = 0.0
        self.in_flight = False
        self.consecutive_429 = 0
        self.anchor = ""
        self.observations: dict[MarketBinding, ContractObservation] = {}
        try:
            stream = _local_open(path, os.O_RDONLY)
        except FileNotFoundError:
            return
        with stream:
            doc = json.load(stream)
        if doc["version"] != 1:
            raise ValueError("unexpected Shadow collection state version")
        self.not_before = float(doc["not_before"])
        if not math.isfinite(self.not_before) or self.not_before < 0:
            raise ValueError("invalid Shadow cooldown")
        self.in_flight = doc.get("in_flight", False)
        if type(self.in_flight) is not bool:
            raise ValueError("invalid Shadow request reservation")
        self.consecutive_429 = doc.get("consecutive_429", 0)
        if type(self.consecutive_429) is not int or not 0 <= self.consecutive_429 <= 5:
            raise ValueError("invalid Shadow throttle backoff")
        self.anchor = str(doc["anchor"])
        rows = decode_observations(doc["observations"])
        self.observations = {item.binding: item for item in rows}
        if len(rows) != len(self.observations):
            raise ValueError("duplicate Shadow checkpoint row")

    def save(self) -> None:
        payload = {
            "version": 1,
            "anchor": self.anchor,
            "not_before": self.not_before,
            "in_flight": self.in_flight,
            "consecutive_429": self.consecutive_429,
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
    requests_sent: int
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
    wait_budget_seconds: int,
    seed: tuple[ContractObservation, ...] = (),
    clock: Callable[[], datetime] = _utcnow,
    sleep: Callable[[float], None] = time.sleep,
) -> Collection:
    if not 1 <= request_limit <= 50 or not 0 <= wait_budget_seconds <= _MAX_RUN_WAIT:
        raise ValueError("invalid Shadow request or wait budget")
    if len(set(bindings)) != len(bindings):
        raise ValueError("duplicate authorized contract binding")
    allowed = set(bindings)
    now = clock()
    deadline = now.timestamp() + wait_budget_seconds
    if checkpoint.in_flight:
        # A previous holder died after reserving; the last send time is unknown.
        checkpoint.not_before = max(checkpoint.not_before, now.timestamp() + MIN_INTERVAL_SECONDS)
        checkpoint.in_flight = False
    if checkpoint.anchor != anchor_digest:
        # Cooldown is host/provider-wide; observations are Anchor-specific.
        checkpoint.anchor = anchor_digest
        checkpoint.observations.clear()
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
    checkpoint.save()
    sent = 0
    errors: dict[str, str] = {}
    rate_limit_events: list[dict[str, Any]] = []
    for binding in bindings:
        if binding in checkpoint.observations:
            continue
        rate_retries = 0
        while sent < request_limit:
            now_epoch = clock().timestamp()
            delay = checkpoint.not_before - now_epoch
            if delay > 0:
                if checkpoint.not_before > deadline:
                    break
                sleep(delay)
                # Interrupted/early sleep must not permit an early request.
                if clock().timestamp() < checkpoint.not_before:
                    break
                continue
            if sent and now_epoch > deadline:
                break
            # Reserve before I/O, so a crash cannot reset the next start time.
            checkpoint.not_before = now_epoch + MIN_INTERVAL_SECONDS
            checkpoint.in_flight = True
            checkpoint.save()
            sent += 1
            send_started = clock().timestamp()
            try:
                item = fetch(binding)
                checkpoint.consecutive_429 = 0
                if item.binding != binding or not _usable(item, clock()):
                    errors[binding.entity] = "unverifiable-market-observation"
                    break
                checkpoint.observations[binding] = item
                errors.pop(binding.entity, None)
                break
            except CoinGeckoHTTPError as exc:
                errors[binding.entity] = f"http-{exc.status_code}"
                if exc.status_code != 429:
                    break
                checkpoint.consecutive_429 = min(checkpoint.consecutive_429 + 1, 5)
                fallback = _FIRST_429_COOLDOWN_SECONDS * 2 ** (checkpoint.consecutive_429 - 1)
                retry_after = exc.retry_after
                if retry_after is not None and (not math.isfinite(retry_after) or retry_after < 0):
                    retry_after = None
                duration = max(fallback, retry_after or 0)
                hit_at = clock()
                checkpoint.not_before = max(checkpoint.not_before, hit_at.timestamp() + duration)
                rate_limit_events.append(
                    {
                        "entity": binding.entity,
                        "occurred_at": hit_at.isoformat(),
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
                # A bounded retry stays on the same contract; it never restarts the batch.
            except (ProviderUnavailableError, ValueError):
                errors[binding.entity] = "provider-unavailable"
                break
            finally:
                checkpoint.not_before = max(checkpoint.not_before, send_started + MIN_INTERVAL_SECONDS)
                checkpoint.in_flight = False
                checkpoint.save()
        if sent >= request_limit or checkpoint.not_before > deadline or rate_retries and binding.entity in errors:
            break
    remaining = len(bindings) - len(checkpoint.observations)
    next_allowed_at = None
    if remaining and checkpoint.not_before:
        next_allowed_at = datetime.fromtimestamp(checkpoint.not_before, tz=UTC).isoformat()
    return Collection(
        tuple(checkpoint.observations[b] for b in bindings if b in checkpoint.observations),
        errors,
        reused_count,
        sent,
        remaining,
        next_allowed_at,
        tuple(rate_limit_events),
    )
