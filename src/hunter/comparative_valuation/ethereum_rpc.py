"""Read-only Ethereum RPC transport for bounded, verifiable SKY token logs.

Raw transfers are observations, never automatically classified as economic burns.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import signal
import threading
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlparse
from urllib.request import HTTPRedirectHandler, Request, build_opener, urlopen

from hunter.onchain.adapters import RpcAttemptMeter
from hunter.value_capture.registry import ValueCaptureSourceRegistry

SKY_TOKEN = "0x56072c95faa701256059aa122697b133aded9279"
TRANSFER_TOPIC = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"


@dataclass(frozen=True)
class EthereumTransferObservation:
    tx_hash: str
    block_hash: str
    block_number: int
    log_index: int
    block_time: datetime
    from_address: str
    to_address: str
    raw_amount: int
    source_endpoint: str


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise ValueError("RPC redirects are not authorized")


@dataclass
class SkyRpcSession:
    """One bounded, paced allowance shared by both registered free RPC readers.

    Every attempted dispatch, including a failed transport, is metered. No
    automatic retries. Raw request/response evidence is local, not signed proof.
    """

    request_limit: int
    timeout_seconds: int
    deadline_seconds: int
    pace_seconds: float = 2.0
    meter: RpcAttemptMeter = field(init=False)
    started: float = field(default_factory=time.monotonic, init=False)
    last_dispatch: float | None = field(default=None, init=False)
    trace: list[dict[str, object]] = field(default_factory=list, init=False)
    raw_bytes: int = field(default=0, init=False)

    def __post_init__(self) -> None:
        if (
            type(self.request_limit) is not int
            or not 1 <= self.request_limit <= 5000
            or type(self.timeout_seconds) is not int
            or not 1 <= self.timeout_seconds <= 40
            or type(self.deadline_seconds) is not int
            or not 1 <= self.deadline_seconds <= 14400
            or not 0 <= self.pace_seconds <= 60
        ):
            raise ValueError("invalid bounded SKY RPC budget")
        self.meter = RpcAttemptMeter(self.request_limit)

    def reserve(self, method: str) -> float:
        if self.last_dispatch is not None:
            wait = max(0.0, self.pace_seconds - (time.monotonic() - self.last_dispatch))
        else:
            wait = 0.0
        remaining = self.deadline_seconds - (time.monotonic() - self.started)
        if remaining <= wait:
            raise TimeoutError("SKY acquisition deadline exhausted")
        self.meter.charge()
        if wait:
            time.sleep(wait)
        self.last_dispatch = time.monotonic()
        remaining = self.deadline_seconds - (self.last_dispatch - self.started)
        if remaining <= 0:
            raise TimeoutError("SKY acquisition deadline exhausted")
        return min(float(self.timeout_seconds), remaining)

    def dispatch(self, endpoint: str, method: str, payload: bytes) -> object:
        if self.raw_bytes >= 32 * 1024 * 1024:
            raise ValueError("RPC evidence byte budget exhausted")
        if threading.current_thread() is not threading.main_thread() or signal.getitimer(signal.ITIMER_REAL)[0] > 0:
            raise ValueError("bounded historical RPC requires exclusive main-thread wall deadline")
        timeout = self.reserve(method)
        record: dict[str, object] = {
            "endpoint": endpoint,
            "method": method,
            "request_b64": base64.b64encode(payload).decode("ascii"),
            "request_sha256": hashlib.sha256(payload).hexdigest(),
            "started_at": datetime.now(UTC).isoformat(),
        }
        previous = signal.getsignal(signal.SIGALRM)

        def expired(signum: int, frame: object) -> None:
            raise TimeoutError("SKY RPC wall deadline exhausted")

        signal.signal(signal.SIGALRM, expired)
        signal.setitimer(signal.ITIMER_REAL, timeout)
        try:
            request = Request(endpoint, data=payload, headers={"Content-Type": "application/json"}, method="POST")
            with build_opener(_NoRedirect()).open(request, timeout=timeout) as response:
                raw = response.read(min(4 * 1024 * 1024, 32 * 1024 * 1024 - self.raw_bytes) + 1)
            self.raw_bytes += len(raw)
            if len(raw) > 4 * 1024 * 1024 or self.raw_bytes > 32 * 1024 * 1024:
                raise ValueError("RPC response exceeds bounded evidence size")
            record["response_b64"] = base64.b64encode(raw).decode("ascii")
            record["response_sha256"] = hashlib.sha256(raw).hexdigest()
            value = json.loads(raw)
            if not isinstance(value, dict) or value.get("jsonrpc") != "2.0" or value.get("id") != 1:
                raise ValueError("invalid RPC response identity")
            if "error" in value or "result" not in value:
                raise ValueError("RPC returned an error or missing result")
            if time.monotonic() - self.started > self.deadline_seconds:
                raise TimeoutError("SKY acquisition deadline exhausted")
            record["status"] = "ok"
            return value["result"]
        except (ValueError, OSError, TimeoutError) as error:
            record["status"] = "failed"
            record["error_type"] = type(error).__name__
            if isinstance(error, HTTPError):
                record["http_status"] = error.code
                # Preserve the bounded response body on an HTTP error as evidence,
                # not as a successful JSON-RPC result.
                try:
                    raw = error.read(min(65536, max(0, 32 * 1024 * 1024 - self.raw_bytes)))
                    self.raw_bytes += len(raw)
                    record["response_b64"] = base64.b64encode(raw).decode("ascii")
                    record["response_sha256"] = hashlib.sha256(raw).hexdigest()
                except OSError:
                    record["response_unavailable"] = True
                finally:
                    error.close()
            raise
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, previous)
            record["finished_at"] = datetime.now(UTC).isoformat()
            self.trace.append(record)


class EthereumRpcReader:
    def __init__(self, endpoint: str | None = None, *, session: SkyRpcSession | None = None) -> None:
        endpoint = endpoint or os.environ.get("HUNTER_ETHEREUM_RPC_URL", "https://rpc.flashbots.net")
        registry_path = Path(__file__).resolve().parents[3] / "configs" / "value_capture_sources.yaml"
        registry = ValueCaptureSourceRegistry.from_yaml(registry_path)
        registry.require("verified-onchain-value-capture").authorize(
            endpoint=endpoint,
            parser_version="evm-value-capture-v1",
            capability="evidence:onchain_observation",
        )
        parsed = urlparse(endpoint)
        if parsed.username or parsed.password or parsed.fragment or parsed.query:
            raise ValueError("RPC endpoint must not contain credentials or query parameters")
        if session is not None and endpoint not in ("https://rpc.flashbots.net", "https://ethereum.publicnode.com"):
            raise ValueError("bounded historical scan requires registered keyless free RPC")
        self.session = session
        self.endpoint = endpoint
        self.source_endpoint = f"{parsed.scheme}://{parsed.hostname}"
        self.max_log_blocks = 10 if parsed.hostname == "eth-mainnet.g.alchemy.com" else 101

    def call(self, method: str, params: list[object]) -> object:
        if self.session is not None:
            payload = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
            return self.session.dispatch(self.endpoint, method, payload)
        request = Request(
            self.endpoint,
            data=json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urlopen(request, timeout=20) as response:
            result = json.load(response)
        if not isinstance(result, dict) or "error" in result or "result" not in result:
            raise ValueError(
                f"Ethereum RPC failed: {result.get('error') if isinstance(result, dict) else 'invalid response'}"
            )
        return result["result"]

    def finalized_block_number(self) -> int:
        """Use the finalized head, not the potentially inconsistent latest head."""
        if self.call("eth_chainId", []) != "0x1":
            raise ValueError("Ethereum mainnet chain ID mismatch")
        block = self.call("eth_getBlockByNumber", ["finalized", False])
        if not isinstance(block, dict) or not isinstance(block.get("number"), str):
            raise ValueError("missing finalized block")
        return int(block["number"], 16)

    def fetch_finalized_sky_transfers(self) -> tuple[EthereumTransferObservation, ...]:
        """Fetch a bounded finalized block; no economic classification implied."""
        number = self.finalized_block_number()
        return self.fetch_sky_transfers(from_block=number, to_block=number)

    def probe_log_range(self, *, block_number: int) -> bool:
        """Check actual log-query capability, not just reported finalized height."""
        if block_number < 0 or block_number > self.finalized_block_number():
            return False
        try:
            self.call(
                "eth_getLogs",
                [
                    {
                        "fromBlock": hex(block_number),
                        "toBlock": hex(block_number),
                        "address": SKY_TOKEN,
                        "topics": [TRANSFER_TOPIC],
                    }
                ],
            )
        except (ValueError, OSError, TimeoutError):
            return False
        return True

    def scan_finalized_sky_transfers(
        self, *, from_block: int, to_block: int, max_batches: int = 10
    ) -> tuple[EthereumTransferObservation, ...]:
        """Bounded deterministic historical scan; never treats transfers as burns.

        Callers must persist a checkpoint and request successive ranges.  An
        incomplete range is rejected instead of silently truncating evidence.
        """
        if from_block < 0 or to_block < from_block or not 1 <= max_batches <= 100:
            raise ValueError("invalid historical scan bounds")
        count = (to_block - from_block) // self.max_log_blocks + 1
        if count > max_batches:
            raise ValueError("historical range exceeds batch budget")
        finalized = self.finalized_block_number()
        if to_block > finalized:
            raise ValueError("historical scan exceeds finalized Ethereum head")
        results: list[EthereumTransferObservation] = []
        seen: set[tuple[str, int]] = set()
        for start in range(from_block, to_block + 1, self.max_log_blocks):
            for event in self.fetch_sky_transfers(
                from_block=start, to_block=min(start + self.max_log_blocks - 1, to_block)
            ):
                key = (event.tx_hash.lower(), event.log_index)
                if key in seen:
                    raise ValueError("duplicate Ethereum log across batches")
                seen.add(key)
                results.append(event)
        return tuple(sorted(results, key=lambda item: (item.block_number, item.log_index, item.tx_hash)))

    def fetch_sky_transfers(self, *, from_block: int, to_block: int) -> tuple[EthereumTransferObservation, ...]:
        if from_block < 0 or to_block < from_block or to_block - from_block >= self.max_log_blocks:
            raise ValueError("bounded Ethereum block range required")
        if self.call("eth_chainId", []) != "0x1":
            raise ValueError("Ethereum mainnet chain ID mismatch")
        finalized = self.finalized_block_number()
        if to_block > finalized:
            raise ValueError("requested block exceeds finalized Ethereum head")
        raw = self.call(
            "eth_getLogs",
            [
                {
                    "fromBlock": hex(from_block),
                    "toBlock": hex(to_block),
                    "address": SKY_TOKEN,
                    "topics": [TRANSFER_TOPIC],
                }
            ],
        )
        if not isinstance(raw, list):
            raise ValueError("invalid log response")
        events = []
        for log in raw:
            if log.get("removed") or log.get("address", "").lower() != SKY_TOKEN:
                raise ValueError("invalid or removed SKY log")
            topics = log["topics"]
            if len(topics) != 3 or topics[0].lower() != TRANSFER_TOPIC:
                raise ValueError("invalid transfer topics")
            block_number = int(log["blockNumber"], 16)
            if not from_block <= block_number <= to_block:
                raise ValueError("log outside requested block range")
            block = self.call("eth_getBlockByNumber", [hex(block_number), False])
            if not isinstance(block, dict) or block.get("hash") != log["blockHash"]:
                raise ValueError("block hash provenance mismatch")
            events.append(
                EthereumTransferObservation(
                    tx_hash=log["transactionHash"],
                    block_hash=log["blockHash"],
                    block_number=block_number,
                    log_index=int(log["logIndex"], 16),
                    block_time=datetime.fromtimestamp(int(block["timestamp"], 16), tz=UTC),
                    from_address="0x" + topics[1][-40:],
                    to_address="0x" + topics[2][-40:],
                    raw_amount=int(log["data"], 16),
                    source_endpoint=self.source_endpoint,
                )
            )
        return tuple(events)
