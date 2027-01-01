from __future__ import annotations

import json
from pathlib import Path

import pytest

from hunter.evidence_intelligence.controlled_learning_integration import (
    ControlledLearningIntegrationError,
    integrate_learning_ledger,
)
from hunter.evidence_intelligence.incremental_knowledge_learning import build_learning_ledger

REGISTRY = Path("docs/DEFECT_REGISTRY.json")
HEAD = "a" * 40
BASE = "b" * 40


def observation(classification="confirmed"):
    family = next(f for f in json.loads(REGISTRY.read_text())["families"] if f["id"] == "DFF-008")
    return {
        "source": "sonar",
        "provider": "sonar",
        "event_id": "issue-504",
        "source_pr": 504,
        "reviewed_head_sha": HEAD,
        "reviewed_base_sha": BASE,
        "reviewer": "deterministic-fixture",
        "path": "scripts/hunter_knowledge_extraction.py",
        "line": 1,
        "message": "validated recurrence",
        "availability": "available",
        "classification": classification,
        "invariant": family["invariant"] if classification == "confirmed" else "",
        "affected_paths": ["scripts/hunter_knowledge_extraction.py"] if classification == "confirmed" else [],
        "fix_reference": "PR #504 focused remediation" if classification == "confirmed" else "",
        "regression_evidence": (
            [
                "tests/test_controlled_learning_integration.py::test_existing_family_ledger_produces_candidate_without_persisting"
            ]
            if classification == "confirmed"
            else []
        ),
        "claimed_family_id": "DFF-008" if classification == "confirmed" else None,
    }


@pytest.fixture(autouse=True)
def _canonical_registry_target(monkeypatch, tmp_path):
    from hunter.evidence_intelligence import controlled_learning_integration as module

    registry = tmp_path / "DEFECT_REGISTRY.json"
    registry.write_bytes(REGISTRY.read_bytes())
    monkeypatch.setattr(module, "CANONICAL_DEFECT_REGISTRY", registry)
    monkeypatch.setattr(module, "CANONICAL_LEARNING_LEDGER", tmp_path / "hunter-learning-ledger.json")


def test_existing_family_ledger_produces_candidate_without_persisting():
    before = REGISTRY.read_bytes()
    ledger = build_learning_ledger(504, HEAD, BASE, [observation()], REGISTRY)
    result = integrate_learning_ledger(ledger, before)
    assert result.changed is True and len(result.integrated_proposal_ids) == 1
    assert REGISTRY.read_bytes() == before
    candidate = json.loads(result.registry_bytes)
    family = next(f for f in candidate["families"] if f["id"] == "DFF-008")
    assert any("issue-504" in source for source in family["sources"])


def test_non_existing_family_outcomes_never_integrate():
    ledger = build_learning_ledger(504, HEAD, BASE, [observation("false-positive")], REGISTRY)
    result = integrate_learning_ledger(ledger, REGISTRY.read_bytes())
    assert result.changed is False and result.integrated_proposal_ids == () and result.skipped_items == 1


def test_tampered_ledger_fails_closed():
    ledger = build_learning_ledger(504, HEAD, BASE, [observation()], REGISTRY)
    ledger["reviewed_head_sha"] = "c" * 40
    with pytest.raises(ControlledLearningIntegrationError, match="digest"):
        integrate_learning_ledger(ledger, REGISTRY.read_bytes())


def test_tampered_existing_family_proposal_fails_replay():
    ledger = build_learning_ledger(504, HEAD, BASE, [observation()], REGISTRY)
    ledger["items"][0]["proposal"]["canonical_family_id"] = "DFF-004"
    body = dict(ledger)
    body.pop("ledger_digest")
    import hashlib

    ledger["ledger_digest"] = hashlib.sha256(
        json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
    ).hexdigest()
    with pytest.raises(ControlledLearningIntegrationError, match="replay"):
        integrate_learning_ledger(ledger, REGISTRY.read_bytes())


def test_materialize_verified_ledger_atomically_updates_candidate_registry(tmp_path):
    from hunter.evidence_intelligence.controlled_learning_integration import materialize_learning_ledger

    registry = tmp_path / "DEFECT_REGISTRY.json"
    registry.write_bytes(REGISTRY.read_bytes())
    ledger = build_learning_ledger(504, HEAD, BASE, [observation()], registry)
    ledger_path = tmp_path / "hunter-learning-ledger.json"
    ledger_path.write_text(json.dumps(ledger), encoding="utf-8")

    result = materialize_learning_ledger()

    assert result.changed is True
    assert registry.read_bytes() == result.registry_bytes
    family = next(f for f in json.loads(registry.read_text())["families"] if f["id"] == "DFF-008")
    assert any("issue-504" in source for source in family["sources"])


def test_materialize_replay_is_idempotent(tmp_path):
    from hunter.evidence_intelligence.controlled_learning_integration import materialize_learning_ledger

    registry = tmp_path / "DEFECT_REGISTRY.json"
    registry.write_bytes(REGISTRY.read_bytes())
    ledger = build_learning_ledger(504, HEAD, BASE, [observation()], registry)
    ledger_path = tmp_path / "hunter-learning-ledger.json"
    ledger_path.write_text(json.dumps(ledger), encoding="utf-8")
    first = materialize_learning_ledger()
    before = registry.read_bytes()

    # Replaying the exact same accepted ledger is a no-op, not an error.
    second = materialize_learning_ledger()

    assert registry.read_bytes() == second.registry_bytes
    family = next(f for f in json.loads(registry.read_text())["families"] if f["id"] == "DFF-008")
    assert sum("issue-504" in source for source in family["sources"]) == 1
    assert first.changed is True
    assert registry.read_bytes() == before


def test_materialize_tampered_ledger_leaves_registry_unchanged(tmp_path):
    from hunter.evidence_intelligence.controlled_learning_integration import materialize_learning_ledger

    registry = tmp_path / "DEFECT_REGISTRY.json"
    registry.write_bytes(REGISTRY.read_bytes())
    before = registry.read_bytes()
    ledger = build_learning_ledger(504, HEAD, BASE, [observation()], registry)
    ledger["reviewed_head_sha"] = "c" * 40
    ledger_path = tmp_path / "hunter-learning-ledger.json"
    ledger_path.write_text(json.dumps(ledger), encoding="utf-8")

    with pytest.raises(ControlledLearningIntegrationError, match="digest"):
        materialize_learning_ledger()
    assert registry.read_bytes() == before


def test_materialize_non_defect_evidence_never_mutates_registry(tmp_path):
    from hunter.evidence_intelligence.controlled_learning_integration import materialize_learning_ledger

    registry = tmp_path / "DEFECT_REGISTRY.json"
    registry.write_bytes(REGISTRY.read_bytes())
    before = registry.read_bytes()
    ledger = build_learning_ledger(504, HEAD, BASE, [observation("provider-unavailable")], registry)
    ledger_path = tmp_path / "hunter-learning-ledger.json"
    ledger_path.write_text(json.dumps(ledger), encoding="utf-8")

    result = materialize_learning_ledger()
    assert result.changed is False
    assert registry.read_bytes() == before


def test_materialize_replay_rejects_tampered_full_proposal_contract(tmp_path):
    from hunter.evidence_intelligence.controlled_learning_integration import materialize_learning_ledger

    registry = tmp_path / "DEFECT_REGISTRY.json"
    registry.write_bytes(REGISTRY.read_bytes())
    ledger = build_learning_ledger(504, HEAD, BASE, [observation()], registry)
    ledger_path = tmp_path / "hunter-learning-ledger.json"
    ledger_path.write_text(json.dumps(ledger), encoding="utf-8")
    materialize_learning_ledger()

    ledger["items"][0]["proposal"]["schema_version"] = "tampered-schema"
    ledger["items"][0]["proposal"]["canonical_write_authorized"] = True
    ledger["items"][0]["proposal"]["proposal_id"] = "tampered-proposal"
    body = dict(ledger)
    body.pop("ledger_digest")
    import hashlib

    ledger["ledger_digest"] = hashlib.sha256(
        json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
    ).hexdigest()
    ledger_path.write_text(json.dumps(ledger), encoding="utf-8")

    with pytest.raises(ControlledLearningIntegrationError, match="does not replay"):
        materialize_learning_ledger()


def test_materialize_detects_concurrent_registry_change_before_replace(tmp_path, monkeypatch):
    from hunter.evidence_intelligence import controlled_learning_integration as module

    registry = tmp_path / "DEFECT_REGISTRY.json"
    registry.write_bytes(REGISTRY.read_bytes())
    ledger = build_learning_ledger(504, HEAD, BASE, [observation()], registry)
    ledger_path = tmp_path / "hunter-learning-ledger.json"
    ledger_path.write_text(json.dumps(ledger), encoding="utf-8")
    real_integrate = module.integrate_learning_ledger

    def racing_integrate(payload, snapshot, *, verified_knowledge=None):
        assert verified_knowledge is None
        result = real_integrate(payload, snapshot, verified_knowledge=verified_knowledge)
        registry.write_bytes(snapshot + b"\n")
        return result

    monkeypatch.setattr(module, "integrate_learning_ledger", racing_integrate)
    with pytest.raises(ControlledLearningIntegrationError, match="changed during"):
        module.materialize_learning_ledger()
    assert registry.read_bytes() == REGISTRY.read_bytes() + b"\n"


def test_materialization_cli_has_no_caller_selected_registry_write_target():
    script = Path("scripts/hunter_materialize_learning_candidate.py").read_text(encoding="utf-8")
    assert 'add_argument("--registry"' not in script
    assert 'add_argument("ledger"' not in script
    assert 'registry = Path("docs/DEFECT_REGISTRY.json")' not in script


@pytest.mark.parametrize("count", [1, 2])
def test_scoped_dff099_canonical_replay_requires_signed_receipt(tmp_path, count):
    import json
    import subprocess

    from test_hunter_knowledge_learning_workflow import _fixture_registry_commit
    from test_incremental_knowledge_learning import scoped_dff099_observation
    from test_issue_agent_knowledge import KEY, REVIEWERS, TRUST, recorded_by, trusted

    from hunter.automation import issue_agent_knowledge as knowledge
    from hunter.automation import issue_agent_state as state
    from hunter.evidence_intelligence.controlled_learning_integration import integrate_learning_ledger
    from hunter.evidence_intelligence.incremental_knowledge_learning import build_learning_ledger

    raw = scoped_dff099_observation()
    import copy

    observations = [raw]
    if count == 2:
        second = copy.deepcopy(raw)
        second["event_id"] = "review-comment-5057007274"
        second["owner_adjudication"]["opening_comment_id"] = 5057007274
        second["owner_adjudication"]["reply_comment_id"] = 5061033158
        observations.append(second)
    registry, writer_head = _fixture_registry_commit(tmp_path)
    registry_bytes = registry.read_bytes()
    ledger = build_learning_ledger(861, raw["reviewed_head_sha"], raw["reviewed_base_sha"], observations, registry)
    pending = integrate_learning_ledger(ledger, registry_bytes)
    assert not pending.changed and pending.pending_adjudication == count
    remote = tmp_path / "scoped-remote.git"
    subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True)
    store = state.GitLedgerStore(str(remote), workdir=tmp_path / "scoped-reader")
    empty = knowledge.KnowledgeView(repository_id=1)

    def applies(family: str, path: str) -> bool:
        return family == "DFF-099" and path == raw["path"]

    ingestion, refused = knowledge.ingestion_writes(
        empty, observations, repository_id=1, trusted_reviewers=REVIEWERS, applicability=applies
    )
    assert not refused
    receipts, refused = knowledge.receipt_writes(
        empty,
        observations,
        repository_id=1,
        trusted_reviewers=REVIEWERS,
        applicability=applies,
        exact_head=raw["reviewed_head_sha"],
        scoped_registry=registry,
        repository="fafa33/Project-Hunter",
        owner_login="fafa33",
    )
    assert not refused
    knowledge.append(
        store,
        [*ingestion, *receipts],
        trust=TRUST,
        provenance=trusted,
        signing_key=KEY,
        recorded_by={**recorded_by(), "head_sha": writer_head, "role": "knowledge-ingest"},
        recorded_at="2026-10-04T12:00:00Z",
        v2_registry=registry,
        repository="fafa33/Project-Hunter",
        owner_login="fafa33",
    )
    _, view = knowledge.read(store, trust=TRUST, provenance=trusted)
    result = integrate_learning_ledger(ledger, registry_bytes, verified_knowledge=view)
    assert result.changed and result.pending_adjudication == 0
    assert result.integrated_proposal_ids == tuple(item["proposal"]["proposal_id"] for item in ledger["items"])
    if count == 2:
        import hashlib

        forged = copy.deepcopy(ledger)
        forged["items"][1]["proposal"]["registry_digest"] = "0" * 64
        body = {key: value for key, value in forged.items() if key != "ledger_digest"}
        forged["ledger_digest"] = hashlib.sha256(
            json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
        ).hexdigest()
        with pytest.raises(ControlledLearningIntegrationError, match="replay"):
            integrate_learning_ledger(forged, registry_bytes, verified_knowledge=view)
        assert registry.read_bytes() == registry_bytes
    before, after = json.loads(registry_bytes), json.loads(result.registry_bytes)
    old_family = next(f for f in before["families"] if f["id"] == "DFF-099")
    new_family = next(f for f in after["families"] if f["id"] == "DFF-099")
    assert old_family["invariant"] == new_family["invariant"]
    assert old_family["learning_clauses"] == new_family["learning_clauses"]
    assert len(new_family["sources"]) == len(old_family["sources"]) + count
    assert raw["owner_adjudication"]["reply_sha256"] in new_family["sources"][-1]
    assert not integrate_learning_ledger(ledger, result.registry_bytes, verified_knowledge=view).changed
    # Fresh plan on already integrated protected bytes preserves idempotency even as registry digest evolves.
    registry.write_bytes(result.registry_bytes)
    fresh = build_learning_ledger(861, raw["reviewed_head_sha"], raw["reviewed_base_sha"], observations, registry)
    assert not integrate_learning_ledger(fresh, result.registry_bytes, verified_knowledge=view).changed
