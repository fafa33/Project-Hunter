from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import hunter_issue_agent_lifecycle as lifecycle
import hunter_merge_readiness_v2 as readiness


class Governance:
    def __init__(self) -> None:
        self.checks: list[dict[str, Any]] = []
        self.posts = 0
        self.patches = 0

    def request_json(self, _repo: str, _token: str, method: str, path: str, body: dict | None = None) -> Any:
        if method == "GET":
            from urllib.parse import parse_qs, urlsplit

            page = int(parse_qs(urlsplit(path).query).get("page", [1])[0])
            return {"check_runs": self.checks[(page - 1) * 100 : page * 100]}
        assert body is not None
        if method == "POST":
            self.posts += 1
            self.checks.append({**body, "id": 42, "app": {"slug": "github-actions"}})
        elif method == "PATCH":
            self.patches += 1
            assert path == "check-runs/42"
            next(run for run in self.checks if run.get("id") == 42).update(body)
        return {}


class Collector:
    def __init__(self, governance: Governance) -> None:
        self.governance = governance


def test_one_check_survives_1001_polls_and_changed_verdict() -> None:
    governance = Governance()
    for _ in range(1001):
        lifecycle._publish_knowledge_receipt_check(
            Collector(governance),
            "fafa33/Project-Hunter",
            "token",
            "a" * 40,
            747,
            "success",
            "no obligation",
            obligation_fingerprint="a" * 16,
        )
    assert governance.posts == 1
    assert governance.patches == 0
    assert len(governance.checks) == 1
    lifecycle._publish_knowledge_receipt_check(
        Collector(governance),
        "fafa33/Project-Hunter",
        "token",
        "a" * 40,
        747,
        "failure",
        "finding unresolved",
        obligation_fingerprint="b" * 16,
    )
    assert governance.posts == 1
    assert governance.checks[0]["conclusion"] == "failure"
    assert governance.patches == 1
    governance.checks[0]["completed_at"] = (datetime.now(UTC) - timedelta(minutes=31)).isoformat()
    result = lifecycle._publish_knowledge_receipt_check(
        Collector(governance),
        "fafa33/Project-Hunter",
        "token",
        "a" * 40,
        747,
        "failure",
        "finding unresolved",
        obligation_fingerprint="b" * 16,
    )
    assert result is True
    assert governance.patches == 2


def test_stale_foreign_and_wrong_head_checks_fail_closed() -> None:
    now = datetime.now(UTC)
    check = {
        "name": "Hunter Knowledge Receipt / PR #747",
        "external_id": "knowledge-receipt:v1:747:" + "a" * 40,
        "head_sha": "a" * 40,
        "app": {"slug": "github-actions"},
        "status": "completed",
        "conclusion": "success",
        "completed_at": now.isoformat(),
        "output": {"summary": "no obligation [rt:" + "a" * 16 + "]"},
    }
    assert readiness.knowledge_receipt_verdict_from_checks([check], 747, "a" * 40)[0] == "success"
    assert readiness.knowledge_receipt_verdict_from_checks([check], 747, "b" * 40)[0] == "pending"
    assert (
        readiness.knowledge_receipt_verdict_from_checks([{**check, "app": {"slug": "foreign"}}], 747, "a" * 40)[0]
        == "pending"
    )
    assert (
        readiness.knowledge_receipt_verdict_from_checks(
            [{**check, "completed_at": (now - timedelta(hours=2)).isoformat()}], 747, "a" * 40
        )[0]
        == "pending"
    )


def test_receipt_beyond_first_hundred_check_runs_is_patched_not_duplicated() -> None:
    governance = Governance()
    governance.checks = [
        {"id": index, "name": f"unrelated-{index}", "app": {"slug": "github-actions"}} for index in range(100)
    ] + [
        {
            "id": 42,
            "name": "Hunter Knowledge Receipt / PR #747",
            "external_id": "knowledge-receipt:v1:747:" + "a" * 40,
            "app": {"slug": "github-actions"},
        }
    ]
    lifecycle._publish_knowledge_receipt_check(
        Collector(governance),
        "fafa33/Project-Hunter",
        "token",
        "a" * 40,
        747,
        "success",
        "receipt refreshed",
        obligation_fingerprint="a" * 16,
    )
    assert governance.posts == 0
    assert governance.patches == 1
    assert len(governance.checks) == 101


def test_ambiguous_receipt_across_pages_fails_closed() -> None:
    governance = Governance()
    canonical = {
        "id": 42,
        "name": "Hunter Knowledge Receipt / PR #747",
        "external_id": "knowledge-receipt:v1:747:" + "a" * 40,
        "app": {"slug": "github-actions"},
    }
    governance.checks = (
        [canonical]
        + [{"id": index + 100, "name": f"unrelated-{index}"} for index in range(99)]
        + [{**canonical, "id": 43}]
    )
    import pytest

    with pytest.raises(ValueError, match="ambiguous canonical"):
        lifecycle._publish_knowledge_receipt_check(
            Collector(governance),
            "fafa33/Project-Hunter",
            "token",
            "a" * 40,
            747,
            "success",
            "receipt refreshed",
            obligation_fingerprint="a" * 16,
        )
    assert governance.posts == governance.patches == 0


def test_sonar_unavailability_cannot_overwrite_known_material_failure():
    governance = Governance()
    collector = Collector(governance)
    args = (collector, "fafa33/Project-Hunter", "token", "a" * 40, 747)
    assert lifecycle._publish_knowledge_receipt_check(
        *args, "failure", "Sonar material findings unresolved: 1", obligation_fingerprint="a" * 16
    )
    assert not lifecycle._publish_knowledge_receipt_check(
        *args, "success", "no obligation", obligation_fingerprint="a" * 16
    )
    assert governance.patches == 0
    assert governance.checks[0]["conclusion"] == "failure"
    assert not lifecycle._publish_knowledge_receipt_check(*args, "failure", "another failure")
    assert governance.patches == 0


def test_receipt_inventory_stops_at_budget_without_writing(monkeypatch):
    import pytest

    class ManyChecks(Governance):
        reads = 0

        def request_json(self, repo, token, method, path, body=None):
            if method == "GET":
                self.reads += 1
            return super().request_json(repo, token, method, path, body)

    monkeypatch.setattr(lifecycle, "KNOWLEDGE_RECEIPT_MAX_CHECK_PAGES", 3, raising=False)
    governance = ManyChecks()
    governance.checks = [
        {"id": index + 100, "name": f"unrelated-{index}", "app": {"slug": "github-actions"}} for index in range(300)
    ]
    governance.checks[0] = {
        "id": 42,
        "name": "Hunter Knowledge Receipt / PR #747",
        "external_id": "knowledge-receipt:v1:747:" + "a" * 40,
        "app": {"slug": "github-actions"},
    }
    with pytest.raises(ValueError, match="inventory exceeds"):
        lifecycle._publish_knowledge_receipt_check(
            Collector(governance), "fafa33/Project-Hunter", "token", "a" * 40, 747, "success", "receipt refreshed"
        )
    assert governance.reads == 3
    assert governance.posts == governance.patches == 0
