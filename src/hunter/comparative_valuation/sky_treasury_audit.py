"""Independent bounded SKY treasury transfer audit; no inferred burn cost or revenue."""

from __future__ import annotations

import argparse
import base64
import fcntl
import hashlib
import json
import os
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from urllib.request import Request, urlopen

from hunter.comparative_valuation.ethereum_rpc import SKY_TOKEN, TRANSFER_TOPIC, EthereumRpcReader, SkyRpcSession
from hunter.comparative_valuation.sky_checkpoint_security import (
    _private_directory_fd,
    checkpoint_path,
    read_checkpoint,
    write_checkpoint,
)
from hunter.comparative_valuation.sky_payment_provenance import BUYBACK_POOL, SKY_TREASURY, ZERO

START = 25968583
END = 26176859
TOPIC_TREASURY = "0x" + "0" * 24 + SKY_TREASURY[2:]
BURN_12 = "0xcd57535f7a9e60e61d34b31f793501fa6178b4ae37fe0b2900f76efd54e192c3"
BURN_13 = "0x93389082b75a9e278b6b2a2d7dde53618c38214b5d71699fd60461dbe1e10275"


def rpc(method: str, params: list) -> object:
    endpoint = os.environ["HUNTER_ETHEREUM_RPC_URL"]
    req = Request(
        endpoint,
        data=json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urlopen(req, timeout=40) as response:
        obj = json.load(response)
    if not isinstance(obj, dict) or obj.get("error") or "result" not in obj:
        raise ValueError("RPC failure: " + str(obj.get("error"))[:200])
    return obj["result"]


def token_balance(block: int, *, reader: EthereumRpcReader | None = None) -> int:
    call = {"to": SKY_TOKEN, "data": "0x70a08231" + "0" * 24 + SKY_TREASURY[2:]}
    result = (reader.call if reader is not None else rpc)("eth_call", [call, hex(block)])
    if not isinstance(result, str):
        raise ValueError("invalid balance response")
    return int(result, 16)


def audit_window(*, start: int, end: int, checkpoint: Path, chunk: int = 10, max_chunks: int = 200) -> dict:
    if not 0 <= start < end or not 1 <= chunk <= 10 or not 1 <= max_chunks <= 5000:
        raise ValueError("invalid bounded audit parameters")
    checkpoint = checkpoint_path(checkpoint)
    chain = rpc("eth_chainId", [])
    if chain != "0x1":
        raise ValueError("Ethereum mainnet required")
    finalized_block = rpc("eth_getBlockByNumber", ["finalized", False])
    if not isinstance(finalized_block, dict):
        raise ValueError("invalid finalized block response")
    finalized = int(finalized_block["number"], 16)
    if end > finalized:
        raise ValueError("non-finalized audit range")
    state: dict = (
        read_checkpoint(checkpoint)
        if checkpoint.exists()
        else {
            "schema": "sky-treasury-audit/v1",
            "start": start,
            "end": end,
            "next": start + 1,
            "events": {},
            "evidence_class": "token_transfer_ledger_not_economic_cost_basis",
        }
    )
    if (state["start"], state["end"]) != (start, end):
        raise ValueError("checkpoint scope mismatch")
    completed = 0
    while state["next"] <= end and completed < max_chunks:
        lo = state["next"]
        hi = min(end, lo + chunk - 1)
        found = {}
        for topics in ([TRANSFER_TOPIC, TOPIC_TREASURY], [TRANSFER_TOPIC, None, TOPIC_TREASURY]):
            logs = rpc(
                "eth_getLogs", [{"fromBlock": hex(lo), "toBlock": hex(hi), "address": SKY_TOKEN, "topics": topics}]
            )
            if not isinstance(logs, list):
                raise ValueError("invalid log response")
            for item in logs:
                if (
                    item.get("removed")
                    or item.get("address", "").lower() != SKY_TOKEN
                    or len(item.get("topics", [])) != 3
                ):
                    raise ValueError("invalid SKY log")
                sender = "0x" + item["topics"][1][-40:].lower()
                recipient = "0x" + item["topics"][2][-40:].lower()
                if SKY_TREASURY not in (sender, recipient):
                    raise ValueError("non-treasury log")
                number = int(item["blockNumber"], 16)
                if not lo <= number <= hi:
                    raise ValueError("out of bounds log")
                key = item["transactionHash"].lower() + ":" + str(int(item["logIndex"], 16))
                found[key] = {
                    "tx": item["transactionHash"].lower(),
                    "block": number,
                    "block_hash": item["blockHash"].lower(),
                    "log_index": int(item["logIndex"], 16),
                    "from": sender,
                    "to": recipient,
                    "raw": str(int(item["data"], 16)),
                }
        for key, item in found.items():
            if key in state["events"] and state["events"][key] != item:
                raise ValueError("conflicting transfer identity")
            state["events"][key] = item
        state["next"] = hi + 1
        write_checkpoint(checkpoint, state)
        completed += 1
    events = list(state["events"].values())
    incoming = sum(int(e["raw"]) for e in events if e["to"] == SKY_TREASURY and e["from"] != SKY_TREASURY)
    outgoing = sum(int(e["raw"]) for e in events if e["from"] == SKY_TREASURY and e["to"] != SKY_TREASURY)
    burns = sum(int(e["raw"]) for e in events if e["from"] == SKY_TREASURY and e["to"] == ZERO)
    buybacks = sum(int(e["raw"]) for e in events if e["from"] == BUYBACK_POOL and e["to"] == SKY_TREASURY)
    summary = {
        "start": start,
        "end": end,
        "next": state["next"],
        "complete": state["next"] > end,
        "event_count": len(events),
        "incoming_sky": str(Decimal(incoming) / 10**18),
        "outgoing_sky": str(Decimal(outgoing) / 10**18),
        "burn_sky": str(Decimal(burns) / 10**18),
        "pool_incoming_sky": str(Decimal(buybacks) / 10**18),
        "other_incoming_sky": str(Decimal(incoming - buybacks) / 10**18),
        "other_outgoing_sky": str(Decimal(outgoing - burns) / 10**18),
    }
    if summary["complete"]:
        initial = token_balance(start)
        final = token_balance(end)
        summary["start_balance_sky"] = str(Decimal(initial) / 10**18)
        summary["end_balance_sky"] = str(Decimal(final) / 10**18)
        summary["residual_sky"] = str(Decimal(final - initial - incoming + outgoing) / 10**18)
        if final - initial != incoming - outgoing:
            raise ValueError("treasury balance fails complete transfer ledger reconciliation")
    return summary


def _hex(value: object, size: int) -> str:
    if not isinstance(value, str) or len(value) != 2 + size * 2 or not value.startswith("0x"):
        raise ValueError("invalid Ethereum fixed-width hex")
    if any(c not in "0123456789abcdefABCDEF" for c in value[2:]):
        raise ValueError("invalid Ethereum fixed-width hex")
    return value.lower()


def _uint(value: object) -> int:
    if not isinstance(value, str) or not value.startswith("0x") or not value[2:]:
        raise ValueError("invalid Ethereum quantity")
    if any(c not in "0123456789abcdefABCDEF" for c in value[2:]):
        raise ValueError("invalid Ethereum quantity")
    return int(value, 16)


def _header(reader: EthereumRpcReader, block: int | str) -> tuple[int, str, int]:
    tag = hex(block) if isinstance(block, int) else block
    obj = reader.call("eth_getBlockByNumber", [tag, False])
    if not isinstance(obj, dict):
        raise ValueError("missing Ethereum block")
    value = (_uint(obj.get("number")), _hex(obj.get("hash"), 32), _uint(obj.get("timestamp")))
    if isinstance(block, int) and value[0] != block:
        raise ValueError("wrong Ethereum header height")
    return value


def _joint_header(primary: EthereumRpcReader, secondary: EthereumRpcReader, block: int) -> tuple[int, str, int]:
    first = _header(primary, block)
    if first != _header(secondary, block):
        raise ValueError("independent Ethereum header disagreement")
    return first


def _require_independence(primary: EthereumRpcReader, secondary: EthereumRpcReader) -> None:
    if primary.source_endpoint == secondary.source_endpoint:
        raise ValueError("independent Ethereum source required")
    if primary.session is None or primary.session is not secondary.session:
        raise ValueError("shared bounded RPC session required")


def _pin_finality(primary: EthereumRpcReader, secondary: EthereumRpcReader) -> tuple[int, str, int]:
    for reader in (primary, secondary):
        if reader.call("eth_chainId", []) != "0x1":
            raise ValueError("Ethereum mainnet required")
    height = min(_header(primary, "finalized")[0], _header(secondary, "finalized")[0])
    return _joint_header(primary, secondary, height)


def exact_365day_range(
    primary: EthereumRpcReader, secondary: EthereumRpcReader, *, as_of: datetime
) -> tuple[int, int, tuple[int, str, int]]:
    """Half-open timestamp interval (as_of - 365 days, as_of], finalized only."""
    _require_independence(primary, secondary)
    if as_of.tzinfo is None or as_of > datetime.now(UTC):
        raise ValueError("invalid historical cutoff")
    anchor = _pin_finality(primary, secondary)
    if anchor[2] < as_of.timestamp():
        raise ValueError("cutoff exceeds common finalized anchor")

    def first_after(target: float) -> int:
        lo, hi = 0, anchor[0] + 1
        while lo < hi:
            mid = (lo + hi) // 2
            if _joint_header(primary, secondary, mid)[2] <= target:
                lo = mid + 1
            else:
                hi = mid
        return lo

    start, end = first_after((as_of - timedelta(days=365)).timestamp()), first_after(as_of.timestamp()) - 1
    if not 0 < start <= end <= anchor[0]:
        raise ValueError("empty or non-finalized exact range")
    return start, end, anchor


def _logs(reader: EthereumRpcReader, start: int, end: int) -> dict[tuple[int, int], dict[str, Any]]:
    raw = reader.call(
        "eth_getLogs",
        [
            {
                "fromBlock": hex(start),
                "toBlock": hex(end),
                "address": SKY_TOKEN,
                "topics": [TRANSFER_TOPIC],
            }
        ],
    )
    if not isinstance(raw, list) or len(raw) >= 1000:
        raise ValueError("invalid or potentially capped SKY response")
    found: dict[tuple[int, int], dict[str, Any]] = {}
    for item in raw:
        if not isinstance(item, dict) or item.get("removed") is not False or _hex(item.get("address"), 20) != SKY_TOKEN:
            raise ValueError("invalid or removed SKY log")
        topics = item.get("topics")
        if not isinstance(topics, list) or len(topics) != 3 or _hex(topics[0], 32) != TRANSFER_TOPIC:
            raise ValueError("invalid transfer topics")
        sender, recipient = (_hex(t, 32) for t in topics[1:])
        if sender[2:26] != "0" * 24 or recipient[2:26] != "0" * 24:
            raise ValueError("invalid padded transfer addresses")
        position = (_uint(item.get("blockNumber")), _uint(item.get("logIndex")))
        if not start <= position[0] <= end or position in found:
            raise ValueError("out-of-range or duplicate SKY log")
        found[position] = {
            "block": position[0],
            "log_index": position[1],
            "block_hash": _hex(item.get("blockHash"), 32),
            "tx": _hex(item.get("transactionHash"), 32),
            "from": "0x" + sender[-40:],
            "to": "0x" + recipient[-40:],
            "raw": str(int(_hex(item.get("data"), 32), 16)),
        }
    return found


def _receipt_contains(event: dict[str, Any], receipt: object) -> bool:
    if not isinstance(receipt, dict) or _uint(receipt.get("status")) != 1:
        return False
    if (
        _hex(receipt.get("transactionHash"), 32),
        _hex(receipt.get("blockHash"), 32),
        _uint(receipt.get("blockNumber")),
    ) != (event["tx"], event["block_hash"], event["block"]):
        return False
    logs = receipt.get("logs")
    if not isinstance(logs, list):
        return False
    matches = [log for log in logs if isinstance(log, dict) and _uint(log.get("logIndex")) == event["log_index"]]
    if len(matches) != 1:
        return False
    item = matches[0]
    return (
        item.get("removed") is not True
        and _hex(item.get("address"), 20) == SKY_TOKEN
        and _hex(item.get("transactionHash"), 32) == event["tx"]
        and _hex(item.get("blockHash"), 32) == event["block_hash"]
        and _uint(item.get("blockNumber")) == event["block"]
        and item.get("topics")
        == [TRANSFER_TOPIC, "0x" + "0" * 24 + event["from"][2:], "0x" + "0" * 24 + event["to"][2:]]
        and int(_hex(item.get("data"), 32), 16) == int(event["raw"])
    )


def verified_transfer_window(
    primary: EthereumRpcReader,
    secondary: EthereumRpcReader,
    *,
    start: int,
    end: int,
    cutoff: datetime,
    anchor: tuple[int, str, int] | None = None,
) -> dict[str, Any]:
    """Independently corroborated finalized transfer window, never USD burn evidence."""
    if primary.source_endpoint == secondary.source_endpoint:
        raise ValueError("independent Ethereum source required")
    if (
        type(start) is not int
        or type(end) is not int
        or not 0 <= start <= end
        or end - start + 1 > min(primary.max_log_blocks, secondary.max_log_blocks)
    ):
        raise ValueError("bounded Ethereum block range required")
    _require_independence(primary, secondary)
    if cutoff.tzinfo is None or cutoff > datetime.now(UTC):
        raise ValueError("aware cutoff required")
    session = primary.session
    assert session is not None
    trace_start = len(session.trace)
    current = _pin_finality(primary, secondary)
    anchor = anchor or current
    if anchor[0] > current[0] or end > anchor[0] or _joint_header(primary, secondary, anchor[0]) != anchor:
        raise ValueError("finalized anchor mismatch")
    first = _logs(primary, start, end)
    if first != _logs(secondary, start, end):
        raise ValueError("independent SKY log disagreement")
    acquired = datetime.now(UTC)
    headers: dict[int, tuple[int, str, int]] = {}
    receipts: dict[str, tuple[object, object]] = {}
    for event in first.values():
        height = event["block"]
        if height not in headers:
            headers[height] = _joint_header(primary, secondary, height)
        header = headers[height]
        if header[1] != event["block_hash"] or header[2] > cutoff.timestamp():
            raise ValueError("SKY per-event header or cutoff mismatch")
        if event["tx"] not in receipts:
            receipts[event["tx"]] = (
                primary.call("eth_getTransactionReceipt", [event["tx"]]),
                secondary.call("eth_getTransactionReceipt", [event["tx"]]),
            )
        if not all(_receipt_contains(event, receipt) for receipt in receipts[event["tx"]]):
            raise ValueError("independent SKY receipt mismatch")
        block_time = datetime.fromtimestamp(header[2], UTC)
        verified_at = datetime.now(UTC)
        if not block_time <= acquired <= verified_at:
            raise ValueError("actual acquisition and receipt clocks are inconsistent")
        event["block_time"] = block_time.isoformat()
        event["acquired_at"] = acquired.isoformat()
        event["verified_at"] = verified_at.isoformat()
        event["treasury_zero_transfer"] = (
            event["from"] == SKY_TREASURY and event["to"] == ZERO and int(event["raw"]) > 0
        )
    if _joint_header(primary, secondary, anchor[0]) != anchor:
        raise ValueError("finalized anchor changed")
    return {
        "start": start,
        "end": end,
        "anchor": list(anchor),
        "events": list(first.values()),
        "trace": session.trace[trace_start:],
        "evidence_class": "corroborated_token_transfer_not_economic_burn",
    }


def _digest(obj: object) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def _checkpointed_365day_scan(
    primary: EthereumRpcReader,
    secondary: EthereumRpcReader,
    *,
    as_of: datetime,
    known_by: datetime,
    checkpoint: Path,
    max_windows: int = 1,
    chunk: int = 10,
) -> dict[str, Any]:
    """Resume exact pinned historical range, keeping a digest-bound private window record per advance."""
    _require_independence(primary, secondary)
    if (
        type(max_windows) is not int
        or type(chunk) is not int
        or not 1 <= max_windows <= 100
        or not 1 <= chunk <= min(primary.max_log_blocks, secondary.max_log_blocks)
    ):
        raise ValueError("invalid bounded scan invocation")
    if as_of.tzinfo is None or known_by.tzinfo is None or known_by < as_of or datetime.now(UTC) > known_by:
        raise ValueError("invalid known-by acquisition boundary")
    checkpoint = checkpoint_path(checkpoint)
    if len(checkpoint.stem) > 48:
        raise ValueError("checkpoint name too long for bounded evidence records")
    session = primary.session
    assert session is not None
    scope = {
        "as_of": as_of.isoformat(),
        "known_by": known_by.isoformat(),
        "chunk": chunk,
        "sources": [primary.source_endpoint, secondary.source_endpoint],
        "implementation_sha256": [
            hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
            hashlib.sha256(Path(__file__).with_name("ethereum_rpc.py").read_bytes()).hexdigest(),
        ],
    }
    if checkpoint.exists():
        state = read_checkpoint(checkpoint)
        if state.get("schema") != "sky-365day-scan/v1" or state.get("scope") != scope:
            raise ValueError("checkpoint scope mismatch")
        expected = state.get("digest")
        if expected != _digest({k: v for k, v in state.items() if k != "digest"}):
            raise ValueError("checkpoint manifest digest mismatch")
    else:
        start, end, anchor = exact_365day_range(primary, secondary, as_of=as_of)
        state = {
            "schema": "sky-365day-scan/v1",
            "scope": scope,
            "start": start,
            "end": end,
            "anchor": list(anchor),
            "next": start,
            "windows": [],
            "range_trace": list(session.trace),
        }
        state["digest"] = _digest(state)
        write_checkpoint(checkpoint, state)
    anchor = tuple(state["anchor"])
    if checkpoint.exists():
        current = _pin_finality(primary, secondary)
        if anchor[0] > current[0] or _joint_header(primary, secondary, anchor[0]) != anchor:
            raise ValueError("checkpoint finalized anchor is no longer corroborated")
    cursor = state["start"]
    seen: set[tuple[int, int]] = set()
    treasury_net = 0

    def net(events: list[dict[str, Any]]) -> int:
        return sum(int(e["raw"]) * (int(e["to"] == SKY_TREASURY) - int(e["from"] == SKY_TREASURY)) for e in events)

    for entry in state["windows"]:
        if not isinstance(entry, dict) or not isinstance(entry.get("digest"), str) or len(entry["digest"]) != 64:
            raise ValueError("invalid checkpoint witness digest")
        path = checkpoint.with_name(f"{checkpoint.stem}-{cursor}-{entry['digest']}.json")
        payload = read_checkpoint(path)
        if entry != {"start": cursor, "end": payload.get("end"), "digest": _digest(payload)} or (
            payload.get("start") != cursor
            or payload.get("anchor") != list(anchor)
            or payload.get("end") != min(cursor + chunk - 1, state["end"])
        ):
            raise ValueError("checkpoint window digest or continuity mismatch")
        if not payload.get("trace") or not isinstance(payload.get("events"), list):
            raise ValueError("checkpoint window has no raw witness")
        for record in payload["trace"]:
            if record.get("status") != "ok":
                raise ValueError("failed transport cannot certify a window")
            for name in ("request", "response"):
                if (
                    hashlib.sha256(base64.b64decode(record[name + "_b64"], validate=True)).hexdigest()
                    != record[name + "_sha256"]
                ):
                    raise ValueError("raw RPC evidence digest mismatch")
        for event in payload["events"]:
            key = (event["block"], event["log_index"])
            if (
                key in seen
                or not cursor <= event["block"] <= payload["end"]
                or datetime.fromisoformat(event["verified_at"]) > known_by
            ):
                raise ValueError("checkpoint event identity or time mismatch")
            seen.add(key)
        treasury_net += net(payload["events"])
        cursor = payload["end"] + 1
    if cursor != state["next"] or not state["start"] <= cursor <= state["end"] + 1:
        raise ValueError("checkpoint cursor mismatch")
    for _ in range(max_windows):
        if cursor > state["end"]:
            break
        end = min(cursor + chunk - 1, state["end"])
        payload = verified_transfer_window(primary, secondary, start=cursor, end=end, cutoff=as_of, anchor=anchor)
        if datetime.now(UTC) > known_by:
            raise ValueError("knowledge cutoff exceeded")
        if any(
            datetime.fromisoformat(event["block_time"]) <= as_of - timedelta(days=365) for event in payload["events"]
        ):
            raise ValueError("event precedes exact 365-day cutoff")
        witness_digest = _digest(payload)
        path = checkpoint.with_name(f"{checkpoint.stem}-{cursor}-{witness_digest}.json")
        # Content-addressed child records keep a crash orphan intact. A later
        # invocation can acquire the same window and atomically adopt its own
        # independently verified bytes without advancing through the orphan.
        if path.exists():
            if read_checkpoint(path) != payload:
                raise ValueError("checkpoint witness content mismatch")
        else:
            write_checkpoint(path, payload)
        state["windows"].append({"start": cursor, "end": end, "digest": witness_digest})
        treasury_net += net(payload["events"])
        cursor = end + 1
        state["next"] = cursor
        state["digest"] = _digest({k: v for k, v in state.items() if k != "digest"})
        write_checkpoint(checkpoint, state)
    # Coverage alone is not ledger reconciliation. Only after every window
    # has been independently corroborated may both providers attest opening
    # and closing balances. Save that distinct evidence, not an economic cost.
    ledger_reconciled = False
    if cursor > state["end"]:
        trace_offset = len(session.trace)
        opening = token_balance(state["start"] - 1, reader=primary)
        closing = token_balance(state["end"], reader=primary)
        if (opening, closing) != (
            token_balance(state["start"] - 1, reader=secondary),
            token_balance(state["end"], reader=secondary),
        ):
            raise ValueError("independent treasury balance disagreement")
        if closing - opening != treasury_net:
            raise ValueError("treasury balance fails complete transfer ledger reconciliation")
        if datetime.now(UTC) > known_by:
            raise ValueError("knowledge cutoff exceeded")
        ledger = {
            "opening_raw": str(opening),
            "closing_raw": str(closing),
            "net_raw": str(treasury_net),
            "manifest_digest": state["digest"],
            "trace": session.trace[trace_offset:],
        }
        ledger_digest = _digest(ledger)
        write_checkpoint(checkpoint.with_name(f"{checkpoint.stem}-ledger-{ledger_digest[:24]}.json"), ledger)
        ledger_reconciled = True
    return {
        "next": cursor,
        "end": state["end"],
        "windows": len(state["windows"]),
        "all_windows_corroborated": cursor > state["end"],
        "treasury_ledger_reconciled": ledger_reconciled,
        "transfer_chain_completeness_proven": False,
        "economic_burn_complete": False,
        "evidence_class": "corroborated_token_transfer_not_economic_burn",
    }


def checkpointed_365day_scan(
    primary: EthereumRpcReader,
    secondary: EthereumRpcReader,
    *,
    as_of: datetime,
    known_by: datetime,
    checkpoint: Path,
    max_windows: int = 1,
    chunk: int = 10,
) -> dict[str, Any]:
    """Serialize writers to the existing private checkpoint, never to a parallel store."""
    checkpoint = checkpoint_path(checkpoint)
    lock = checkpoint_path(checkpoint.with_name(checkpoint.stem + "-lock.json"))
    directory_fd = _private_directory_fd()
    try:
        fd = os.open(lock.name, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600, dir_fd=directory_fd)
    finally:
        os.close(directory_fd)
    try:
        if os.fstat(fd).st_nlink != 1 or os.fstat(fd).st_mode & 0o077:
            raise ValueError("unsafe checkpoint lock")
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return _checkpointed_365day_scan(
            primary,
            secondary,
            as_of=as_of,
            known_by=known_by,
            checkpoint=checkpoint,
            max_windows=max_windows,
            chunk=chunk,
        )
    except Exception:
        if primary.session is not None and primary.session.trace:
            failure = {
                "evidence_class": "failed_attempt_not_coverage",
                "trace": primary.session.trace,
                "attempts": primary.session.meter.used,
                "observed_at": datetime.now(UTC).isoformat(),
            }
            failure_path = checkpoint.with_name(f"{checkpoint.stem}-failed-{_digest(failure)[:24]}.json")
            write_checkpoint(failure_path, failure)
        raise
    finally:
        os.close(fd)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--checkpoint", type=Path, required=True)
    parser.add_argument("--start", type=int, default=START)
    parser.add_argument("--end", type=int, default=END)
    parser.add_argument("--max-chunks", type=int, default=200)
    parser.add_argument("--as-of", type=datetime.fromisoformat)
    parser.add_argument("--known-by", type=datetime.fromisoformat)
    parser.add_argument("--request-limit", type=int)
    args = parser.parse_args()
    if args.as_of is not None or args.known_by is not None or args.request_limit is not None:
        if args.as_of is None or args.known_by is None or args.request_limit is None:
            parser.error("historical scan requires as-of, known-by and request-limit")
        session = SkyRpcSession(request_limit=args.request_limit, timeout_seconds=15, deadline_seconds=3600)
        primary = EthereumRpcReader("https://rpc.flashbots.net", session=session)
        secondary = EthereumRpcReader("https://ethereum.publicnode.com", session=session)
        try:
            result = checkpointed_365day_scan(
                primary,
                secondary,
                as_of=args.as_of,
                known_by=args.known_by,
                checkpoint=args.checkpoint,
                max_windows=args.max_chunks,
            )
            print(json.dumps(result, sort_keys=True))
        finally:
            print(json.dumps({"attempts": session.meter.used, "raw_response_bytes": session.raw_bytes}))
        raise SystemExit(0)
    print(
        json.dumps(
            audit_window(start=args.start, end=args.end, checkpoint=args.checkpoint, max_chunks=args.max_chunks),
            sort_keys=True,
        )
    )
