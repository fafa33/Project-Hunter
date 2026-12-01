"""Issue #794: control-plane completions must not multiply candidate reads."""

import io
import urllib.error

import hunter_github_transport as transport
import hunter_merge_readiness_v2 as readiness
import pytest


@pytest.mark.parametrize("producer", ["Hunter Governance Review Reconcile", "Hunter / Issue Agent Knowledge"])
def test_control_completion_uses_authoritative_pr_associations(monkeypatch, producer):
    monkeypatch.setenv("GITHUB_EVENT_NAME", "workflow_run")
    monkeypatch.setattr(
        readiness,
        "event_payload",
        lambda: {
            "workflow_run": {
                "name": producer,
                "head_sha": "a" * 40,
                "pull_requests": [{"number": 794}, {"number": 795}, {"number": 794}],
            }
        },
    )
    calls = []

    def request(method, path, payload=None):
        calls.append((method, path))
        return [{"number": 788}, {"number": 794}, {"number": 795}]

    monkeypatch.setattr(readiness, "request_json", request)
    assert readiness.candidate_prs() == (794, 795)
    assert calls == []


@pytest.mark.parametrize("producer", ["Hunter Governance Review Reconcile", "Hunter / Issue Agent Knowledge"])
def test_unscoped_control_completion_cannot_silently_sweep(monkeypatch, producer):
    monkeypatch.setenv("GITHUB_EVENT_NAME", "workflow_run")
    monkeypatch.setattr(
        readiness,
        "event_payload",
        lambda: {"workflow_run": {"name": producer, "head_sha": "a" * 40, "pull_requests": []}},
    )
    calls = []

    def request(method, path, payload=None):
        calls.append((method, path))
        return []

    monkeypatch.setattr(readiness, "request_json", request)
    # A missing identity may be explicitly refused, but cannot authorize a sweep.
    try:
        readiness.candidate_prs()
    except ValueError:
        pass
    assert calls == []


@pytest.mark.parametrize(
    ("status", "body"),
    [(403, "API rate limit exceeded for installation"), (429, "secondary rate limit")],
)
def test_exhausted_api_budget_does_not_retry_before_server_cooldown(status, body):
    calls = []
    sleeps = []

    def exhausted():
        calls.append(1)
        raise urllib.error.HTTPError(
            "https://api.github.com/test",
            status,
            "rate limited",
            {"Retry-After": "3600", "X-RateLimit-Remaining": "0"},
            io.BytesIO(body.encode()),
        )

    with pytest.raises(transport.GitHubRequestError):
        transport.execute_with_retry(exhausted, what="budget regression", sleeper=sleeps.append)
    assert len(calls) == 1
    assert sleeps == []


def test_scheduled_recovery_still_discovers_open_candidates(monkeypatch):
    monkeypatch.setenv("GITHUB_EVENT_NAME", "schedule")
    monkeypatch.setattr(readiness, "event_payload", lambda: {})
    calls = []

    def request(method, path, payload=None):
        calls.append((method, path))
        return [{"number": 794}, {"number": 795}]

    monkeypatch.setattr(readiness, "request_json", request)
    assert readiness.candidate_prs() == (794, 795)
    assert len(calls) == 1
