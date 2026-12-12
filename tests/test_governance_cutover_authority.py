from __future__ import annotations

from pathlib import Path

import pytest

from hunter.governance_cutover import CutoverAuthority, CutoverEvidence, CutoverState, EvidenceKind, PublicationOwner


def ev(kind: EvidenceKind, **extra):
    payload = {"generation": 1, "implementation_sha": "impl", "policy_sha": "policy"}
    payload.update(extra)
    return CutoverEvidence(kind, "digest", "2026-09-22T05:00:00Z", "test", payload)


def installed(path: Path):
    a = CutoverAuthority(path)
    a.install_shadow(ev(EvidenceKind.SHADOW_PROOF, authorized_by="farhad"))
    return a


def candidate(path: Path):
    a = installed(path)
    a.transition(CutoverState.HISTORICAL_REPLAY_VERIFIED, ev(EvidenceKind.REPLAY_EQUALITY))
    a.transition(CutoverState.SHADOW_RUNTIME_VERIFIED, ev(EvidenceKind.RUNTIME_PARITY))
    a.transition(
        CutoverState.CUTOVER_CANDIDATE,
        ev(EvidenceKind.FENCING_VERIFIED, transfer_authorized=True, consumers_migrated=True, consumer_generation=1),
    )
    return a


def enabled(path: Path):
    a = candidate(path)
    proof = ev(EvidenceKind.FENCING_VERIFIED)
    a.fence_legacy(proof, workflow_disabled=True, triggers_removed=True, writers_fenced=True, consumers_switched=True)
    a.transition(CutoverState.LEGACY_AUTHORITY_DISABLED)
    a.transition(CutoverState.NEW_AUTHORITY_ENABLED, ev(EvidenceKind.TRANSFER_AUTHORIZED))
    return a


def test_forward_cutover_and_single_owner(tmp_path):
    a = enabled(tmp_path / "state.json")
    assert not a.publication_allowed(PublicationOwner.LEGACY, 1)
    assert a.publication_allowed(PublicationOwner.NEW, 1)
    a.transition(CutoverState.POST_CUTOVER_VERIFIED, ev(EvidenceKind.POST_CUTOVER_PARITY))
    a.transition(CutoverState.LEGACY_CODE_REMOVABLE, ev(EvidenceKind.LEGACY_REMOVAL_VERIFIED))
    a.transition(CutoverState.LEGACY_CODE_REMOVED, ev(EvidenceKind.LEGACY_REMOVED))
    assert a.transition(CutoverState.CUTOVER_COMPLETE).state == CutoverState.CUTOVER_COMPLETE


def test_restart_is_durable(tmp_path):
    path = tmp_path / "state.json"
    a = candidate(path)
    assert CutoverAuthority(path).load() == a.load()


def test_stale_generation_and_delayed_publishers_fail_closed(tmp_path):
    a = enabled(tmp_path / "state.json")
    assert not a.publication_allowed(PublicationOwner.NEW, 0)
    assert not a.publication_allowed(PublicationOwner.LEGACY, 1)
    stale = CutoverEvidence(
        EvidenceKind.POST_CUTOVER_PARITY,
        "d",
        "t",
        "x",
        {"generation": 0, "implementation_sha": "impl", "policy_sha": "policy"},
    )
    with pytest.raises(ValueError, match="active transfer identity"):
        a.transition(CutoverState.POST_CUTOVER_VERIFIED, stale)


def test_corrupt_record_fails_closed(tmp_path):
    path = tmp_path / "state.json"
    path.write_text("{bad")
    with pytest.raises(ValueError, match="corrupt"):
        CutoverAuthority(path).load()


def test_duplicate_install_and_transition_are_idempotent(tmp_path):
    path = tmp_path / "state.json"
    a = installed(path)
    assert (
        a.install_shadow(ev(EvidenceKind.SHADOW_PROOF, authorized_by="farhad")).state == CutoverState.SHADOW_INSTALLED
    )
    proof = ev(EvidenceKind.REPLAY_EQUALITY)
    first = a.transition(CutoverState.HISTORICAL_REPLAY_VERIFIED, proof)
    assert a.transition(CutoverState.HISTORICAL_REPLAY_VERIFIED, proof) == first


def test_legacy_cannot_disable_until_all_fences_complete(tmp_path):
    a = candidate(tmp_path / "state.json")
    a.fence_legacy(ev(EvidenceKind.FENCING_VERIFIED), workflow_disabled=True)
    with pytest.raises(ValueError, match="fencing not complete"):
        a.transition(CutoverState.LEGACY_AUTHORITY_DISABLED)


def test_rollback_requires_successor_fence(tmp_path):
    a = enabled(tmp_path / "state.json")
    with pytest.raises(ValueError, match="successor is fenced"):
        a.rollback(ev(EvidenceKind.TRANSFER_AUTHORIZED))
    a.fence_successor(ev(EvidenceKind.ROLLBACK_EXCLUDED))
    assert not a.publication_allowed(PublicationOwner.NEW, 1)
    state = a.rollback(ev(EvidenceKind.TRANSFER_AUTHORIZED))
    assert state.state == CutoverState.CUTOVER_CANDIDATE
    assert not a.publication_allowed(PublicationOwner.LEGACY, 1)
    assert not a.publication_allowed(PublicationOwner.NEW, 1)


def test_illegal_skip_rejected(tmp_path):
    a = installed(tmp_path / "state.json")
    with pytest.raises(ValueError, match="illegal transition"):
        a.transition(CutoverState.CUTOVER_CANDIDATE, ev(EvidenceKind.FENCING_VERIFIED))


def test_atomic_write_leaves_previous_record_on_replace_failure(tmp_path, monkeypatch):
    path = tmp_path / "state.json"
    a = installed(path)
    before = path.read_text()
    import hunter.governance_cutover.authority as module

    def fail_replace(src, dst):
        raise OSError("crash")

    monkeypatch.setattr(module.os, "replace", fail_replace)
    with pytest.raises(OSError, match="crash"):
        a.transition(CutoverState.HISTORICAL_REPLAY_VERIFIED, ev(EvidenceKind.REPLAY_EQUALITY))
    assert path.read_text() == before
    assert CutoverAuthority(path).load().state == CutoverState.SHADOW_INSTALLED


def test_consumer_generation_required_before_legacy_disable(tmp_path):
    a = candidate(tmp_path / "state.json")
    proof = ev(EvidenceKind.FENCING_VERIFIED)
    a.fence_legacy(proof, workflow_disabled=True, triggers_removed=True, writers_fenced=True)
    with pytest.raises(ValueError, match="fencing not complete"):
        a.transition(CutoverState.LEGACY_AUTHORITY_DISABLED)


def test_duplicate_target_with_different_evidence_is_rejected(tmp_path):
    a = installed(tmp_path / "state.json")
    a.transition(CutoverState.HISTORICAL_REPLAY_VERIFIED, ev(EvidenceKind.REPLAY_EQUALITY))
    conflicting = CutoverEvidence(
        EvidenceKind.REPLAY_EQUALITY,
        "different",
        "2026-09-22T05:01:00Z",
        "other",
        {"generation": 1, "implementation_sha": "impl", "policy_sha": "policy"},
    )
    with pytest.raises(ValueError, match="idempotent replay"):
        a.transition(CutoverState.HISTORICAL_REPLAY_VERIFIED, conflicting)


def test_loaded_record_rejects_incoherent_authority_flags(tmp_path):
    import json

    path = tmp_path / "state.json"
    a = enabled(path)
    raw = json.loads(path.read_text())
    raw["legacy_writers_fenced"] = False
    path.write_text(json.dumps(raw))
    with pytest.raises(ValueError, match="incoherent"):
        a.load()


def test_candidate_cannot_enable_successor_without_legacy_disable_and_transfer_authority(tmp_path):
    a = candidate(tmp_path / "state.json")
    with pytest.raises(ValueError, match="illegal transition"):
        a.transition(CutoverState.NEW_AUTHORITY_ENABLED, ev(EvidenceKind.TRANSFER_AUTHORIZED))
    assert a.publication_allowed(PublicationOwner.LEGACY, 1)
    assert not a.publication_allowed(PublicationOwner.NEW, 1)


def test_disabled_gap_has_no_publisher_even_with_current_generation(tmp_path):
    a = candidate(tmp_path / "state.json")
    a.fence_legacy(
        ev(EvidenceKind.FENCING_VERIFIED),
        workflow_disabled=True,
        triggers_removed=True,
        writers_fenced=True,
        consumers_switched=True,
    )
    a.transition(CutoverState.LEGACY_AUTHORITY_DISABLED)
    assert not a.publication_allowed(PublicationOwner.LEGACY, 1)
    assert not a.publication_allowed(PublicationOwner.NEW, 1)


def test_loaded_active_record_requires_complete_bound_transition_evidence(tmp_path):
    import json

    path = tmp_path / "state.json"
    a = enabled(path)
    raw = json.loads(path.read_text())
    raw["evidence"] = []
    path.write_text(json.dumps(raw))
    with pytest.raises(ValueError, match="evidence chain"):
        a.load()


def test_reauthorized_successor_clears_rollback_hold(tmp_path):
    a = enabled(tmp_path / "state.json")
    a.fence_successor(ev(EvidenceKind.ROLLBACK_EXCLUDED))
    a.rollback(ev(EvidenceKind.TRANSFER_AUTHORIZED))
    a.fence_legacy(
        ev(EvidenceKind.FENCING_VERIFIED),
        workflow_disabled=True,
        triggers_removed=True,
        writers_fenced=True,
        consumers_switched=True,
    )
    a.transition(CutoverState.LEGACY_AUTHORITY_DISABLED)
    state = a.transition(CutoverState.NEW_AUTHORITY_ENABLED, ev(EvidenceKind.TRANSFER_AUTHORIZED))
    assert state.rollback_hold is False
    assert a.publication_allowed(PublicationOwner.NEW, 1)


@pytest.mark.parametrize("fence", ["workflow_disabled", "triggers_removed", "writers_fenced", "consumers_switched"])
def test_partial_legacy_fence_immediately_blocks_publication_after_restart(tmp_path, fence):
    path = tmp_path / "state.json"
    authority = candidate(path)
    authority.fence_legacy(ev(EvidenceKind.FENCING_VERIFIED), **{fence: True})
    assert not CutoverAuthority(path).publication_allowed(PublicationOwner.LEGACY, 1)


def test_fence_waits_for_inflight_publication_then_blocks_the_next_writer(tmp_path):
    import threading

    authority = candidate(tmp_path / "state.json")
    started = threading.Event()
    finished = threading.Event()
    errors = []

    def fence():
        started.set()
        try:
            authority.fence_legacy(ev(EvidenceKind.FENCING_VERIFIED), writers_fenced=True)
        except Exception as error:
            errors.append(error)
        finally:
            finished.set()

    with authority.publication_guard(PublicationOwner.LEGACY, 1):
        worker = threading.Thread(target=fence)
        worker.start()
        assert started.wait(1)
        assert not finished.wait(0.05)
    worker.join(2)
    assert finished.is_set() and not errors
    with pytest.raises(ValueError, match="publication.*fenced"):
        with authority.publication_guard(PublicationOwner.LEGACY, 1):
            pytest.fail("a fenced writer reached publication")


def test_publication_intent_survives_unknown_post_and_only_reads_back(tmp_path):
    path = tmp_path / "cutover.json"
    authority = installed(path)
    calls = []
    args = dict(
        sha="a" * 40,
        context="Hunter Merge Readiness",
        state="success",
        description="ready",
        target_url="https://github.com/fafa33/Project-Hunter/actions/runs/123",
    )

    def uncertain(intent):
        calls.append(intent)
        raise TimeoutError("reply lost")

    with pytest.raises(TimeoutError):
        with authority.publication_guard(PublicationOwner.LEGACY, 1) as session:
            session.publish(**args, readback=lambda _: None, write=uncertain)
    pending = CutoverAuthority(path).load().publication_intent
    assert pending.status_id is None and pending.sequence == 1
    assert pending.nonce in pending.target_url
    with pytest.raises(ValueError, match="unknown"):
        with CutoverAuthority(path).publication_guard(PublicationOwner.LEGACY, 1) as session:
            session.publish(**{**args, "sha": "b" * 40}, readback=lambda _: None, write=uncertain)
    assert len(calls) == 1
    with CutoverAuthority(path).publication_guard(PublicationOwner.LEGACY, 1) as session:
        session.reconcile_unknown(lambda intent: 51 if intent == pending else None)
    assert CutoverAuthority(path).load().publication_intent.status_id == 51
    assert len(calls) == 1


def test_publication_sequence_and_nonce_advance_only_under_live_guard(tmp_path):
    authority = installed(tmp_path / "cutover.json")
    intents = []
    args = dict(
        sha="a" * 40,
        context="Hunter Merge Readiness",
        state="pending",
        description="waiting",
        target_url="https://github.com/fafa33/Project-Hunter/actions/runs/123",
    )
    with authority.publication_guard(PublicationOwner.LEGACY, 1) as session:
        session.publish(**args, readback=lambda _: None, write=lambda intent: intents.append(intent) or 1)
        session.publish(**args, readback=lambda _: None, write=lambda intent: intents.append(intent) or 2)
    assert [intent.sequence for intent in intents] == [1, 2]
    assert intents[0].nonce != intents[1].nonce
    with pytest.raises(ValueError, match="guard"):
        session.publish(**args, readback=lambda _: None, write=lambda _: 3)


def test_publication_intent_is_durable_before_io_and_tamper_fails_closed(tmp_path):
    import json

    path = tmp_path / "cutover.json"
    authority = installed(path)

    def write(intent):
        assert CutoverAuthority(path).load().publication_intent == intent
        return 17

    with authority.publication_guard(PublicationOwner.LEGACY, 1) as session:
        session.publish(
            sha="a" * 40,
            context="Hunter Merge Readiness",
            state="success",
            description="ready",
            target_url="https://github.com/fafa33/Project-Hunter/actions/runs/123",
            readback=lambda _: None,
            write=write,
        )
    raw = json.loads(path.read_text())
    raw["publication_intent"]["sha"] = "b" * 40
    path.write_text(json.dumps(raw))
    with pytest.raises(ValueError, match="publication"):
        authority.load()


def test_ack_persistence_failure_requires_readback_without_another_post(tmp_path, monkeypatch):
    authority = installed(tmp_path / "state.json")
    original = authority._write
    posts = []

    def fail_ack(record):
        if record.publication_intent is not None and record.publication_intent.status_id is not None:
            raise OSError("ack fsync failed")
        original(record)

    monkeypatch.setattr(authority, "_write", fail_ack)
    with pytest.raises(OSError):
        with authority.publication_guard(PublicationOwner.LEGACY, 1) as session:
            session.publish(
                sha="a" * 40,
                context="Hunter Merge Readiness",
                state="success",
                description="ready",
                target_url="https://github.com/fafa33/Project-Hunter/actions/runs/123",
                readback=lambda _: None,
                write=lambda intent: posts.append(intent) or 11,
            )
    assert authority.load().publication_intent.status_id is None
    monkeypatch.setattr(authority, "_write", original)
    with authority.publication_guard(PublicationOwner.LEGACY, 1) as session:
        session.reconcile_unknown(lambda _: 11)
    assert authority.load().publication_intent.status_id == 11 and len(posts) == 1


def test_unknown_publication_survives_successor_fence_and_rollback(tmp_path):
    authority = enabled(tmp_path / "state.json")

    def uncertain(_):
        raise TimeoutError("lost response")

    with pytest.raises(TimeoutError):
        with authority.publication_guard(PublicationOwner.NEW, 1) as session:
            session.publish(
                sha="a" * 40,
                context="Hunter Merge Readiness",
                state="success",
                description="ready",
                target_url="https://github.com/fafa33/Project-Hunter/actions/runs/123",
                readback=lambda _: None,
                write=uncertain,
            )
    pending = authority.load().publication_intent
    authority.fence_successor(ev(EvidenceKind.ROLLBACK_EXCLUDED))
    authority.rollback(ev(EvidenceKind.TRANSFER_AUTHORIZED))
    assert authority.load().publication_intent == pending
    for owner in PublicationOwner:
        with pytest.raises(ValueError, match="fenced"):
            with authority.publication_guard(owner, 1):
                pytest.fail("rollback admitted a writer")


@pytest.mark.parametrize(
    "field,value", [("nonce", "0" * 64), ("sequence", 0), ("owner", "foreign"), ("status_id", True), ("context", False)]
)
def test_publication_corruption_refuses_guard(tmp_path, field, value):
    import json

    authority = installed(tmp_path / "state.json")
    with authority.publication_guard(PublicationOwner.LEGACY, 1) as session:
        session.publish(
            sha="a" * 40,
            context="Hunter Merge Readiness",
            state="pending",
            description="waiting",
            target_url="https://github.com/fafa33/Project-Hunter/actions/runs/123",
            readback=lambda _: None,
            write=lambda _: 17,
        )
    raw = json.loads(authority.path.read_text())
    raw["publication_intent"][field] = value
    authority.path.write_text(json.dumps(raw))
    with pytest.raises(ValueError, match="publication"):
        authority.load()


def test_cross_process_unknown_post_blocks_competing_publisher(tmp_path):
    import os
    import subprocess
    import sys
    import time
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    import hunter.governance_cutover.authority as module

    path = tmp_path / "state.json"
    authority = installed(path)
    entered = tmp_path / "entered"
    release = tmp_path / "release"
    program = """
import sys,time
from pathlib import Path
from hunter.governance_cutover import CutoverAuthority,PublicationOwner
path,entered,release=map(Path,sys.argv[1:])
def write(intent):
    entered.touch()
    deadline=time.monotonic()+10
    while not release.exists():
        if time.monotonic()>deadline:raise RuntimeError('release timeout')
        time.sleep(0.01)
    raise TimeoutError('accepted, no response')
try:
    with CutoverAuthority(path).publication_guard(PublicationOwner.LEGACY,1) as session:
        session.publish(sha='a'*40,context='Hunter Merge Readiness',state='success',description='ready',
                        target_url='https://github.com/fafa33/Project-Hunter/actions/runs/123',
                        readback=lambda _:None,write=write)
except TimeoutError:
    pass
"""
    environment = {**os.environ, "PYTHONPATH": str(Path(module.__file__).resolve().parents[2])}
    child = subprocess.Popen([sys.executable, "-c", program, str(path), str(entered), str(release)], env=environment)
    posts = []
    trying = Event()

    def competitor():
        trying.set()
        with authority.publication_guard(PublicationOwner.LEGACY, 1) as session:
            session.publish(
                sha="b" * 40,
                context="Hunter Merge Readiness",
                state="pending",
                description="changed",
                target_url="https://github.com/fafa33/Project-Hunter/actions/runs/456",
                readback=lambda _: None,
                write=lambda intent: posts.append(intent) or 19,
            )

    try:
        deadline = time.monotonic() + 10
        while not entered.exists():
            assert time.monotonic() < deadline
            time.sleep(0.01)
        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(competitor)
            assert trying.wait(5)
            release.touch()
            with pytest.raises(ValueError, match="unknown"):
                future.result(timeout=10)
        assert child.wait(timeout=10) == 0
        assert posts == [] and authority.load().publication_intent.sequence == 1
    finally:
        release.touch()
        if child.poll() is None:
            child.terminate()
            child.wait(timeout=5)


def test_successor_enablement_waits_for_unknown_legacy_publication(tmp_path):
    authority = candidate(tmp_path / "state.json")

    def uncertain(_):
        raise TimeoutError("reply lost")

    with pytest.raises(TimeoutError):
        with authority.publication_guard(PublicationOwner.LEGACY, 1) as session:
            session.publish(
                sha="a" * 40,
                context="Hunter Merge Readiness",
                state="success",
                description="ready",
                target_url="https://github.com/fafa33/Project-Hunter/actions/runs/123",
                readback=lambda _: None,
                write=uncertain,
            )
    authority.fence_legacy(
        ev(EvidenceKind.FENCING_VERIFIED),
        workflow_disabled=True,
        triggers_removed=True,
        writers_fenced=True,
        consumers_switched=True,
    )
    authority.transition(CutoverState.LEGACY_AUTHORITY_DISABLED)
    with pytest.raises(ValueError, match="publication.*unknown"):
        authority.transition(CutoverState.NEW_AUTHORITY_ENABLED, ev(EvidenceKind.TRANSFER_AUTHORIZED))
    authority.reconcile_publication(lambda _: 53)
    assert authority.load().state == CutoverState.LEGACY_AUTHORITY_DISABLED
    assert not authority.publication_allowed(PublicationOwner.LEGACY, 1)
    authority.transition(CutoverState.NEW_AUTHORITY_ENABLED, ev(EvidenceKind.TRANSFER_AUTHORIZED))
    assert authority.publication_allowed(PublicationOwner.NEW, 1)


def test_read_only_reconciliation_never_releases_rollback_hold(tmp_path):
    authority = enabled(tmp_path / "state.json")

    def uncertain(_):
        raise TimeoutError("reply lost")

    with pytest.raises(TimeoutError):
        with authority.publication_guard(PublicationOwner.NEW, 1) as session:
            session.publish(
                sha="a" * 40,
                context="Hunter Merge Readiness",
                state="success",
                description="ready",
                target_url="https://github.com/fafa33/Project-Hunter/actions/runs/123",
                readback=lambda _: None,
                write=uncertain,
            )
    authority.fence_successor(ev(EvidenceKind.ROLLBACK_EXCLUDED))
    authority.rollback(ev(EvidenceKind.TRANSFER_AUTHORIZED))
    with pytest.raises(ValueError, match="unknown"):
        authority.reconcile_publication(lambda _: None)
    authority.reconcile_publication(lambda _: 61)
    assert authority.load().rollback_hold is True
    assert authority.load().publication_intent.status_id == 61
    assert all(not authority.publication_allowed(owner, 1) for owner in PublicationOwner)


def test_588_canonical_proof_digest_is_bound_and_legacy_intents_remain_readable(tmp_path):
    import json
    from dataclasses import replace

    from hunter.governance_cutover import PublicationOwner

    path = tmp_path / "cutover.json"
    authority = installed(path)
    with authority.publication_guard(PublicationOwner.LEGACY, 1) as publication:
        publication.publish(
            sha="a" * 40,
            context="Hunter Merge Readiness",
            state="success",
            description="ready",
            target_url="https://github.com/fafa33/Project-Hunter/actions/runs/123",
            readback=lambda _: None,
            write=lambda _: 71,
            proof_sha256="b" * 64,
        )
    intent = authority.load().publication_intent
    assert intent.proof_sha256 == "b" * 64
    assert replace(intent, proof_sha256="c" * 64).binding_digest() != intent.binding_digest()
    raw = json.loads(path.read_text())
    raw["publication_intent"]["proof_sha256"] = "c" * 64
    path.write_text(json.dumps(raw))
    with pytest.raises(ValueError):
        authority.load()
    # Old intents omitted this optional transport binding, so their exact digest survives.
    legacy = replace(intent, proof_sha256="")
    legacy = replace(legacy, binding_sha256=legacy.binding_digest())
    raw["publication_intent"] = {k: v for k, v in vars(legacy).items() if k != "proof_sha256"}
    path.write_text(json.dumps(raw))
    assert authority.load().publication_intent == legacy
