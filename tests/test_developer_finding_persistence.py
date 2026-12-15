from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from hunter.intelligence.engines.developer.foundation import DeveloperFoundationIntelligenceEngine
from hunter.intelligence.engines.developer.persistence import DeveloperShadowPersistence, VerifiedDeveloperInput
from hunter.intelligence.engines.service import IntelligenceEngineService
from hunter.intelligence.evidence import Evidence
from hunter.persistence.models import AnalyticalReplaySpec, QuerySpec
from hunter.persistence.sql import SessionFactory, UnitOfWork, create_schema, create_sqlite_engine

NOW = datetime(2026, 12, 12, 2, 0, tzinfo=UTC)


def _run(repository, candidate="test-candidate-a", evaluate=NOW, *, engine=None):
    evidence = Evidence(
        f"evidence-{candidate}",
        "test",
        NOW,
        1.0,
        1.0,
        f"https://github.com/example/{candidate}",
        {"full_name": f"example/{candidate}", "open_issues": 0, "commits_365d": 3},
        {"evidence_contract": "github_repository_profile"},
    )
    inputs = VerifiedDeveloperInput(
        candidate,
        "a" * 64,
        "b" * 64,
        "c" * 64,
        (evidence,),
        ((evidence.id, "d" * 64),),
    )
    sink = DeveloperShadowPersistence(repository, inputs, lambda: NOW + timedelta(seconds=1))
    batch = IntelligenceEngineService(sink).execute(
        engine or DeveloperFoundationIntelligenceEngine(),
        candidate_id=candidate,
        as_of=NOW,
        evaluated_at=evaluate,
        engine_configuration_fingerprint="c" * 64,
    )
    return batch, sink.record_ids


def test_replay_is_candidate_scoped_and_known_honest():
    sql = create_sqlite_engine()
    create_schema(sql)
    with UnitOfWork(SessionFactory(sql)) as uow:
        assert uow.repositories is not None
        repo = uow.repositories.analytical_records()
        a, a_ids = _run(repo)
        b, b_ids = _run(repo, "test-candidate-b")
        assert a.findings and b.findings
        assert set(a_ids).isdisjoint(b_ids)
        assert _run(repo)[1] == a_ids
        assert len(repo.query(QuerySpec())) == len(a_ids) + len(b_ids)
        for record in repo.load_many(a_ids + b_ids):
            assert repo.strict_known(AnalyticalReplaySpec(record.logical_identity, NOW, NOW)) is None
            assert repo.strict_known(AnalyticalReplaySpec(record.logical_identity, NOW, record.recorded_at)) == record


def test_new_run_cannot_rewrite_same_logical_finding_without_supersession():
    sql = create_sqlite_engine()
    create_schema(sql)
    with UnitOfWork(SessionFactory(sql)) as uow:
        assert uow.repositories is not None
        repo = uow.repositories.analytical_records()
        _, ids = _run(repo)
        with pytest.raises(ValueError, match="supersession"):
            _run(repo, evaluate=NOW + timedelta(microseconds=1))
        assert len(repo.query(QuerySpec())) == len(ids)


def test_developer_rejects_duplicate_batch_before_any_write():
    class DuplicateFindingEngine(DeveloperFoundationIntelligenceEngine):
        def analyze(self, evidence, context):
            batch = super().analyze(evidence, context)
            return replace(batch, findings=(*batch.findings, batch.findings[0]))

    sql = create_sqlite_engine()
    create_schema(sql)
    with UnitOfWork(SessionFactory(sql)) as uow:
        assert uow.repositories is not None
        repo = uow.repositories.analytical_records()
        with pytest.raises(ValueError, match="duplicate finding"):
            _run(repo, engine=DuplicateFindingEngine())
        assert not repo.query(QuerySpec())


def test_developer_replay_checks_cutoff_and_external_binding():
    from hunter.intelligence.engines.developer.persistence import replay_developer_finding

    sql = create_sqlite_engine()
    create_schema(sql)
    with UnitOfWork(SessionFactory(sql)) as uow:
        assert uow.repositories is not None
        repo = uow.repositories.analytical_records()
        batch, ids = _run(repo)
        record = repo.load(ids[0])
        assert record is not None
        binding = dict(candidate_id=batch.candidate_id, registry_row_digest="a" * 64, capture_sha256="b" * 64)
        early = AnalyticalReplaySpec(record.logical_identity, NOW, NOW)
        later = AnalyticalReplaySpec(record.logical_identity, NOW, record.recorded_at)
        assert replay_developer_finding(repo, early, **binding) is None
        assert replay_developer_finding(repo, later, **binding) == batch.findings[0]
        with pytest.raises(ValueError, match="binding"):
            replay_developer_finding(repo, later, **(binding | {"registry_row_digest": "0" * 64}))
