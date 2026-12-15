from datetime import UTC, datetime

import pytest

from hunter.intelligence.engines.developer.foundation import DeveloperFoundationIntelligenceEngine
from hunter.intelligence.engines.service import IntelligenceEngineService
from hunter.intelligence.evidence import Evidence

NOW = datetime(2026, 12, 12, 2, 0, tzinfo=UTC)


class ShadowCapture:
    def __init__(self, ev):
        self.ev = ev
        self.out = None

    def load_engine_evidence(self, candidate_id):
        return self.ev

    def persist_authorized_findings(self, batch):
        self.out = batch


def evidence(payload, name="x/test"):
    return Evidence(
        name,
        "github",
        NOW,
        1.0,
        1.0,
        f"https://github.com/{name}",
        {"full_name": name, **payload},
        {"evidence_contract": "github_repository_profile"},
    )


def run(*items):
    capture = ShadowCapture(items)
    batch = IntelligenceEngineService(capture).execute(
        DeveloperFoundationIntelligenceEngine(),
        candidate_id="developer-software-control",
        as_of=NOW,
        evaluated_at=NOW,
        engine_configuration_fingerprint="regression",
    )
    assert batch == capture.out
    return {f.finding_type: f.explanation for f in batch.findings}


@pytest.mark.parametrize(
    "kind,payload,expected",
    [
        ("maintenance_state", {"open_issues": 36}, "36 open and unknown closed"),
        ("maintenance_state", {"open_issues": 0, "closed_issues": 0}, "0 open and 0 closed"),
        ("maintenance_state", {"closed_issues": 2}, "unknown open and 2 closed"),
        ("development_continuity", {"commits_365d": 24}, "30d=unknown, 90d=unknown, 365d=24"),
        ("development_continuity", {"commits_30d": 0, "commits_90d": 0, "commits_365d": 24}, "30d=0, 90d=0, 365d=24"),
        ("repository_activity", {"updated_at": "2026-12-10"}, "observed commit records: unknown"),
        ("repository_activity", {"commit_count": 0, "commits_365d": 24}, "observed commit records: 0"),
        ("contributor_diversity", {"contributors_count": 7}, "7 contributors and unknown active"),
        ("release_cadence", {"latest_release": "v1"}, "unknown release records and unknown tag records"),
        ("release_cadence", {"latest_release": "v1", "releases": 0, "tags": []}, "0 release records and 0 tag records"),
        ("archival_state", {"archived": False}, "disabled repositories: unknown"),
        ("archival_state", {"archived": False, "disabled": False}, "disabled repositories: none"),
    ],
)
def test_counter_and_flag_boundary(kind, payload, expected):
    assert expected in run(evidence(payload))[kind]


def test_a_partial_sum_is_not_the_candidate_total():
    out = run(evidence({"open_issues": 0, "closed_issues": 4}), evidence({"open_issues": 1}, "x/another"))
    assert "1 open and unknown closed" in out["maintenance_state"]


@pytest.mark.parametrize("value", [True, -3, 0.9, "unavailable"])
def test_invalid_count_is_neither_a_number_nor_zero(value):
    out = run(evidence({"updated_at": "2026-12-10", "closed_issues": value}))
    assert "unknown open and unknown closed" in out["maintenance_state"]
