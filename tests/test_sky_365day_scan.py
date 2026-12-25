from datetime import UTC, datetime, timedelta

import pytest

from hunter.comparative_valuation.ethereum_rpc import EthereumRpcReader, SkyRpcSession
from hunter.comparative_valuation.sky_treasury_audit import verified_transfer_window
from hunter.onchain.adapters import RpcAttemptBudgetExhausted


def test_shared_meter_rejects_before_dispatch():
    session = SkyRpcSession(request_limit=1, timeout_seconds=2, deadline_seconds=10, pace_seconds=0)
    session.reserve("eth_chainId")
    with pytest.raises(RpcAttemptBudgetExhausted):
        session.reserve("eth_getLogs")
    assert session.meter.used == 1


def test_independent_source_is_required():
    reader = EthereumRpcReader("https://rpc.flashbots.net")
    with pytest.raises(ValueError, match="independent"):
        verified_transfer_window(reader, reader, start=1, end=1, cutoff=datetime.now(UTC))


def test_unbounded_window_refused():
    primary = EthereumRpcReader("https://rpc.flashbots.net")
    secondary = EthereumRpcReader("https://ethereum.publicnode.com")
    with pytest.raises(ValueError, match="bounded"):
        verified_transfer_window(primary, secondary, start=1, end=102, cutoff=datetime.now(UTC) - timedelta(days=1))


def _readers():
    session = SkyRpcSession(request_limit=120, timeout_seconds=2, deadline_seconds=60, pace_seconds=0)
    return (
        EthereumRpcReader("https://rpc.flashbots.net", session=session),
        EthereumRpcReader("https://ethereum.publicnode.com", session=session),
    )


def _chain(monkeypatch, *, disagreement=False, bad_receipt=False, duplicate=False):
    from hunter.comparative_valuation.ethereum_rpc import SKY_TOKEN, TRANSFER_TOPIC
    from hunter.comparative_valuation.sky_payment_provenance import SKY_TREASURY, ZERO

    stamp = datetime(2026, 12, 1, tzinfo=UTC)
    block_hash = "0x" + "ab" * 32
    tx = "0x" + "cd" * 32
    burn = {
        "address": SKY_TOKEN,
        "blockNumber": "0x5",
        "blockHash": block_hash,
        "transactionHash": tx,
        "logIndex": "0x1",
        "removed": False,
        "data": "0x" + "0" * 63 + "1",
        "topics": [TRANSFER_TOPIC, "0x" + "0" * 24 + SKY_TREASURY[2:], "0x" + "0" * 24 + ZERO[2:]],
    }

    def call(self, method, params):
        if method == "eth_chainId":
            return "0x1"
        if method == "eth_getBlockByNumber":
            n = 10 if params[0] == "finalized" else int(params[0], 16)
            return {"number": hex(n), "hash": block_hash, "timestamp": hex(int(stamp.timestamp()) + n * 12)}
        if method == "eth_call":
            return "0xa" if int(params[1], 16) < 5 else "0x9"
        if method == "eth_getLogs":
            if disagreement and self.source_endpoint == "https://ethereum.publicnode.com":
                return []
            return [burn, burn] if duplicate else [burn]
        if method == "eth_getTransactionReceipt":
            return {
                "status": "0x0" if bad_receipt else "0x1",
                "transactionHash": tx,
                "blockHash": block_hash,
                "blockNumber": "0x5",
                "logs": [burn],
            }
        raise AssertionError(method)

    monkeypatch.setattr(EthereumRpcReader, "call", call)
    return stamp + timedelta(seconds=120)


@pytest.mark.parametrize(
    ("endpoint", "is_secondary"),
    [
        ("https://ethereum.publicnode.com", True),
        ("https://rpc.flashbots.net", False),
        ("https://notpublicnode.com", False),
        ("https://foreign.ethereum.publicnode.com", False),
        ("https://ethereum.publicnode.com.evil.example", False),
    ],
)
def test_disagreement_fixture_requires_exact_endpoint_identity(monkeypatch, endpoint, is_secondary):
    _chain(monkeypatch, disagreement=True)
    reader, _ = _readers()
    # Deliberately substitute only synthetic metadata after construction;
    # _chain has replaced call, so no network request can be issued.
    monkeypatch.setattr(reader, "source_endpoint", endpoint)
    result = reader.call("eth_getLogs", [])
    assert (result == []) is is_secondary
    if not is_secondary and endpoint != "https://rpc.flashbots.net":
        with pytest.raises(ValueError, match="registry-authorized|registered keyless"):
            EthereumRpcReader(endpoint, session=reader.session)


def test_dual_receipt_detects_treasury_zero_transfer_without_usd(monkeypatch):
    cutoff = _chain(monkeypatch)
    a, b = _readers()
    result = verified_transfer_window(a, b, start=5, end=5, cutoff=cutoff)
    event = result["events"][0]
    assert event["treasury_zero_transfer"] is True
    assert event["raw"] == "1"
    assert event["block_time"] < event["acquired_at"] <= event["verified_at"]
    assert "amount_usd" not in event
    assert result["evidence_class"] == "corroborated_token_transfer_not_economic_burn"


@pytest.mark.parametrize(
    ("option", "match"),
    [("disagreement", "disagreement"), ("bad_receipt", "receipt mismatch"), ("duplicate", "duplicate SKY log")],
)
def test_bad_provenance_rejected(monkeypatch, option, match):
    cutoff = _chain(monkeypatch, **{option: True})
    a, b = _readers()
    with pytest.raises(ValueError, match=match):
        verified_transfer_window(a, b, start=5, end=5, cutoff=cutoff)


def test_caller_supplied_unfinalized_anchor_rejected(monkeypatch):
    cutoff = _chain(monkeypatch)
    a, b = _readers()
    with pytest.raises(ValueError, match="finalized anchor"):
        verified_transfer_window(a, b, start=10, end=10, cutoff=cutoff, anchor=(11, "0x" + "ab" * 32, 0))


def test_failed_window_does_not_advance_checkpoint(tmp_path, monkeypatch):
    from hunter.comparative_valuation import sky_treasury_audit as audit

    cutoff = _chain(monkeypatch, disagreement=True)
    a, b = _readers()
    monkeypatch.setenv("HUNTER_SKY_CHECKPOINT_DIR", str(tmp_path))
    anchor = (10, "0x" + "ab" * 32, int(cutoff.timestamp()))
    monkeypatch.setattr(audit, "exact_365day_range", lambda *args, **kwargs: (5, 6, anchor))
    checkpoint = tmp_path / "test.json"
    with pytest.raises(ValueError, match="disagreement"):
        audit.checkpointed_365day_scan(
            a, b, as_of=cutoff, known_by=datetime.now(UTC) + timedelta(minutes=1), checkpoint=checkpoint, chunk=1
        )
    original = audit.read_checkpoint(checkpoint)
    assert original["next"] == 5 and original["windows"] == []


def test_checkpoint_resume_without_skipping_and_detects_tamper(tmp_path, monkeypatch):
    import base64
    import hashlib
    import json

    from hunter.comparative_valuation import sky_treasury_audit as audit

    cutoff = _chain(monkeypatch)
    original_call = EthereumRpcReader.call

    def witnessed_call(self, method, params):
        if method == "eth_getLogs" and int(params[0]["fromBlock"], 16) == 6:
            result = []
        else:
            result = original_call(self, method, params)
        self.session.reserve(method)
        request = json.dumps({"method": method, "params": params}).encode()
        response = json.dumps({"result": result}).encode()
        record = {"status": "ok"}
        for name, value in (("request", request), ("response", response)):
            record[name + "_b64"] = base64.b64encode(value).decode()
            record[name + "_sha256"] = hashlib.sha256(value).hexdigest()
        self.session.trace.append(record)
        return result

    monkeypatch.setattr(EthereumRpcReader, "call", witnessed_call)
    monkeypatch.setenv("HUNTER_SKY_CHECKPOINT_DIR", str(tmp_path))
    anchor = (10, "0x" + "ab" * 32, int(cutoff.timestamp()))
    monkeypatch.setattr(audit, "exact_365day_range", lambda *args, **kwargs: (5, 6, anchor))
    checkpoint = tmp_path / "resume.json"
    known = datetime.now(UTC) + timedelta(minutes=5)
    a, b = _readers()
    first = audit.checkpointed_365day_scan(a, b, as_of=cutoff, known_by=known, checkpoint=checkpoint, chunk=1)
    assert first["next"] == 6 and not first["all_windows_corroborated"]
    a, b = _readers()
    second = audit.checkpointed_365day_scan(a, b, as_of=cutoff, known_by=known, checkpoint=checkpoint, chunk=1)
    assert second["next"] == 7 and second["all_windows_corroborated"]
    assert second["treasury_ledger_reconciled"]
    assert not second["economic_burn_complete"] and not second["transfer_chain_completeness_proven"]
    manifest = audit.read_checkpoint(checkpoint)
    assert [entry["start"] for entry in manifest["windows"]] == [5, 6]
    witness = tmp_path / f"resume-5-{manifest['windows'][0]['digest']}.json"
    value = audit.read_checkpoint(witness)
    value["events"][0]["raw"] = "9"
    audit.write_checkpoint(witness, value)
    a, b = _readers()
    with pytest.raises(ValueError, match="digest or continuity"):
        audit.checkpointed_365day_scan(a, b, as_of=cutoff, known_by=known, checkpoint=checkpoint, chunk=1)


def test_exact_time_interval_uses_actual_headers(monkeypatch):
    from hunter.comparative_valuation import sky_treasury_audit as audit

    a, b = _readers()
    as_of = datetime(2026, 12, 1, tzinfo=UTC)
    first = as_of - timedelta(days=365)
    base = int(first.timestamp()) - 5

    def call(self, method, params):
        if method == "eth_chainId":
            return "0x1"
        assert method == "eth_getBlockByNumber"
        n = 100 if params[0] == "finalized" else int(params[0], 16)
        return {"number": hex(n), "hash": "0x" + f"{n:064x}", "timestamp": hex(base + n * 86400 * 5)}

    monkeypatch.setattr(EthereumRpcReader, "call", call)
    start, end, anchor = audit.exact_365day_range(a, b, as_of=as_of)
    assert (start, end) == (1, 73)
    assert anchor[0] == 100


def test_legacy_or_changed_scope_checkpoint_rejected_before_network(tmp_path, monkeypatch):
    from hunter.comparative_valuation import sky_treasury_audit as audit

    a, b = _readers()
    monkeypatch.setenv("HUNTER_SKY_CHECKPOINT_DIR", str(tmp_path))

    def unexpected(*args, **kwargs):
        raise AssertionError("incompatible checkpoint cannot spend a request")

    monkeypatch.setattr(EthereumRpcReader, "call", unexpected)
    checkpoint = tmp_path / "old.json"
    audit.write_checkpoint(checkpoint, {"schema": "sky-treasury-audit/v1", "next": 6})
    as_of = datetime.now(UTC) - timedelta(days=1)
    with pytest.raises(ValueError, match="scope mismatch"):
        audit.checkpointed_365day_scan(
            a, b, as_of=as_of, known_by=datetime.now(UTC) + timedelta(minutes=1), checkpoint=checkpoint
        )
    assert audit.read_checkpoint(checkpoint) == {"schema": "sky-treasury-audit/v1", "next": 6}
