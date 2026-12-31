from __future__ import annotations

import os
import pathlib
import re
import subprocess
import sys
from dataclasses import replace

import hunter_github_transport as transport
import hunter_pre_ready_review as pre_ready
import hunter_review_orchestrator as orchestrator
import pytest
import yaml

HEAD = "a" * 40
REPOSITORY_ROOT = pathlib.Path(orchestrator.__file__).resolve().parents[1]


def _five_minutes_ago():
    from datetime import UTC, datetime, timedelta

    return (datetime.now(UTC) - timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ")


def make_cycle(**overrides):
    values = {
        "pr_number": 472,
        "head_sha": HEAD,
        "state": "WAITING_FOR_REVIEWER",
        "provider_id": "",
        "trigger_id": None,
        "started_at": "2026-09-15T00:00:00Z",
        "config_digest": "d" * 64,
    }
    values.update(overrides)
    return orchestrator.ReviewCycle(**values)


def test_cycle_for_old_head_is_superseded():
    cycle = make_cycle(head_sha="a" * 40)
    assert orchestrator.classify_cycle(cycle, current_head="b" * 40) == "SUPERSEDED"


def test_waiting_cycle_is_pending_not_failure():
    cycle = make_cycle(state="WAITING_FOR_REVIEWER")
    assert orchestrator.governance_projection(cycle) == ("pending", "WAITING_FOR_REVIEWER")


def test_read_cycle_accepts_only_current_head_trusted_workflow_status(monkeypatch):
    def request(_repository, _token, _method, path, _payload=None):
        if path == "pulls/472":
            return {"state": "open", "head": {"sha": HEAD}}
        if path == f"commits/{HEAD}/statuses?per_page=100":
            # The status LIST endpoint, which is the one that carries the publisher.
            return [
                {
                    "context": "Hunter Review Orchestration / PR #472",
                    "description": f"WAITING_FOR_REVIEWER|local|0|{'d' * 64}",
                    "target_url": "https://github.com/owner/repo/actions/runs/123",
                    "created_at": "2026-09-15T00:00:00Z",
                    "creator": {"login": "github-actions[bot]"},
                }
            ]
        if path == "":
            return {"default_branch": "main"}
        if path == "commits/main":
            return {"sha": "e" * 40}
        if path == "actions/runs/123":
            return {
                "id": 123,
                "head_branch": "main",
                "head_sha": "e" * 40,
                "path": ".github/workflows/hunter-governance-review.yml",
            }
        raise AssertionError(path)

    monkeypatch.setattr(orchestrator, "request_json", request)
    state, cycle, error = orchestrator.read_cycle("owner/repo", "token", 472, HEAD)

    assert error is None
    assert state == "present"
    assert cycle is not None
    assert cycle.state == "WAITING_FOR_REVIEWER"
    assert cycle.head_sha == HEAD


def test_ready_review_request_dispatches_collector_once(monkeypatch):
    stored = {"cycle": None, "dispatches": 0}

    def read_cycle(*_args):
        cycle = stored["cycle"]
        return ("present", cycle, None) if cycle is not None else ("absent", None, None)

    monkeypatch.setattr(orchestrator, "read_cycle", read_cycle)
    monkeypatch.setattr(orchestrator, "reviewer_pool_config_digest", lambda: "d" * 64, raising=False)
    monkeypatch.setattr(orchestrator, "current_run_id", lambda: 123, raising=False)
    monkeypatch.setattr(orchestrator, "publish_cycle", lambda *_args, cycle: stored.update(cycle=cycle), raising=False)
    monkeypatch.setattr(orchestrator, "collector_liveness", lambda *_args: ("missing", 0), raising=False)
    monkeypatch.setattr(
        orchestrator,
        "dispatch_collector",
        lambda *_args: stored.update(dispatches=stored["dispatches"] + 1),
        raising=False,
    )

    first = orchestrator.ensure_collector("owner/repo", "token", 472, HEAD)
    second = orchestrator.ensure_collector("owner/repo", "token", 472, HEAD)

    assert first == second
    assert stored["dispatches"] == 1


def _absent_cycle_with_recorded_dispatches(monkeypatch) -> dict:
    """Stub an unrecorded exact head whose dispatches append real in-progress
    collector runs to the run listing ``ensure_collector`` reads back."""

    stored: dict = {"dispatches": 0}
    runs: list[dict] = []

    monkeypatch.setattr(orchestrator, "read_cycle", lambda *_args: ("absent", None, None))
    monkeypatch.setattr(orchestrator, "reviewer_pool_config_digest", lambda: "d" * 64, raising=False)
    monkeypatch.setattr(orchestrator, "current_run_id", lambda: 999, raising=False)
    monkeypatch.setattr(orchestrator, "publish_cycle", lambda *_args, **_kwargs: None, raising=False)

    def dispatch_collector(_repository, _token, pr_number, head_sha, generation_id=orchestrator.BASE_GENERATION_ID):
        stored["dispatches"] += 1
        runs.append(_collector_run("in_progress", pr_number=pr_number, head_sha=head_sha, run_id=stored["dispatches"]))

    monkeypatch.setattr(orchestrator, "dispatch_collector", dispatch_collector, raising=False)

    def request_json(_repository, _token, _method, path, _payload=None):
        assert path.startswith(f"actions/workflows/{orchestrator.COLLECTOR_WORKFLOW}/runs")
        return {"workflow_runs": runs}

    monkeypatch.setattr(orchestrator, "request_json", request_json)

    return stored


def test_a_second_call_sees_the_correlated_collector_and_does_not_redispatch(monkeypatch):
    """PR #535 live evidence (runs 36340127965 and 36340195915).

    GitHub's combined-status read (what ``read_cycle`` uses) is not guaranteed
    read-your-write consistent: a status one reconcile execution just posted
    can still be reported "absent" to a later, near-simultaneous execution of
    the same event. Both report "absent" on every call here, so only the
    collector *run* listing (a separate, directly-queried endpoint) can tell the
    second caller that this exact identity has already been dispatched.

    Scope, deliberately narrow: these two calls are serial, so the first one's
    dispatch is already visible to the second one's liveness read. This proves
    the correlated-run case converges on one dispatch. It does NOT prove two
    genuinely simultaneous reconciles cannot both dispatch -- see
    ``test_two_genuinely_simultaneous_dispatches_can_both_miss_the_correlated_run``.
    """

    stored = _absent_cycle_with_recorded_dispatches(monkeypatch)

    first = orchestrator.ensure_collector("owner/repo", "token", 472, HEAD)
    second = orchestrator.ensure_collector("owner/repo", "token", 472, HEAD)

    assert stored["dispatches"] == 1
    assert first.state == "WAITING_FOR_REVIEWER"
    assert second.state == "WAITING_FOR_REVIEWER"


def test_two_genuinely_simultaneous_dispatches_can_both_miss_the_correlated_run(monkeypatch):
    """Documents the residual window the previous test's name overclaimed.

    Two reconciles that both read the cycle status as absent *and* both read
    collector liveness before either has dispatched will each dispatch. Nothing
    in the current design closes that window: GitHub's status API has no
    compare-and-set, so publishing the durable record is not atomic with acting
    on it. The bounded recovery path in ``collector_needs_dispatch`` is what
    keeps the consequence bounded -- a redundant collector, never a false clear --
    so this is recorded as a known limitation rather than asserted away.

    Closing it needs an atomic claim (a lock/lease on the exact identity), which
    is a trust-boundary change for the owner to authorize rather than something
    to slip in while reconciling a conflict.
    """

    stored = _absent_cycle_with_recorded_dispatches(monkeypatch)
    stored["reads"] = []

    def collector_liveness(_repository, _token, _pr, _head, _generation_id=orchestrator.BASE_GENERATION_ID):
        # Read liveness before honouring any dispatch, so neither call can see
        # the other's run -- the true simultaneous case.
        stored["reads"].append(stored["dispatches"])
        return ("missing", 0)

    monkeypatch.setattr(orchestrator, "collector_liveness", collector_liveness, raising=False)

    first = orchestrator.ensure_collector("owner/repo", "token", 472, HEAD)
    second = orchestrator.ensure_collector("owner/repo", "token", 472, HEAD)

    # Both calls observed a missing correlated run: neither saw the other's.
    assert stored["reads"] == [0, 1]
    assert stored["dispatches"] == 2
    # Both still publish the same durable, non-authoritative pending state.
    assert first.state == "WAITING_FOR_REVIEWER"
    assert second.state == "WAITING_FOR_REVIEWER"


def _seconds_ago(seconds: int) -> str:
    from datetime import UTC, datetime, timedelta

    return (datetime.now(UTC) - timedelta(seconds=seconds)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _budget() -> int:
    pool, error = pre_ready.load_reviewer_pool()
    assert pool is not None and not error
    return pre_ready.reviewer_chain_worst_case_seconds(pool)


def test_an_active_correlated_collector_is_not_timed_out_on_the_nominal_deadline(monkeypatch):
    """Queue delay must not finalize a collector that is genuinely running.

    ``started_at`` is written before dispatch, so a cycle can pass the nominal
    opportunity budget while its correlated collector is still queued or in
    progress -- the collector's own job lifetime is counted from when it starts,
    not from when it was requested. Publishing REVIEW_TIMED_OUT there ends the
    opportunity while a live collector can still publish a competing result for
    the same exact head.
    """

    budget = _budget()
    cycle = make_cycle(trigger_id=123, started_at=_seconds_ago(budget + 60))
    stored = _ensure_harness(monkeypatch, cycle, [_collector_run("queued")])

    result = orchestrator.ensure_collector("owner/repo", "token", 472, HEAD)

    assert result.state == "WAITING_FOR_REVIEWER"
    assert result is not None
    # Regression 3: the skipped path must publish nothing at all, so no
    # competing terminal result can exist for this head and generation.
    assert stored["published"] == []
    assert stored["dispatches"] == 0


def test_an_in_progress_correlated_collector_is_also_withheld_from_the_nominal_deadline(monkeypatch):
    """Queued and in_progress are both ``active``; neither may be finalized early."""

    budget = _budget()
    cycle = make_cycle(trigger_id=123, started_at=_seconds_ago(budget + 60))
    stored = _ensure_harness(monkeypatch, cycle, [_collector_run("in_progress")])

    result = orchestrator.ensure_collector("owner/repo", "token", 472, HEAD)

    assert result.state == "WAITING_FOR_REVIEWER"
    assert stored["published"] == []
    assert stored["dispatches"] == 0


def test_a_dead_or_missing_collector_still_times_out_legitimately(monkeypatch):
    """Regression 2: only a genuinely active collector buys the extra window."""

    budget = _budget()
    started = _seconds_ago(budget + 60)

    dead = make_cycle(trigger_id=123, started_at=started)
    stored = _ensure_harness(monkeypatch, dead, [_collector_run("completed", conclusion="failure")])
    result = orchestrator.ensure_collector("owner/repo", "token", 472, HEAD)
    assert result.state == "REVIEW_TIMED_OUT"
    assert stored["published"][-1].state == "REVIEW_TIMED_OUT"

    absent = make_cycle(trigger_id=123, started_at=started)
    stored = _ensure_harness(monkeypatch, absent, [])
    result = orchestrator.ensure_collector("owner/repo", "token", 472, HEAD)
    assert result.state == "REVIEW_TIMED_OUT"
    assert stored["published"][-1].state == "REVIEW_TIMED_OUT"


def test_an_active_collector_cannot_hold_the_cycle_open_past_the_bounded_grace(monkeypatch):
    """The extra window is bounded, so an active collector cannot wait forever.

    Beyond twice the canonical budget the timeout is legitimate regardless of
    liveness. That bound is evaluated before any liveness evidence is read, which
    is what makes it hold even when that evidence cannot be read at all.
    """

    budget = _budget()
    grace = budget * orchestrator.ACTIVE_COLLECTOR_GRACE_MULTIPLIER
    cycle = make_cycle(trigger_id=123, started_at=_seconds_ago(grace + 60))
    stored = _ensure_harness(monkeypatch, cycle, [_collector_run("in_progress")])

    result = orchestrator.ensure_collector("owner/repo", "token", 472, HEAD)

    assert result.state == "REVIEW_TIMED_OUT"
    assert stored["published"][-1].state == "REVIEW_TIMED_OUT"
    assert stored["dispatches"] == 0


def test_unreadable_liveness_cannot_finalize_a_timeout_before_the_bounded_grace(monkeypatch):
    """Unreadable evidence is not evidence that no collector is running.

    It must not finalize early -- but the bound still applies, so this cannot
    become a permanent wait either.
    """

    import hunter_github_transport as transport

    budget = _budget()
    cycle = make_cycle(trigger_id=123, started_at=_seconds_ago(budget + 60))
    stored = _ensure_harness(monkeypatch, cycle, [])

    def unavailable(*_args, **_kwargs):
        raise transport.GitHubRequestError("rate limited", category="transient", status_code=429)

    monkeypatch.setattr(orchestrator, "collector_liveness", unavailable, raising=False)

    result = orchestrator.ensure_collector("owner/repo", "token", 472, HEAD)
    assert result.state == "WAITING_FOR_REVIEWER"
    assert stored["published"] == []

    # ... and the same unreadable evidence past the bound still finalizes.
    grace = budget * orchestrator.ACTIVE_COLLECTOR_GRACE_MULTIPLIER
    stale = make_cycle(trigger_id=123, started_at=_seconds_ago(grace + 60))
    stored = _ensure_harness(monkeypatch, stale, [])
    monkeypatch.setattr(orchestrator, "collector_liveness", unavailable, raising=False)
    result = orchestrator.ensure_collector("owner/repo", "token", 472, HEAD)
    assert result.state == "REVIEW_TIMED_OUT"


def test_the_timeout_bound_never_consults_another_head_or_generation(monkeypatch):
    """Exact-head and generation binding must not be relaxed by the grace.

    The liveness read is made for the recorded cycle's own identity, and the
    published terminal cycle preserves that identity exactly.
    """

    seen: list[tuple] = []

    def capture(repository, token, pr_number, head_sha, generation_id=orchestrator.BASE_GENERATION_ID):
        seen.append((pr_number, head_sha, generation_id))
        return "active", 1

    budget = _budget()
    cycle = make_cycle(trigger_id=123, started_at=_seconds_ago(budget + 60), generation_id="gen-7")
    stored = _ensure_harness(monkeypatch, cycle, [_collector_run("in_progress")])
    monkeypatch.setattr(orchestrator, "collector_liveness", capture, raising=False)

    # The same generation must be presented, so the idempotent branch is taken
    # rather than the remediation-admissibility branch.
    result = orchestrator.ensure_collector("owner/repo", "token", 472, HEAD, "gen-7")

    assert seen == [(472, HEAD, "gen-7")]
    assert result.state == "WAITING_FOR_REVIEWER"
    assert result.generation_id == "gen-7"
    assert result.head_sha == HEAD
    assert stored["published"] == []


def test_review_opportunity_timeout_finalizes_pending_cycle_without_redispatch(monkeypatch):
    cycle = make_cycle(trigger_id=123, started_at="2020-01-01T00:00:00Z")
    stored = _ensure_harness(monkeypatch, cycle, [_collector_run("in_progress")])
    result = orchestrator.ensure_collector("owner/repo", "token", 472, HEAD)
    assert result.state == "REVIEW_TIMED_OUT"
    assert stored["dispatches"] == 0
    assert stored["published"][-1].state == "REVIEW_TIMED_OUT"
    assert orchestrator.governance_projection(result) == ("success", "REVIEW_TIMED_OUT")


def test_review_timeout_is_terminal_and_idempotent(monkeypatch):
    cycle = make_cycle(state="REVIEW_TIMED_OUT", trigger_id=123, started_at="2020-01-01T00:00:00Z")
    stored = _ensure_harness(monkeypatch, cycle, [])
    result = orchestrator.ensure_collector("owner/repo", "token", 472, HEAD)
    assert result == cycle
    assert stored["dispatches"] == 0
    assert stored["published"] == []


def test_collector_workflow_lifetime_covers_the_reviewer_chain_budget():
    """PR #535 live evidence: the collector's declared lifetime must not silently

    contradict the reviewer budgets it is supposed to run to completion. A
    workflow ``timeout-minutes`` shorter than the worst case every enabled
    reviewer can spend (as ``docs/CODE_WRITE_POLICY.json`` itself configures
    it) cancels the job mid-invocation and turns a reviewer still within its
    own configured budget into a false "unavailable". This is the single
    coherence check both magic numbers -- the workflow's static YAML timeout
    and the pool's per-agent budgets -- are validated against, rather than two
    independently hand-set figures that can drift apart again.
    """

    document = yaml.safe_load(
        pathlib.Path(REPOSITORY_ROOT, ".github/workflows/hunter-reviewer-collector.yml").read_text()
    )
    workflow_seconds = int(document["jobs"]["collect"]["timeout-minutes"]) * 60

    pool, error = pre_ready.load_reviewer_pool()
    assert pool is not None and not error
    required_seconds = pre_ready.reviewer_chain_worst_case_seconds(pool)

    assert workflow_seconds >= required_seconds


def test_independent_review_opportunity_matches_the_same_canonical_budget():
    """The orchestrator's own pending-cycle timeout must derive from the same

    source as the collector workflow's lifetime, not carry its own
    disconnected constant that can silently fall out of step with it.
    """

    pool, error = pre_ready.load_reviewer_pool()
    assert pool is not None and not error
    assert orchestrator.independent_review_opportunity_seconds() == pre_ready.reviewer_chain_worst_case_seconds(pool)


def test_the_derived_budget_is_still_readable_as_a_module_attribute():
    """The budget is a derivation, but trusted default-branch readers still reach
    it as a module attribute.

    The trusted orchestrator replay harness imports this *candidate's* module
    while its own scenario logic is still the default branch's version, and that
    version reads the budget through `INDEPENDENT_REVIEW_OPPORTUNITY_SECONDS`.
    Dropping the name broke the candidate-facing half of that harness before the
    candidate can ever prove itself, which is the same bootstrap limitation the
    Review Opportunity migration identity exists to work around. Both access forms
    must therefore keep resolving, to the same derived value.
    """

    pool, error = pre_ready.load_reviewer_pool()
    assert pool is not None and not error
    derived = pre_ready.reviewer_chain_worst_case_seconds(pool)

    assert orchestrator.INDEPENDENT_REVIEW_OPPORTUNITY_SECONDS == derived
    assert orchestrator.independent_review_opportunity_seconds() == derived

    with pytest.raises(AttributeError):
        _unknown = orchestrator.NOT_A_REAL_ORCHESTRATOR_ATTRIBUTE


def test_a_missing_run_id_refuses_before_any_collector_is_dispatched(monkeypatch):
    """A dispatch this run cannot name would be re-dispatched on the next pass.

    `trigger_id` is how a later pass recognises that a collector is already
    running for this exact HEAD. Dispatching first and only then discovering the
    run identity is unavailable would leave that collector recorded without one,
    which the next pass reads as "never dispatched" -- a second invocation
    against the same immutable head.
    """

    stored = {"cycle": None, "dispatches": 0}
    monkeypatch.setattr(orchestrator, "read_cycle", lambda *_args: ("absent", None, None))
    monkeypatch.setattr(orchestrator, "reviewer_pool_config_digest", lambda: "d" * 64, raising=False)
    monkeypatch.setattr(orchestrator, "current_run_id", lambda: None, raising=False)
    monkeypatch.setattr(orchestrator, "publish_cycle", lambda *_args, cycle: stored.update(cycle=cycle), raising=False)
    monkeypatch.setattr(orchestrator, "collector_liveness", lambda *_args: ("missing", 0), raising=False)
    monkeypatch.setattr(
        orchestrator,
        "dispatch_collector",
        lambda *_args: stored.update(dispatches=stored["dispatches"] + 1),
        raising=False,
    )

    with pytest.raises(RuntimeError, match="GITHUB_RUN_ID"):
        orchestrator.ensure_collector("owner/repo", "token", 472, HEAD)

    assert stored["dispatches"] == 0
    assert stored["cycle"] is None


def _ensure_harness(monkeypatch, cycle, runs):
    """Drive ensure_collector against a recorded cycle and a collector run listing."""

    stored = {"dispatches": 0, "published": []}
    monkeypatch.setattr(orchestrator, "read_cycle", lambda *_args: ("present", cycle, None))
    monkeypatch.setattr(orchestrator, "reviewer_pool_config_digest", lambda: "d" * 64, raising=False)
    monkeypatch.setattr(orchestrator, "current_run_id", lambda: 999, raising=False)
    monkeypatch.setattr(
        orchestrator, "publish_cycle", lambda *_args, cycle: stored["published"].append(cycle), raising=False
    )
    monkeypatch.setattr(
        orchestrator,
        "dispatch_collector",
        lambda *_args: stored.update(dispatches=stored["dispatches"] + 1),
        raising=False,
    )

    def request_json(_repository, _token, _method, path, _payload=None):
        if not path.startswith(f"actions/workflows/{orchestrator.COLLECTOR_WORKFLOW}/runs"):
            pytest.fail(f"unexpected request {path}")
        return {"workflow_runs": runs}

    monkeypatch.setattr(orchestrator, "request_json", request_json)
    return stored


def _collector_run(status, conclusion=None, pr_number=472, head_sha=HEAD, run_id=1):
    return {
        "id": run_id,
        "display_title": orchestrator.collector_run_name(pr_number, head_sha),
        "path": orchestrator.COLLECTOR_WORKFLOW_PATH,
        "status": status,
        "conclusion": conclusion,
    }


def test_a_failed_collector_is_redispatched_rather_than_parking_the_cycle(monkeypatch):
    """A recorded trigger id is not proof that the collector ran to completion."""

    cycle = make_cycle(trigger_id=123, started_at=_five_minutes_ago())
    stored = _ensure_harness(monkeypatch, cycle, [_collector_run("completed", "failure")])

    result = orchestrator.ensure_collector("owner/repo", "token", 472, HEAD)

    assert stored["dispatches"] == 1
    assert result.trigger_id == 999


def test_a_missing_collector_run_is_redispatched(monkeypatch):
    cycle = make_cycle(trigger_id=123, started_at=_five_minutes_ago())
    stored = _ensure_harness(monkeypatch, cycle, [])

    orchestrator.ensure_collector("owner/repo", "token", 472, HEAD)

    assert stored["dispatches"] == 1


def test_a_live_or_successful_collector_is_never_duplicated(monkeypatch):
    for run in (
        _collector_run("in_progress"),
        _collector_run("queued"),
        _collector_run("completed", "success"),
    ):
        cycle = make_cycle(trigger_id=123, started_at=_five_minutes_ago())
        stored = _ensure_harness(monkeypatch, cycle, [run])

        result = orchestrator.ensure_collector("owner/repo", "token", 472, HEAD)

        assert stored["dispatches"] == 0
        assert result == cycle


def test_redispatch_stops_at_the_bounded_budget(monkeypatch):
    cycle = make_cycle(trigger_id=123, started_at=_five_minutes_ago())
    runs = [
        _collector_run("completed", "failure", run_id=index)
        for index in range(1, orchestrator.MAX_COLLECTOR_DISPATCHES + 1)
    ]
    stored = _ensure_harness(monkeypatch, cycle, runs)

    result = orchestrator.ensure_collector("owner/repo", "token", 472, HEAD)

    assert stored["dispatches"] == 0
    assert result == cycle


def test_a_freshly_dispatched_cycle_is_not_redispatched_before_runs_are_listed(monkeypatch):
    from datetime import UTC, datetime

    cycle = make_cycle(trigger_id=123, started_at=datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"))
    stored = _ensure_harness(monkeypatch, cycle, [])

    orchestrator.ensure_collector("owner/repo", "token", 472, HEAD)

    assert stored["dispatches"] == 0


def test_unreadable_collector_liveness_evidence_never_redispatches(monkeypatch):
    cycle = make_cycle(trigger_id=123, started_at=_five_minutes_ago())

    def unavailable(*_args, **_kwargs):
        raise transport.GitHubRequestError("rate limited", category="transient", status_code=429)

    monkeypatch.setattr(orchestrator, "request_json", unavailable)

    assert orchestrator.collector_needs_dispatch("owner/repo", "token", cycle) is False


# ---------------------------------------------------------------------------
# Production defect: two reconciles landing close together each observed the
# commit-status cycle as "absent" (a stale/racy read of that one idempotency
# record) and each independently dispatched a collector for the same PR, exact
# head, and generation. `ensure_collector` must suppress a duplicate dispatch
# whenever a correlated collector run already exists, independent of whatever
# `read_cycle` itself answered -- never relying on the commit-status cycle as
# the only idempotency boundary.
# ---------------------------------------------------------------------------


def test_absent_cycle_read_does_not_duplicate_an_already_active_correlated_collector(monkeypatch):
    monkeypatch.setattr(orchestrator, "read_cycle", lambda *_args: ("absent", None, None))
    monkeypatch.setattr(orchestrator, "reviewer_pool_config_digest", lambda: "d" * 64, raising=False)
    monkeypatch.setattr(orchestrator, "current_run_id", lambda: 999, raising=False)
    published = []
    monkeypatch.setattr(orchestrator, "publish_cycle", lambda *_args, cycle: published.append(cycle), raising=False)
    dispatches = []
    monkeypatch.setattr(orchestrator, "dispatch_collector", lambda *_args: dispatches.append(_args), raising=False)
    monkeypatch.setattr(orchestrator, "collector_liveness", lambda *_args: ("active", 1), raising=False)

    result = orchestrator.ensure_collector("owner/repo", "token", 472, HEAD)

    assert dispatches == []
    # A correlated collector run already active for this exact identity is
    # authoritative even when the commit-status read raced and reported the
    # cycle absent, so no second dispatch is issued -- but the durable cycle
    # record is still published, because that record is what makes a dispatch
    # that is already in flight recoverable rather than duplicable.
    assert result.trigger_id == 999
    assert result.state == "WAITING_FOR_REVIEWER"
    assert published


def test_absent_cycle_read_does_not_duplicate_an_already_successful_correlated_collector(monkeypatch):
    monkeypatch.setattr(orchestrator, "read_cycle", lambda *_args: ("absent", None, None))
    monkeypatch.setattr(orchestrator, "reviewer_pool_config_digest", lambda: "d" * 64, raising=False)
    monkeypatch.setattr(orchestrator, "current_run_id", lambda: 999, raising=False)
    monkeypatch.setattr(orchestrator, "publish_cycle", lambda *_args, cycle: None, raising=False)
    dispatches = []
    monkeypatch.setattr(orchestrator, "dispatch_collector", lambda *_args: dispatches.append(_args), raising=False)
    monkeypatch.setattr(orchestrator, "collector_liveness", lambda *_args: ("completed", 1), raising=False)

    orchestrator.ensure_collector("owner/repo", "token", 472, HEAD)

    assert dispatches == []


def test_absent_cycle_read_still_dispatches_when_no_correlated_collector_exists(monkeypatch):
    """Bounded recovery for a genuinely missing/dead collector still works."""

    monkeypatch.setattr(orchestrator, "read_cycle", lambda *_args: ("absent", None, None))
    monkeypatch.setattr(orchestrator, "reviewer_pool_config_digest", lambda: "d" * 64, raising=False)
    monkeypatch.setattr(orchestrator, "current_run_id", lambda: 999, raising=False)
    monkeypatch.setattr(orchestrator, "publish_cycle", lambda *_args, cycle: None, raising=False)
    dispatches = []
    monkeypatch.setattr(orchestrator, "dispatch_collector", lambda *_args: dispatches.append(_args), raising=False)
    monkeypatch.setattr(orchestrator, "collector_liveness", lambda *_args: ("missing", 0), raising=False)

    orchestrator.ensure_collector("owner/repo", "token", 472, HEAD)

    assert len(dispatches) == 1


def test_unreadable_collector_correlation_evidence_refuses_to_risk_a_duplicate_dispatch(monkeypatch):
    monkeypatch.setattr(orchestrator, "read_cycle", lambda *_args: ("absent", None, None))
    monkeypatch.setattr(orchestrator, "reviewer_pool_config_digest", lambda: "d" * 64, raising=False)
    monkeypatch.setattr(orchestrator, "current_run_id", lambda: 999, raising=False)
    dispatches = []
    monkeypatch.setattr(orchestrator, "dispatch_collector", lambda *_args: dispatches.append(_args), raising=False)

    def unavailable(*_args, **_kwargs):
        raise transport.GitHubRequestError("rate limited", category="transient", status_code=429)

    monkeypatch.setattr(orchestrator, "collector_liveness", unavailable, raising=False)

    # Unreadable correlation evidence is not evidence that no collector exists,
    # so it must fail closed rather than authorise a dispatch it cannot rule out
    # as a duplicate.
    with pytest.raises(RuntimeError, match="correlation evidence unavailable"):
        orchestrator.ensure_collector("owner/repo", "token", 472, HEAD)

    assert dispatches == []


def test_collector_liveness_ignores_runs_for_another_candidate(monkeypatch):
    """Correlation is the dispatch identity, not the workflow or the timestamp."""

    runs = [
        _collector_run("in_progress", pr_number=471),
        _collector_run("in_progress", head_sha="b" * 40),
        {**_collector_run("in_progress"), "path": ".github/workflows/ci.yml"},
    ]
    monkeypatch.setattr(orchestrator, "request_json", lambda *_args, **_kwargs: {"workflow_runs": runs}, raising=False)

    assert orchestrator.collector_runs("owner/repo", "token", 472, HEAD) == []
    assert orchestrator.collector_liveness("owner/repo", "token", 472, HEAD) == ("missing", 0)


def _render_run_name(template: str, generation_id: str) -> str:
    """Render the workflow run-name template the way Actions would.

    The generation expression is `a && b || c`, which yields `b` when the input
    is a non-empty string and `c` when it is empty or absent.
    """

    suffix = f" GEN {generation_id}" if generation_id else ""
    return (
        template.replace("${{ inputs.pr_number }}", "472")
        .replace("${{ inputs.head_sha }}", HEAD)
        .replace("${{ inputs.generation_id && format(' GEN {0}', inputs.generation_id) || '' }}", suffix)
    )


def test_collector_workflow_renders_the_correlated_run_name():
    text = pathlib.Path(REPOSITORY_ROOT, ".github/workflows/hunter-reviewer-collector.yml").read_text(encoding="utf-8")
    template = yaml.safe_load(text)["run-name"]

    for generation_id in (orchestrator.BASE_GENERATION_ID, "0123456789abcdef"):
        assert _render_run_name(template, generation_id) == orchestrator.collector_run_name(472, HEAD, generation_id)


def test_dispatch_collector_sends_only_exact_identity(monkeypatch):
    seen = []
    monkeypatch.setattr(
        orchestrator,
        "request_json",
        lambda repository, token, method, path, payload=None: seen.append((method, path, payload)),
    )

    orchestrator.dispatch_collector("owner/repo", "token", 472, HEAD)

    assert seen == [
        (
            "POST",
            "actions/workflows/hunter-reviewer-collector.yml/dispatches",
            {"ref": "main", "inputs": {"pr_number": "472", "head_sha": HEAD, "generation_id": ""}},
        )
    ]


def _workflow_documents():
    directory = pathlib.Path(REPOSITORY_ROOT, ".github/workflows")
    for path in sorted(directory.glob("*.yml")) + sorted(directory.glob("*.yaml")):
        yield path, yaml.safe_load(path.read_text(encoding="utf-8"))


def _permission_blocks(document):
    blocks = [document.get("permissions")]
    jobs = document.get("jobs")
    if isinstance(jobs, dict):
        blocks.extend(job.get("permissions") for job in jobs.values() if isinstance(job, dict))
    return [block for block in blocks if isinstance(block, dict)]


#: Permission levels that can drive another workflow run.
WORKFLOW_DRIVING = frozenset({"write", "admin"})


def _actions_levels(document):
    """Yield the effective `actions` level of every permission block in `document`.

    A workflow may declare permissions as a mapping or as one of the blanket
    strings, and `write-all` grants `actions: write` just as surely as spelling
    the scope out does. Reading only mappings would let the shorter spelling pass
    a guard that the longer one fails.
    """
    blocks = [document.get("permissions")]
    jobs = document.get("jobs")
    if isinstance(jobs, dict):
        blocks.extend(job.get("permissions") for job in jobs.values() if isinstance(job, dict))
    for block in blocks:
        if isinstance(block, str):
            yield "write" if block.strip() == "write-all" else "read"
        elif isinstance(block, dict) and block.get("actions") is not None:
            yield str(block["actions"]).strip()


def _triggers(document):
    # PyYAML resolves a bare `on:` key to True, so read both spellings.
    raw = document.get("on", document.get(True))
    if isinstance(raw, dict):
        return set(raw)
    if isinstance(raw, list):
        return set(raw)
    return {str(raw)} if raw else set()


def test_no_pull_request_reachable_workflow_can_drive_other_workflows():
    """A `pull_request` run executes the candidate's own copy of the workflow file.

    `actions: write` there would let candidate-authored steps dispatch, re-run or
    cancel trusted workflows with the repository token, so the permission must be
    unreachable from candidate-controlled execution.
    """

    privileged = [
        path.name
        for path, document in _workflow_documents()
        if isinstance(document, dict)
        and "pull_request" in _triggers(document)
        and any(level in WORKFLOW_DRIVING for level in _actions_levels(document))
    ]
    assert privileged == []


@pytest.mark.parametrize(
    ("source", "candidate_controlled"),
    [
        ("on:\n  pull_request:\n    branches: [main]\n", True),
        ("on: pull_request\n", True),
        ("on: [push, pull_request]\n", True),
        ('"on":\n  pull_request: null\n', True),
        # `pull_request_target` runs the base-branch copy of the workflow file,
        # so its permissions are not candidate-reachable and are not flagged.
        ("on:\n  pull_request_target:\n    types: [opened]\n", False),
        ("on:\n  workflow_run:\n    workflows: [Other]\n", False),
        ("on:\n  push:\n    branches: [main]\n", False),
        ("on: workflow_dispatch\n", False),
    ],
)
def test_candidate_controlled_triggers_are_read_from_every_declaration_shape(source, candidate_controlled):
    assert ("pull_request" in _triggers(yaml.safe_load(source))) is candidate_controlled


@pytest.mark.parametrize(
    ("permissions", "expected"),
    [
        ({"actions": "write"}, ["write"]),
        ({"actions": "read"}, ["read"]),
        ({"actions": " write "}, ["write"]),
        ({"contents": "read"}, []),
        ({}, []),
        (None, []),
        # Blanket declarations grant every scope, `actions` included.
        ("write-all", ["write"]),
        ("read-all", ["read"]),
    ],
)
def test_the_actions_level_is_read_from_every_permission_shape(permissions, expected):
    assert list(_actions_levels({"permissions": permissions})) == expected


def test_a_job_cannot_re_grant_what_the_workflow_block_gave_up():
    """A read-only workflow block does not excuse a job that takes the scope back."""
    document = {
        "permissions": {"actions": "read"},
        "jobs": {"privileged": {"permissions": {"actions": "write"}}},
    }
    assert any(level in WORKFLOW_DRIVING for level in _actions_levels(document))


def test_the_guard_still_describes_a_repository_that_grants_the_permission_somewhere():
    """The guard above is only meaningful while `actions: write` exists at all."""
    privileged = [
        path.name
        for path, document in _workflow_documents()
        if isinstance(document, dict) and any(level in WORKFLOW_DRIVING for level in _actions_levels(document))
    ]
    assert privileged, "no workflow declares actions:write; this guard no longer describes the repository"


def test_trusted_orchestration_runs_only_from_workflows_without_pull_request_triggers():
    dispatching = [
        (path.name, _triggers(document))
        for path, document in _workflow_documents()
        if isinstance(document, dict)
        and re.search(r"python scripts/hunter_review_orchestrator\.py (?:ensure|collector-complete)", path.read_text())
    ]
    assert dispatching, "no workflow runs the trusted review orchestrator"
    for name, triggers in dispatching:
        assert "pull_request" not in triggers, name
    assert "hunter-governance-reconcile.yml" in {name for name, _ in dispatching}


def test_reconcile_workflow_ensures_the_review_cycle_with_dispatch_permission():
    path = pathlib.Path(REPOSITORY_ROOT, ".github/workflows/hunter-governance-reconcile.yml")
    text = path.read_text(encoding="utf-8")
    document = yaml.safe_load(text)
    assert any(str(block.get("actions", "")).strip() == "write" for block in _permission_blocks(document))
    assert "hunter_review_orchestrator.py ensure" in text


def test_governance_review_workflow_keeps_only_read_access_to_actions():
    """It still reads collector run evidence; it may no longer drive workflows."""

    path = pathlib.Path(REPOSITORY_ROOT, ".github/workflows/hunter-governance-review.yml")
    document = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert "pull_request_target" in _triggers(document)
    blocks = _permission_blocks(document)
    assert blocks and all(str(block.get("actions", "read")).strip() == "read" for block in blocks)
    assert "python scripts/hunter_review_orchestrator.py" not in path.read_text(encoding="utf-8")


def _pull_request_target_types(workflow_name):
    document = yaml.safe_load(
        pathlib.Path(REPOSITORY_ROOT, ".github/workflows", workflow_name).read_text(encoding="utf-8")
    )
    triggers = document.get("on", document.get(True))
    return triggers, triggers.get("pull_request_target") or {}


def test_reconcile_wakes_when_a_pr_becomes_ready_for_review():
    """Issue #534: Draft -> Ready must promptly reach trusted reconciliation.

    ``Hunter / Merge Readiness`` reacts to ``ready_for_review`` immediately
    (see ``hunter-merge-readiness.yml``); this workflow -- the only one that
    runs the privileged orchestrator -- must react to the same transition so
    a Ready PR is never left waiting on the next unrelated event or the
    30-minute schedule for its first orchestration cycle to exist.
    ``pull_request_target`` (not ``pull_request``) is required here: it is
    resolved from the base branch's copy of this file, so it is not
    candidate-controlled -- already proven generically by
    ``test_candidate_controlled_triggers_are_read_from_every_declaration_shape``
    above for exactly this trigger shape.
    """
    path = pathlib.Path(REPOSITORY_ROOT, ".github/workflows/hunter-governance-reconcile.yml")
    document = yaml.safe_load(path.read_text(encoding="utf-8"))

    triggers = document.get("on", document.get(True))
    pull_request_target = triggers.get("pull_request_target")
    assert pull_request_target is not None, "reconcile has no pull_request_target trigger"
    assert pull_request_target.get("branches") == ["main"]
    assert "ready_for_review" in pull_request_target.get("types", [])
    # Drafting a PR is a withdrawal of review, not a request for it, and the
    # transition back to Ready is what carries the request; this trigger must
    # never also wake on the transition that removes it.
    assert "converted_to_draft" not in pull_request_target.get("types", [])

    text = path.read_text(encoding="utf-8")
    assert '"${event_name}" == "pull_request_target"' in text
    checkout = document["jobs"]["reconcile"]["steps"][0]
    assert checkout["with"]["ref"] == "main"


def test_reconcile_wakes_when_a_pr_head_is_pushed():
    """Issue #534 recurrence, PR #535 exact HEAD 51108333821ab42d1ab7aa0b812a72d890f73795.

    ``synchronize`` is the lifecycle event that *changes a PR's exact HEAD*,
    and Merge Readiness reacts to it immediately. Without the same trigger
    here, a pushed head has no trusted event-driven path to the orchestrator
    that must produce its exact-head cycle, and readiness correctly reports
    MALFORMED_REVIEW: WAITING_FOR_REVIEWER against a prerequisite nobody was
    asked to create. The `workflow_run` reconciliations that eventually ran
    (36393517015, 36393716517) are recovery: they depend on an unrelated
    workflow completing first, so they cannot be the primary mechanism.
    """
    _triggers_block, pull_request_target = _pull_request_target_types("hunter-governance-reconcile.yml")
    assert pull_request_target.get("branches") == ["main"]
    assert "synchronize" in pull_request_target.get("types", [])


def test_reconcile_wakes_on_every_lifecycle_event_that_needs_or_moves_the_exact_head():
    """DFF-045, generalised: the prerequisite must keep pace with the gate.

    Whenever Merge Readiness reacts immediately to a transition that makes
    review required or moves the exact HEAD it is judged against, the trusted
    workflow that owns the orchestration prerequisite must react to the same
    transition directly. This asserts the two triggers cannot drift apart
    again for a third event variant.
    """
    _readiness_triggers, readiness = _pull_request_target_types("hunter-merge-readiness.yml")
    _reconcile_triggers, reconcile = _pull_request_target_types("hunter-governance-reconcile.yml")

    for event_type in ("ready_for_review", "synchronize"):
        assert event_type in readiness.get("types", []), f"Merge Readiness no longer reacts to {event_type}"
        assert event_type in reconcile.get(
            "types", []
        ), f"{event_type} wakes Merge Readiness but not the trusted orchestration prerequisite"
    assert reconcile.get("branches") == readiness.get("branches") == ["main"]


def test_a_pushed_head_reaches_orchestration_as_the_exact_current_head(monkeypatch, tmp_path):
    """The target is trusted state, never the event payload or a stale head.

    ``ensure_current`` re-derives the current HEAD from the pull-request API
    on every call, so the reconcile step can pass only ``--pr`` and a pushed
    head is still reconciled against the head GitHub reports -- including a
    head pushed again between the event and the run.
    """
    pushed = "b" * 40
    monkeypatch.setattr(
        orchestrator,
        "request_json",
        lambda *_args: {"state": "open", "draft": False, "head": {"sha": pushed}},
    )
    monkeypatch.setattr(
        orchestrator,
        "review_request_state",
        lambda *_args: orchestrator.ReviewRequestReadiness(True, "d" * 64, "", "success"),
        raising=False,
    )
    monkeypatch.setattr(orchestrator, "current_remediation_generation", lambda *_args: orchestrator.BASE_GENERATION_ID)
    targets = []
    monkeypatch.setattr(
        orchestrator,
        "ensure_collector",
        lambda _repo, _token, pr_number, head_sha, *args: targets.append((pr_number, head_sha)),
        raising=False,
    )

    orchestrator.ensure_current("owner/repo", "token", 535)

    assert targets == [(535, pushed)]

    # Exercise the real readiness handoff: the orchestrator rebinds the live
    # head without spending optional CodeQL recovery on a resolver completion.
    import json

    import test_issue_575_workflow_temp_input_contract as shell_contract

    payload, digest = shell_contract.rr._archive(shell_contract.rr._evidence(pr_numbers=[535]))
    completed, gh_calls, _created = shell_contract._run_step(tmp_path, digest=digest, archive=payload)
    assert completed.returncode == 0, completed.stderr
    calls = [json.loads(line) for line in (tmp_path / "python-calls.jsonl").read_text().splitlines()]
    orchestration = [args for args in calls if args and args[0].endswith("/hunter_review_orchestrator.py")]
    assert len(orchestration) == 1, calls
    arguments = orchestration[0]
    assert arguments[1] == "ensure"
    assert arguments[arguments.index("--pr") + 1] == "535"
    assert not any(arg == "--head" or arg.startswith("--head=") for arg in arguments)
    assert any("/pulls/535" in call for call in gh_calls), gh_calls
    recovery = [args for args in calls if args and args[0].endswith("/hunter_codeql_bridge.py")]
    assert recovery == []


def _assert_draft_pr_starts_no_review(monkeypatch, pr_number):
    """A Draft PR short-circuits before the review-request lookup and before
    any collector dispatch."""

    monkeypatch.setattr(
        orchestrator,
        "request_json",
        lambda *_args: {"state": "open", "draft": True, "head": {"sha": HEAD}},
    )
    prerequisite_calls = []
    monkeypatch.setattr(
        orchestrator,
        "review_request_state",
        lambda *_args: prerequisite_calls.append(True)
        or orchestrator.ReviewRequestReadiness(True, "d" * 64, "", "success"),
        raising=False,
    )
    dispatch_calls = []
    monkeypatch.setattr(orchestrator, "ensure_collector", lambda *_args: dispatch_calls.append(True), raising=False)

    assert orchestrator.ensure_current("owner/repo", "token", pr_number) is None
    assert prerequisite_calls == []
    assert dispatch_calls == []


def test_a_pushed_head_on_a_draft_pr_dispatches_nothing(monkeypatch):
    """``synchronize`` fires for Draft PRs; that must not start a review cycle.

    Unlike ``ready_for_review``, which GitHub only fires on the transition out
    of Draft, ``synchronize`` fires for every push to a Draft branch. The
    trigger therefore cannot be the Draft guard: the guard is the orchestrator's
    own draft short-circuit, which runs before the review-request lookup and
    before any dispatch.
    """
    _assert_draft_pr_starts_no_review(monkeypatch, 535)


def test_unrelated_pull_request_events_do_not_dispatch_reviewer_orchestration():
    """The trigger set is exactly the review-relevant lifecycle events.

    Waking privileged orchestration on events that cannot change a PR's exact
    HEAD or its review-required state spends `actions: write` budget and can
    mint cycles for PRs that have no review request to satisfy.
    """
    triggers, pull_request_target = _pull_request_target_types("hunter-governance-reconcile.yml")
    assert set(pull_request_target.get("types", [])) == {"ready_for_review", "synchronize"}
    for unrelated in ("closed", "reopened", "labeled", "unlabeled", "edited", "assigned", "converted_to_draft"):
        assert unrelated not in pull_request_target.get("types", []), unrelated
    # Nothing else may route an arbitrary pull request event into this job.
    for other in ("pull_request", "issue_comment", "pull_request_review_thread", "check_run", "check_suite"):
        assert other not in triggers, other


def test_synchronize_reconciliation_never_executes_candidate_code():
    """The new trigger must stay on the trusted default-branch path.

    `pull_request_target` resolves this file from the base branch and the job
    checks out `main` with `persist-credentials: false`, so the privileged
    `actions: write` token is never used to run anything a PR controls.
    """
    document = yaml.safe_load(
        pathlib.Path(REPOSITORY_ROOT, ".github/workflows/hunter-governance-reconcile.yml").read_text(encoding="utf-8")
    )
    assert "pull_request" not in _triggers(document)

    steps = document["jobs"]["reconcile"]["steps"]
    checkouts = [step for step in steps if str(step.get("uses", "")).startswith("actions/checkout")]
    assert checkouts
    for step in checkouts:
        assert step["with"]["ref"] == "main"
        assert step["with"]["persist-credentials"] is False

    text = pathlib.Path(REPOSITORY_ROOT, ".github/workflows/hunter-governance-reconcile.yml").read_text(
        encoding="utf-8"
    )
    assert "github.event.pull_request.head.sha" not in text
    assert "actions/checkout@${{" not in text


def test_orchestration_bootstraps_only_from_the_trusted_default_branch_checkout():
    text = pathlib.Path(REPOSITORY_ROOT, ".github/workflows/hunter-governance-reconcile.yml").read_text(
        encoding="utf-8"
    )
    assert "if [ ! -f scripts/hunter_review_orchestrator.py ]; then" in text
    assert "Bootstrap phase" in text


def test_default_branch_without_orchestrator_publishes_bootstrap_pending_without_dispatching_authority():
    """A bootstrap PR cannot invoke a controller that trusted main does not contain.

    The migration state itself is decided by the trusted default-branch bridge --
    see ``tests/test_pr473_trusted_bridge_bootstrap.py`` -- because only that tree
    can tell whether the controller has landed, and only that tree can adopt an
    exact-head review once one exists. What this lane owns is the guarantee that
    it hands the decision to that bridge and does nothing else: it runs the
    trusted copy out of ``engine/``, never a candidate copy of the orchestrator,
    and reaches no dispatch or comment surface on the way.
    """

    path = pathlib.Path(REPOSITORY_ROOT, ".github/workflows/hunter-governance-review.yml")
    workflow = path.read_text(encoding="utf-8")
    document = yaml.safe_load(workflow)

    runs = [
        step["run"] for job in document["jobs"].values() for step in job["steps"] if isinstance(step.get("run"), str)
    ]
    assert any('python "${BRIDGE}" governance' in run for run in runs)

    for run in runs:
        assert "python scripts/hunter_review_orchestrator.py" not in run
        assert "actions/workflows/" not in run
        assert "issues/${PR_NUMBER}/comments" not in run
        assert "${GITHUB_WORKSPACE}/engine/scripts/" in run or "BRIDGE" not in run

    checkouts = [
        step
        for job in document["jobs"].values()
        for step in job["steps"]
        if str(step.get("uses", "")).startswith("actions/checkout")
    ]
    assert checkouts, "the lane must check out the trusted tree it executes"
    for step in checkouts:
        with_block = step.get("with") or {}
        assert with_block.get("ref") == "${{ github.event.repository.default_branch }}"
        assert with_block.get("path") == "engine"


def test_review_prerequisites_accept_canonical_review_request_object(monkeypatch):
    monkeypatch.setattr(
        orchestrator,
        "request_json",
        lambda *_args, **_kwargs: {},
    )
    import hunter_governance_review_v2 as governance

    monkeypatch.setattr(governance, "read_verified_upgrade_status", lambda *_args: ("success", ""))
    document = {
        "review_request": {"schema": "hunter.review-request.v1", "claims_id": "d" * 64},
        "claims": {},
    }
    monkeypatch.setattr(governance, "read_head_pre_ready_review", lambda *_args: ("present", document, None))
    monkeypatch.setattr(governance, "valid_current_review_request", lambda *_args: (True, "current"))

    assert orchestrator.review_prerequisites_ready("owner/repo", "token", 472, HEAD) is True


def test_review_prerequisites_reject_stale_request_before_hosted_review_dispatch(monkeypatch):
    """An inherited request must not spend reviewer capacity on another candidate's claims."""

    monkeypatch.setattr(orchestrator, "request_json", lambda *_args, **_kwargs: {})
    import hunter_governance_review_v2 as governance

    monkeypatch.setattr(governance, "read_verified_upgrade_status", lambda *_args: ("success", ""))
    monkeypatch.setattr(
        governance,
        "valid_current_review_request",
        lambda *_args: (False, "STALE_REVIEW: review request describes an older base"),
        raising=False,
    )
    document = {
        "review_request": {"schema": "hunter.review-request.v1", "claims_id": "d" * 64},
        "claims": {},
    }
    monkeypatch.setattr(governance, "read_head_pre_ready_review", lambda *_args: ("present", document, None))

    assert orchestrator.review_prerequisites_ready("owner/repo", "token", 472, HEAD) is False


def test_current_pr_waits_for_trusted_review_prerequisites(monkeypatch):
    monkeypatch.setattr(
        orchestrator,
        "request_json",
        lambda *_args: {"state": "open", "head": {"sha": HEAD}},
    )
    monkeypatch.setattr(
        orchestrator,
        "review_request_state",
        lambda *_args: orchestrator.ReviewRequestReadiness(False, "", "still running", "pending"),
        raising=False,
    )
    calls = []
    monkeypatch.setattr(orchestrator, "ensure_collector", lambda *_args: calls.append(True), raising=False)

    result = orchestrator.ensure_current("owner/repo", "token", 472)

    assert result is None
    assert calls == []


def test_current_pr_never_dispatches_for_a_draft_pr(monkeypatch):
    """Issue #534, requirement 5: a Draft PR must never start candidate review.

    This is checked directly on the PR's own state rather than left to the
    indirect fact that a Draft head typically has no pre-ready review request
    yet: the draft check runs, and short-circuits, before that lookup.
    """
    _assert_draft_pr_starts_no_review(monkeypatch, 472)


def _readiness_harness(monkeypatch, *, prerequisite_state, request_valid, request_state="present"):
    """Wire the exact-head prerequisites the reconcile transition reads.

    `prerequisite_state` is the trusted preflight/admission state, returned
    rather than made unreachable: the orchestrator consults it for every pull
    request outside the bounded Review Opportunity migration identity, so a
    test that suppressed it would prove nothing about the real path.
    """

    head = HEAD
    monkeypatch.setattr(
        orchestrator,
        "request_json",
        lambda *_args: {"state": "open", "head": {"sha": head}},
        raising=False,
    )
    document = {"review_request": {"schema": "hunter.review-request.v1", "claims_id": "c" * 64}}

    import hunter_governance_review_v2 as governance

    monkeypatch.setattr(
        governance, "read_verified_upgrade_status", lambda *_args: (prerequisite_state, "prereq detail"), raising=False
    )
    if request_state == "present":
        monkeypatch.setattr(
            governance, "read_head_pre_ready_review", lambda *_args: ("present", document, None), raising=False
        )
    else:
        monkeypatch.setattr(
            governance, "read_head_pre_ready_review", lambda *_args: (request_state, None, "absent"), raising=False
        )
    monkeypatch.setattr(
        governance,
        "valid_current_review_request",
        lambda *_args: (request_valid, "stale finding F-8 has no exact-head correction evidence"),
        raising=False,
    )
    return document


def _collector_harness(monkeypatch):
    stored = {"cycle": None, "dispatches": 0}
    monkeypatch.setattr(
        orchestrator,
        "read_cycle",
        lambda *_args: ("present", stored["cycle"], None) if stored["cycle"] else ("absent", None, None),
        raising=False,
    )
    monkeypatch.setattr(orchestrator, "reviewer_pool_config_digest", lambda: "d" * 64, raising=False)
    monkeypatch.setattr(orchestrator, "current_run_id", lambda: 555, raising=False)
    monkeypatch.setattr(orchestrator, "publish_cycle", lambda *_args, cycle: stored.update(cycle=cycle), raising=False)
    monkeypatch.setattr(orchestrator, "collector_liveness", lambda *_args: ("missing", 0), raising=False)
    monkeypatch.setattr(
        orchestrator,
        "dispatch_collector",
        lambda *_args: stored.update(dispatches=stored["dispatches"] + 1),
        raising=False,
    )
    monkeypatch.setattr(orchestrator, "current_remediation_generation", lambda *_args: "gen-1", raising=False)
    return stored


def test_an_exact_head_codex_clear_dispatches_no_redundant_collector(monkeypatch):
    """An authenticated Codex clear of this exact head is already authority.

    Reconcile must not post another bot ``@codex review`` for unchanged content,
    and a head with no such clear still dispatches exactly once.
    """

    stored = _collector_harness(monkeypatch)
    _readiness_harness(monkeypatch, prerequisite_state="success", request_valid=True)

    monkeypatch.setattr(orchestrator, "exact_head_codex_clear_exists", lambda *_args: True)
    assert orchestrator.ensure_current("owner/repo", "token", 472) is None
    assert stored["dispatches"] == 0
    assert stored["cycle"] is None

    monkeypatch.setattr(orchestrator, "exact_head_codex_clear_exists", lambda *_args: False)
    assert orchestrator.ensure_current("owner/repo", "token", 472) is not None
    assert stored["dispatches"] == 1


def test_blocked_review_request_reports_the_reason_and_never_dispatches(monkeypatch):
    """PR #540: trusted preflight already passed but the exact-head pre-ready
    review request is not valid for this head. A reconcile must not report
    success here, and it must not spend reviewer capacity either."""
    _readiness_harness(monkeypatch, prerequisite_state="success", request_valid=False)
    stored = _collector_harness(monkeypatch)

    with pytest.raises(orchestrator.ReviewRequestBlocked) as blocked:
        orchestrator.ensure_current("owner/repo", "token", 472)

    assert "stale finding F-8" in str(blocked.value)
    assert "needs a pre-ready review request committed for it" in str(blocked.value)
    assert stored["dispatches"] == 0
    assert stored["cycle"] is None


def test_blocked_review_request_has_distinct_waiting_exit_code(monkeypatch):
    """The reconcile step only fails visibly when the orchestrator exits
    non-zero, so a blocked head must not exit 0."""

    _readiness_harness(monkeypatch, prerequisite_state="success", request_valid=False)
    _collector_harness(monkeypatch)
    monkeypatch.setattr(sys, "argv", ["orchestrator", "ensure", "--repository", "owner/repo", "--pr", "472"])

    assert orchestrator.main() == 3


def test_new_head_starts_orchestration_once_after_its_prerequisite_completes(monkeypatch):
    """The #540 defect shape, end to end.

    A candidate gets a new head. The first reconcile sees the trusted
    prerequisite still running, so it does nothing and stays retryable. The
    prerequisite then succeeds and the pre-ready review request becomes valid
    for that same exact head, so the next reconcile publishes the exact-head
    cycle and dispatches the collector exactly once. Further reconciles of the
    same head stay idempotent.
    """

    stored = _collector_harness(monkeypatch)
    # 1 + 2: same exact head, request not yet committed -> no dispatch, no cycle.
    _readiness_harness(monkeypatch, prerequisite_state="pending", request_valid=False, request_state="absent")
    assert orchestrator.ensure_current("owner/repo", "token", 472) is None
    assert stored["dispatches"] == 0
    assert stored["cycle"] is None

    # 3 + 4 + 5 + 6: the request is now committed and binds this exact head.
    _readiness_harness(monkeypatch, prerequisite_state="success", request_valid=True)
    cycle = orchestrator.ensure_current("owner/repo", "token", 472)

    # 7: repeated reconciliation of the same exact head is idempotent.
    again = orchestrator.ensure_current("owner/repo", "token", 472)

    assert cycle is not None
    assert cycle.head_sha == HEAD
    assert cycle.state == "WAITING_FOR_REVIEWER"
    assert again is cycle
    assert stored["dispatches"] == 1
    assert stored["cycle"] is cycle


def test_incomplete_prerequisite_never_dispatches_and_stays_retryable(monkeypatch):
    """Untrusted or unfinished prerequisites still cannot dispatch, and they
    keep the benign pending exit so the ordinary dependency wait is not turned
    into a red reconcile."""

    _readiness_harness(monkeypatch, prerequisite_state="pending", request_valid=False, request_state="absent")
    stored = _collector_harness(monkeypatch)
    monkeypatch.setattr(sys, "argv", ["orchestrator", "ensure", "--repository", "owner/repo", "--pr", "472"])

    assert orchestrator.ensure_current("owner/repo", "token", 472) is None
    assert orchestrator.main() == 0
    assert stored["dispatches"] == 0


def test_superseded_head_is_never_dispatched_against(monkeypatch):
    """A recorded cycle for a superseded head must not be mistaken for the
    current head's idempotency record, and reviewer capacity is only ever
    spent on the head the pull request actually points at."""

    _readiness_harness(monkeypatch, prerequisite_state="success", request_valid=True)
    stored = _collector_harness(monkeypatch)
    stored["cycle"] = make_cycle(head_sha="b" * 40)

    result = orchestrator.ensure_current("owner/repo", "token", 472)

    # The stale cycle is not resumed: the single dispatch belongs to the head
    # the pull request actually points at, never to the superseded one.
    assert stored["dispatches"] == 1
    assert stored["cycle"].head_sha == HEAD
    assert stored["cycle"].head_sha != "b" * 40
    assert result.head_sha == HEAD
    # And that new record is now the idempotency record for this head.
    again = orchestrator.ensure_current("owner/repo", "token", 472)
    assert again is stored["cycle"]
    assert stored["dispatches"] == 1


def test_readiness_reports_which_blocker_applies(monkeypatch):
    """The reason survives to the caller, so the blocker is actionable rather
    than a bare False."""

    _readiness_harness(monkeypatch, prerequisite_state="success", request_valid=False)
    blocked = orchestrator.review_request_state("owner/repo", "token", 472, HEAD)
    assert blocked.ready is False
    assert blocked.prerequisite_state == "success"
    assert "stale finding F-8" in blocked.reason

    _readiness_harness(monkeypatch, prerequisite_state="pending", request_valid=False)
    pending = orchestrator.review_request_state("owner/repo", "token", 472, HEAD)
    assert pending.ready is False
    assert pending.prerequisite_state == "pending"
    assert "prereq detail" in pending.reason


def test_offline_mac_skips_local_without_red(monkeypatch):
    monkeypatch.setattr(orchestrator, "runner_state", lambda *_args, **_kwargs: "offline", raising=False)
    decision = orchestrator.select_provider("owner/repo", "token")
    assert decision.state == "FAILOVER_IN_PROGRESS"
    assert decision.next_provider == "codex"
    assert decision.reason == "offline"


def test_missing_mac_runner_skips_local_without_red(monkeypatch):
    monkeypatch.setattr(orchestrator, "runner_state", lambda *_args, **_kwargs: "missing", raising=False)
    decision = orchestrator.select_provider("owner/repo", "token")
    assert decision.state == "FAILOVER_IN_PROGRESS"
    assert decision.next_provider == "codex"


def test_failover_target_is_the_pools_hosted_authority_not_a_retired_provider():
    """The next hop must be the pool's authority reviewer, never a name that left it."""

    import hunter_pre_ready_review as pre_ready

    pool, error = pre_ready.load_reviewer_pool()
    assert pool is not None and not error
    assert "opencode" not in {str(agent["id"]) for agent in pool["agents"]}
    assert orchestrator.next_authority_provider() == "codex"
    # Disabled triage-only reviewers are not part of the active pool. Until
    # trusted health admission exists, authority progression starts at Codex.
    assert orchestrator.first_pool_provider() == "codex"
    assert orchestrator.next_authority_provider(after="codex") == "hunter-guard"
    assert orchestrator.next_authority_provider(after="gemini") == "codex"
    assert orchestrator.next_authority_provider(after="groq") == "codex"


def test_unreadable_runner_probe_neither_crashes_nor_skips_the_reviewer(monkeypatch):
    """GITHUB_TOKEN cannot read repository runners; 403 is not evidence of absence."""

    def forbidden(*_args, **_kwargs):
        raise transport.GitHubRequestError("no Administration:read", category="permanent", status_code=403)

    monkeypatch.setattr(orchestrator, "request_json", forbidden)

    assert orchestrator.runner_state("owner/repo", "token") == "unknown"
    decision = orchestrator.select_provider("owner/repo", "token")
    assert decision.state == "REVIEW_IN_PROGRESS"
    assert decision.next_provider == "codex"
    assert decision.reason == "unknown"


def test_non_permission_runner_failures_still_propagate(monkeypatch):
    def broken(*_args, **_kwargs):
        raise transport.GitHubRequestError("server error", category="transient", status_code=500)

    monkeypatch.setattr(orchestrator, "request_json", broken)

    with pytest.raises(transport.GitHubRequestError):
        orchestrator.runner_state("owner/repo", "token")


def test_online_mac_that_never_starts_does_not_stall_pr():
    class FakeJobs:
        def __init__(self):
            self.clock = 0.0

        def now(self):
            return self.clock

        def sleep(self, seconds):
            self.clock += seconds

        def started(self):
            return False

    decision = orchestrator.wait_for_local_ack(FakeJobs(), timeout=30)
    assert decision.state == "FAILOVER_IN_PROGRESS"
    assert decision.reason == "unresponsive"
    assert decision.next_provider == "codex"


def test_collector_completion_status_binds_trusted_run_to_exact_head(monkeypatch):
    seen = []
    monkeypatch.setattr(orchestrator, "current_run_id", lambda: 777)
    monkeypatch.setattr(
        orchestrator,
        "request_json",
        lambda repository, token, method, path, payload=None: seen.append((method, path, payload)) or {},
    )
    orchestrator.publish_collector_completion("owner/repo", "token", 472, HEAD, 777)
    assert seen == [
        (
            "POST",
            f"statuses/{HEAD}",
            {
                "state": "success",
                "context": "Hunter Reviewer Collector / PR #472",
                "description": "collector_run_id=777",
                "target_url": "https://github.com/owner/repo/actions/runs/777",
            },
        )
    ]


def test_read_collector_completion_rejects_untrusted_or_wrong_head_run(monkeypatch):
    def request(_repository, _token, _method, path, _payload=None):
        if path == f"commits/{HEAD}/statuses?per_page=100":
            return [
                {
                    "state": "success",
                    "context": "Hunter Reviewer Collector / PR #472",
                    "description": "collector_run_id=777",
                    "target_url": "https://github.com/owner/repo/actions/runs/777",
                    "creator": {"login": "github-actions[bot]"},
                }
            ]
        if path == "":
            return {"default_branch": "main"}
        if path == "commits/main":
            return {"sha": "c" * 40}
        if path == "actions/runs/777":
            return {
                "id": 777,
                "head_branch": "main",
                "head_sha": "b" * 40,
                "path": ".github/workflows/hunter-reviewer-collector.yml",
                "event": "workflow_dispatch",
                "status": "completed",
                "conclusion": "success",
            }
        if path == f"compare/{'b' * 40}...{'c' * 40}":
            return {"status": "diverged"}
        raise AssertionError(path)

    monkeypatch.setattr(orchestrator, "request_json", request)
    state, run_id, reason = orchestrator.read_collector_completion("owner/repo", "token", 472, HEAD)
    assert state == "absent"
    assert run_id is None
    assert reason is None


def test_reconcile_runs_when_reviewer_collector_completes():
    root = orchestrator.__file__ and orchestrator.__file__.rsplit("/scripts/", 1)[0]
    text = open(f"{root}/.github/workflows/hunter-governance-reconcile.yml", encoding="utf-8").read()
    assert "Hunter Reviewer Collector" in text


# ---------------------------------------------------------------------------
# Production defect: a completed Hunter Reviewer Collector run always executes
# from the trusted default branch, so its own workflow_run.head_sha is main's
# SHA, never the candidate's. Reconcile's PR derivation must never search open
# PRs by that head_sha for this specific trigger; the candidate PR/head is
# instead the trusted identity the collector's own run-name already carries.
# ---------------------------------------------------------------------------

RECONCILE_WORKFLOW = REPOSITORY_ROOT / ".github" / "workflows" / "hunter-governance-reconcile.yml"
COLLECTOR_WORKFLOW_FILE = REPOSITORY_ROOT / ".github" / "workflows" / "hunter-reviewer-collector.yml"
_COLLECTOR_BRANCH_MARKER = (
    'elif [[ "${event_name}" == "workflow_run" '
    '&& "${EVENT_WORKFLOW_RUN_NAME}" == "Hunter Reviewer Collector" ]]; then'
)


def _reconcile_run_script() -> str:
    document = yaml.safe_load(RECONCILE_WORKFLOW.read_text(encoding="utf-8"))
    for step in document["jobs"]["reconcile"]["steps"]:
        if step.get("name") == "Refresh lightweight governance status":
            return str(step["run"])
    raise AssertionError("reconcile governance-refresh step not found")


def _collector_branch_body() -> str:
    script = _reconcile_run_script()
    assert _COLLECTOR_BRANCH_MARKER in script
    return script.split(_COLLECTOR_BRANCH_MARKER, 1)[1].split("elif", 1)[0]


def _extract_collector_pr_numbers(title: str) -> str:
    """Run the exact committed shell text that derives pr_numbers for a
    completed 'Hunter Reviewer Collector' run, against a real bash process --
    exercising the real committed script rather than a reimplementation."""

    completed = subprocess.run(
        ["bash", "-c", f'set -euo pipefail\n{_collector_branch_body()}\nprintf "%s" "$pr_numbers"'],
        env={"EVENT_WORKFLOW_RUN_TITLE": title, "PATH": os.environ.get("PATH", "/usr/bin:/bin")},
        check=True,
        capture_output=True,
        text=True,
    )
    return completed.stdout


def test_collector_completion_pr_derivation_never_uses_workflow_run_head_sha():
    """Defect B: main's own SHA must never be mistaken for the candidate HEAD."""

    assert "EVENT_WORKFLOW_RUN_HEAD_SHA" not in _collector_branch_body()


def test_collector_completion_pr_derivation_extracts_the_correlated_pr_number():
    title = f"Hunter Reviewer Collector PR 541 HEAD {'e' * 40}"
    assert _extract_collector_pr_numbers(title) == "541"


def test_collector_completion_pr_derivation_extracts_the_pr_number_with_a_remediation_generation_suffix():
    title = f"Hunter Reviewer Collector PR 541 HEAD {'e' * 40} GEN {'a' * 16}"
    assert _extract_collector_pr_numbers(title) == "541"


def test_collector_completion_pr_derivation_yields_nothing_for_malformed_or_foreign_titles():
    """Malformed/mismatched run correlation must never select a PR or head."""

    assert _extract_collector_pr_numbers("some unrelated bot posted this title") == ""
    assert _extract_collector_pr_numbers("Hunter Reviewer CollectorPR541 HEAD deadbeef") == ""
    assert _extract_collector_pr_numbers("Hunter Reviewer Collector PR HEAD " + "e" * 40) == ""


def test_collector_workflow_publishes_completion_from_its_own_trusted_inputs():
    """Completion must reconcile the exact PR/head the collector was dispatched
    for, derived only from its own dispatch inputs -- never from workflow_run
    metadata, and never re-guessed or parsed after the fact."""

    document = yaml.safe_load(COLLECTOR_WORKFLOW_FILE.read_text(encoding="utf-8"))
    assert document["permissions"]["statuses"] == "write"
    steps = document["jobs"]["collect"]["steps"]
    completion = next(step for step in steps if step.get("name") == "Publish collector completion")

    assert completion.get("if") == "success()"
    run = str(completion["run"])
    assert "collector-complete" in run
    assert '--pr "$PR_NUMBER"' in run
    assert '--head "$CANDIDATE_HEAD"' in run
    env = completion.get("env", {})
    assert env.get("PR_NUMBER") == "${{ inputs.pr_number }}"
    assert env.get("CANDIDATE_HEAD") == "${{ inputs.head_sha }}"


_GENERIC_WORKFLOW_RUN_MARKER = 'elif [[ "${event_name}" == "workflow_run" ]]; then'


def _prerequisite_wake_branch_body() -> str:
    """The committed shell that derives PR numbers for any workflow_run
    completion that is not one of the two identity-specialised branches
    (Governance Review carries its PR number, the collector carries its
    run-name): the exact-head preflight completions that must find the
    candidate PR by the head the run was actually built at."""

    script = _reconcile_run_script()
    assert script.count(_GENERIC_WORKFLOW_RUN_MARKER) == 1
    return script.split(_GENERIC_WORKFLOW_RUN_MARKER, 1)[1].split("\nelse\n", 1)[0]


def _run_prerequisite_wake_body(tmp_path, head_sha: str, stub_output: str, pr_number_env: str) -> tuple[str, list[str]]:
    """Execute the real committed branch text in bash with a stubbed ``gh``
    that records its argv and emits ``stub_output`` as the jq result."""

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    gh = bin_dir / "gh"
    gh.write_text(
        "#!/bin/sh\n"
        'printf \'%s\\n\' "$@" > "$GH_ARGS_FILE"\n'
        'if [ -n "${GH_STUB_OUTPUT:-}" ]; then\n'
        "  printf '%s\\n' \"$GH_STUB_OUTPUT\"\n"
        "fi\n",
        encoding="utf-8",
    )
    gh.chmod(0o755)
    args_file = tmp_path / "gh-args"
    args_file.unlink(missing_ok=True)
    result = subprocess.run(
        [
            "bash",
            "-c",
            "set -euo pipefail\npr_numbers=''\nreconcile_gh() { shift; gh \"$@\"; }\n"
            + _prerequisite_wake_branch_body()
            + '\nprintf "%s" "$pr_numbers"',
        ],
        env={
            "PATH": f"{bin_dir}:{os.environ.get('PATH', '/usr/bin:/bin')}",
            "GITHUB_REPOSITORY": "fafa33/Project-Hunter",
            "EVENT_WORKFLOW_RUN_HEAD_SHA": head_sha,
            "EVENT_WORKFLOW_RUN_PR_NUMBER": pr_number_env,
            "GH_STUB_OUTPUT": stub_output,
            "GH_ARGS_FILE": str(args_file),
        },
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout, args_file.read_text(encoding="utf-8").splitlines() if args_file.exists() else []


def test_prerequisite_completion_wake_selects_the_candidate_pr_by_exact_head_identity(tmp_path):
    """Unbound runs get one bounded association; event PRs need the live exact-HEAD guard."""
    body = _prerequisite_wake_branch_body()
    assert "gh api --paginate" not in body
    assert "--search" not in body
    head = "e" * 40
    output, args = _run_prerequisite_wake_body(tmp_path, head, "592", "")
    assert output == "592"
    assert args[:2] == ["api", f"repos/fafa33/Project-Hunter/commits/{head}/pulls?per_page=2"]
    assert "length == 1" in args[args.index("--jq") + 1]

    assert _run_prerequisite_wake_body(tmp_path, head, "", "")[0] == ""
    assert _run_prerequisite_wake_body(tmp_path, head, "592", "9999") == ("9999", [])
    assert _run_prerequisite_wake_body(tmp_path, "invalid", "592", "9999") == ("", [])
    script = _reconcile_run_script()
    recheck = script.index('"${invocation_head}" != "${bound_event_head}"')
    assert '.state == "open" and .base.ref == "main" and .base.repo.full_name == env.GITHUB_REPOSITORY' in script
    assert recheck < script.index("handoff_pr_numbers+=", recheck)
    assert recheck < script.index("python scripts/hunter_review_orchestrator.py ensure", recheck)


def test_collector_liveness_after_prerequisite_completion_is_event_wired_and_bounded():
    """Collector liveness (thread PRRT_kwDOTRDHr86rUzHk): the approved
    continuation for a head whose exact-head preflight was pending when
    orchestration last ran. Completion of either prerequisite the dispatch
    decision consults wakes the only actions:write gate, which re-enters the
    trusted orchestrator scoped to the candidate head, and the 15-minute sweep
    is the bounded backstop -- no new trigger, no polling loop, no privilege."""

    document = yaml.safe_load(RECONCILE_WORKFLOW.read_text(encoding="utf-8"))
    workflow_run = document[True]["workflow_run"]
    assert {"Hunter / Pre-PR Preflight", "Hunter / Trusted Preflight Upgrade"} <= set(workflow_run["workflows"])
    assert workflow_run["types"] == ["completed"]
    script = _reconcile_run_script()
    assert "python scripts/hunter_review_orchestrator.py ensure" in script
    assert "${event_head}/pulls?per_page=2" in script
    assert document[True]["schedule"] == [{"cron": "3,18,33,48 * * * *"}]
    assert document["permissions"]["actions"] == "write"
    assert document["jobs"]["reconcile"]["timeout-minutes"] == 15
    checkout = document["jobs"]["reconcile"]["steps"][0]
    assert checkout["with"]["ref"] == "main"
    assert checkout["with"]["persist-credentials"] is False


def test_collector_trigger_surface_stays_dispatch_only_so_liveness_stays_orchestrator_owned():
    """Collector liveness (thread PRRT_kwDOTRDHr86rUzHk): the collector must
    keep exactly one entry point. A workflow_run or lifecycle trigger on the
    collector itself would let a completed prerequisite start an uncorrelated
    cycle outside the orchestrator's dispatch idempotency record -- duplicate
    reviewer spend and a second identity path for the receipt. Least privilege
    stays exactly as approved."""

    document = yaml.safe_load(COLLECTOR_WORKFLOW_FILE.read_text(encoding="utf-8"))
    assert set(document[True]) == {"workflow_dispatch"}
    collect = document["jobs"]["collect"]
    assert collect["if"] == "github.ref == format('refs/heads/{0}', github.event.repository.default_branch)"
    assert document["concurrency"]["cancel-in-progress"] is False
    permissions = document["permissions"]
    assert set(permissions) == {"contents", "actions", "pull-requests", "statuses"}
    assert permissions["contents"] == "read"


def test_collector_completion_accepts_trusted_ancestor_of_current_main(monkeypatch):
    old_main = "b" * 40
    current_main = "c" * 40

    def request(_repository, _token, _method, path, _payload=None):
        if path == f"commits/{HEAD}/statuses?per_page=100":
            return [
                {
                    "state": "success",
                    "context": "Hunter Reviewer Collector / PR #472",
                    "description": "collector_run_id=777",
                    "creator": {"login": "github-actions[bot]"},
                }
            ]
        if path == "":
            return {"default_branch": "main"}
        if path == "commits/main":
            return {"sha": current_main}
        if path == "actions/runs/777":
            return {
                "id": 777,
                "head_branch": "main",
                "head_sha": old_main,
                "path": ".github/workflows/hunter-reviewer-collector.yml",
                "event": "workflow_dispatch",
                "status": "completed",
                "conclusion": "success",
            }
        if path == f"compare/{old_main}...{current_main}":
            return {"status": "ahead"}
        raise AssertionError(path)

    monkeypatch.setattr(orchestrator, "request_json", request)
    state, run_id, reason = orchestrator.read_collector_completion("owner/repo", "token", 472, HEAD)

    assert reason is None
    assert state == "present"
    assert run_id == 777


def test_remediation_generation_accepts_only_configured_authority_bots(monkeypatch):
    def graphql(**_kwargs):
        def node(thread_id, login):
            return {
                "id": thread_id,
                "isResolved": True,
                "comments": {
                    "nodes": [
                        {
                            "databaseId": len(thread_id),
                            "createdAt": "2026-09-19T12:00:00Z",
                            "author": {"login": login, "__typename": "Bot"},
                        }
                    ]
                },
            }

        return {
            "repository": {
                "pullRequest": {
                    "author": {"login": "fafa33"},
                    "reviewThreads": {
                        "nodes": [
                            node("codex-thread", "chatgpt-codex-connector"),
                            node("hunter-thread", "github-actions[bot]"),
                            node("random-thread", "unrelated-review-bot"),
                        ],
                        "pageInfo": {"hasNextPage": False, "endCursor": None},
                    },
                }
            }
        }

    monkeypatch.setattr(orchestrator.transport, "request_graphql_json", graphql)
    threads = orchestrator.blocking_reviewer_threads("owner/repo", "token", 473)
    assert [thread.thread_id for thread in threads] == ["codex-thread"]


def test_dispatch_identity_and_timestamp_are_durable_before_dispatch(monkeypatch):
    published = []
    monkeypatch.setattr(orchestrator, "read_cycle", lambda *_args: ("absent", None, None))
    monkeypatch.setattr(orchestrator, "reviewer_pool_config_digest", lambda: "d" * 64)
    monkeypatch.setattr(orchestrator, "current_run_id", lambda: 777)
    monkeypatch.setattr(orchestrator, "publish_cycle", lambda *_args, cycle, sink=published: sink.append(cycle))
    monkeypatch.setattr(orchestrator, "collector_liveness", lambda *_args: ("missing", 0))

    def accepted_then_process_dies(*_args):
        raise RuntimeError("post-acceptance transport loss")

    monkeypatch.setattr(orchestrator, "dispatch_collector", accepted_then_process_dies)

    with pytest.raises(RuntimeError, match="post-acceptance"):
        orchestrator.ensure_collector("owner/repo", "token", 473, HEAD)

    assert len(published) == 1
    assert published[0].trigger_id == 777
    assert published[0].started_at
    assert orchestrator._older_than(published[0].started_at, orchestrator.COLLECTOR_LIVENESS_GRACE_SECONDS) is False


# --- PR #547: a completed, exhausted reviewer chain must end the opportunity ---
#
# The exact-head cycle status this orchestrator publishes carries no `creator`
# field in GitHub's combined-status response, so `_parse_cycle` rejected it,
# `read_cycle` reported "absent", and Merge Readiness reported
# WAITING_FOR_REVIEWER forever -- including after a collector completed with
# Codex NO_ACK_TIMEOUT, Copilot REVIEW_TIMEOUT and Gemini/Groq
# PROVIDER_UNAVAILABLE. An exhausted chain must terminate the opportunity.


def _exhausted_cycle_status(creator, context, description):
    status = {"context": context, "description": description, "created_at": "2026-09-30T10:39:31Z"}
    if creator is not None:
        status["creator"] = {"login": creator}
    return status


def test_exhausted_provider_chain_terminates_the_opportunity(monkeypatch):
    """Codex NO_ACK_TIMEOUT -> Copilot REVIEW_TIMEOUT -> Gemini/Groq
    PROVIDER_UNAVAILABLE -> collector complete -> reconcile must produce a
    terminal state, never an indefinite WAITING_FOR_REVIEWER."""

    stored = {"published": []}
    monkeypatch.setattr(
        orchestrator,
        "read_cycle",
        lambda *_args: (
            "present",
            orchestrator.ReviewCycle(
                pr_number=472,
                head_sha=HEAD,
                state="WAITING_FOR_REVIEWER",
                provider_id="",
                trigger_id=36703742750,
                started_at="2026-09-30T10:00:00Z",
                config_digest=orchestrator.reviewer_pool_config_digest(),
                generation_id="gen-1",
            ),
            None,
        ),
        raising=False,
    )
    monkeypatch.setattr(orchestrator, "collector_needs_dispatch", lambda *_args: False, raising=False)
    # This exhausted-chain fixture has no correlated successful collector run.
    monkeypatch.setattr(orchestrator, "collector_runs", lambda *_args: [], raising=False)
    monkeypatch.setattr(
        orchestrator,
        "publish_cycle",
        lambda *_a, cycle: stored["published"].append(cycle),
        raising=False,
    )

    cycle = orchestrator.ensure_collector("owner/repo", "token", 472, HEAD, "gen-1")

    # The opportunity terminates, and it terminates as a non-blocking terminal
    # state that grants no review authority.
    assert cycle.state != "WAITING_FOR_REVIEWER"
    assert cycle.state in orchestrator.TERMINAL_NONBLOCKING_STATES
    assert stored["published"] and stored["published"][-1].state == cycle.state
    # A terminal non-blocking state is published as a non-pending status.
    assert cycle.state in orchestrator.TERMINAL_NONBLOCKING_STATES


# --- Codex P1: a status with no reported creator is not, by itself, a binding.
#
# context, description and target_url are all caller-controlled. A publisher who
# can post a status can cite an existing trusted default-branch run in target_url
# and write any cycle state into the description. So `creator == null` may only
# assert a non-authoritative pending state, and the run recorded in the payload
# must be the very run target_url names.


# --- Codex P1 4147741248: the publisher must be authenticated, strictly. -----
#
# The combined status endpoint reports `creator: null` for every status, including
# trusted workflow posts, so a creator check read from it could never be satisfied.
# That is what forced a creator-less fallback trusting a caller-controlled payload.
# `read_cycle` now reads the status LIST endpoint, which carries the real
# publisher, so the strict check stands alone and no derivation path exists.

CYCLE_CTX = f"{orchestrator.CONTEXT_PREFIX}472"
GEN = "e4a1e847caf03a75"
RUN_ID = 36710945665
RUN_URL = f"https://github.com/owner/repo/actions/runs/{RUN_ID}"
TRUSTED = "github-actions[bot]"


def _status(creator, description, target_url=RUN_URL, context=CYCLE_CTX):
    status = {
        "context": context,
        "description": description,
        "created_at": "2026-01-01T00:00:00Z",
        "target_url": target_url,
    }
    if creator is not None:
        status["creator"] = {"login": creator}
    return status


def _desc(state, provider="", trigger=RUN_ID, generation=GEN, digest=None):
    return f"{state}|{provider}|{trigger}|{digest or ('d' * 64)}|{generation}"


def test_combined_status_endpoint_exposes_no_creator():
    """Regression guard: the combined endpoint reports creator=null even for a
    status the list endpoint attributes to the trusted publisher. Proven live for
    one identical status id on this repository."""

    combined = {"context": CYCLE_CTX, "description": _desc("REVIEW_CLEAR"), "creator": None}
    listed = {"context": CYCLE_CTX, "description": _desc("REVIEW_CLEAR"), "creator": {"login": TRUSTED}}

    # The combined shape is exactly why the strict check could not be satisfied
    # from that endpoint: it carries no publisher at all.
    assert orchestrator._parse_cycle(combined, 472, HEAD) is None
    # The same status read from the list endpoint is authenticated and accepted.
    assert orchestrator._parse_cycle(listed, 472, HEAD) is not None


def test_read_cycle_reads_the_status_list_endpoint():
    """`read_cycle` must not use the combined endpoint for provenance.

    The list read itself now lives in the bounded pagination helper, so both
    halves are checked: `read_cycle` reaches that helper and nothing else, and
    the helper reads the creator-bearing list endpoint page by page -- never the
    publisher-free combined endpoint.
    """

    import inspect

    source = inspect.getsource(orchestrator.read_cycle)
    helper = inspect.getsource(orchestrator._all_commit_statuses)
    assert "_all_commit_statuses" in source
    assert source.count("commits/{head_sha}") == 0
    assert "commits/{head_sha}/statuses?per_page=100" in helper
    assert 'f"commits/{head_sha}/status"' not in source + helper
    assert helper.count("commits/{head_sha}") == 1


def test_trusted_creator_cycle_is_accepted():
    parsed = orchestrator._parse_cycle(_status(TRUSTED, _desc("WAITING_FOR_REVIEWER")), 472, HEAD)
    assert parsed is not None
    assert parsed.state == "WAITING_FOR_REVIEWER"
    assert parsed.trigger_id == RUN_ID


def test_missing_creator_is_rejected():
    assert orchestrator._parse_cycle(_status(None, _desc("WAITING_FOR_REVIEWER")), 472, HEAD) is None


def test_wrong_creator_is_rejected():
    assert orchestrator._parse_cycle(_status("attacker", _desc("WAITING_FOR_REVIEWER")), 472, HEAD) is None


def test_forged_terminal_timeout_is_rejected_without_trusted_creator():
    """A creator-less payload cannot terminate the opportunity any more: there is
    no age-based or status-age authentication left to lean on."""

    assert orchestrator._parse_cycle(_status(None, _desc("REVIEW_TIMED_OUT")), 472, HEAD) is None
    assert orchestrator._parse_cycle(_status("attacker", _desc("REVIEW_TIMED_OUT")), 472, HEAD) is None


def test_genuine_terminal_states_from_the_trusted_creator_are_accepted():
    """An authenticated publisher may still assert the terminal outcomes, which is
    what makes the bounded opportunity terminate instead of stalling."""

    for state in ("REVIEW_TIMED_OUT", "POOL_EXHAUSTED", "REVIEWER_UNAVAILABLE"):
        parsed = orchestrator._parse_cycle(_status(TRUSTED, _desc(state)), 472, HEAD)
        assert parsed is not None, state
        assert parsed.state == state


def test_genuine_review_clear_and_findings_open_remain_accepted():
    for state in ("REVIEW_CLEAR", "FINDINGS_OPEN"):
        parsed = orchestrator._parse_cycle(_status(TRUSTED, _desc(state)), 472, HEAD)
        assert parsed is not None, state
        assert parsed.state == state


def test_exact_head_and_generation_binding_are_unchanged():
    """Every non-provenance binding still holds, authenticated creator or not."""

    assert orchestrator._parse_cycle(_status(TRUSTED, _desc("REVIEW_CLEAR")), 473, HEAD) is None
    assert (
        orchestrator._parse_cycle(
            _status(TRUSTED, _desc("REVIEW_CLEAR"), context=f"{orchestrator.CONTEXT_PREFIX}999"), 472, HEAD
        )
        is None
    )
    assert (
        orchestrator._parse_cycle(_status(TRUSTED, _desc("REVIEW_CLEAR", generation="not-a-generation")), 472, HEAD)
        is None
    )
    assert orchestrator._parse_cycle(_status(TRUSTED, _desc("REVIEW_CLEAR", digest="short")), 472, HEAD) is None


def test_completed_collector_settles_stale_pending_without_waiting_for_full_chain(monkeypatch):
    cycle = make_cycle(trigger_id=123, started_at=_five_minutes_ago())
    run = _collector_run("completed", "success")
    run["updated_at"] = "2020-01-01T00:00:00Z"
    stored = _ensure_harness(monkeypatch, cycle, [run])
    result = orchestrator.ensure_collector("owner/repo", "token", 472, HEAD)
    assert result.state == "REVIEW_TIMED_OUT"
    assert stored["dispatches"] == 0
    assert stored["published"][-1].head_sha == HEAD


def test_recently_completed_collector_preserves_status_propagation_grace(monkeypatch):
    from datetime import UTC, datetime

    cycle = make_cycle(trigger_id=123, started_at=_five_minutes_ago())
    run = _collector_run("completed", "success")
    run["updated_at"] = datetime.now(UTC).isoformat()
    stored = _ensure_harness(monkeypatch, cycle, [run])
    result = orchestrator.ensure_collector("owner/repo", "token", 472, HEAD)
    assert result.state == "WAITING_FOR_REVIEWER"
    assert stored["published"] == []


def test_stale_success_with_active_retry_cannot_outlive_bounded_ceiling(monkeypatch):
    from datetime import UTC, datetime, timedelta

    budget = orchestrator.independent_review_opportunity_seconds()
    ceiling = budget * orchestrator.ACTIVE_COLLECTOR_GRACE_MULTIPLIER
    cycle = make_cycle(trigger_id=123, started_at=_seconds_ago(ceiling + 60))
    success = _collector_run("completed", "success")
    success["updated_at"] = (datetime.now(UTC) - timedelta(seconds=ceiling)).isoformat()
    stored = _ensure_harness(monkeypatch, cycle, [success, _collector_run("in_progress")])
    result = orchestrator.ensure_collector("owner/repo", "token", 472, HEAD)
    assert result.state == "REVIEW_TIMED_OUT"
    assert [item.state for item in stored["published"]] == ["REVIEW_TIMED_OUT"]


def test_completed_collector_grace_survives_expired_independent_budget(monkeypatch):
    from datetime import UTC, datetime, timedelta

    budget = orchestrator.independent_review_opportunity_seconds()
    cycle = make_cycle(trigger_id=123, started_at=_seconds_ago(budget + 60))
    run = _collector_run("completed", "success")
    run["updated_at"] = (datetime.now(UTC) - timedelta(seconds=30)).isoformat()
    stored = _ensure_harness(monkeypatch, cycle, [run])
    result = orchestrator.ensure_collector("owner/repo", "token", 472, HEAD)
    assert result.state == "WAITING_FOR_REVIEWER"
    assert stored["published"] == []


def test_completed_collector_grace_boundary_at_179_and_180_seconds(monkeypatch):
    from datetime import UTC, datetime, timedelta

    fixed_now = datetime(2026, 10, 9, 12, 0, tzinfo=UTC)
    real_datetime = orchestrator.datetime

    class FixedDatetime:
        @staticmethod
        def now(tz):
            return fixed_now

        @staticmethod
        def fromisoformat(value):
            return real_datetime.fromisoformat(value)

    monkeypatch.setattr(orchestrator, "datetime", FixedDatetime)
    for age, expected in ((179, "WAITING_FOR_REVIEWER"), (180, "REVIEW_TIMED_OUT")):
        cycle = make_cycle(trigger_id=123, started_at="2026-10-09T11:58:00Z")
        run = _collector_run("completed", "success")
        run["updated_at"] = (fixed_now - timedelta(seconds=age)).isoformat()
        stored = _ensure_harness(monkeypatch, cycle, [run])
        assert orchestrator.ensure_collector("owner/repo", "token", 472, HEAD).state == expected
        assert bool(stored["published"]) == (age == 180)


def test_completed_collector_with_active_retry_never_settles_early(monkeypatch):
    cycle = make_cycle(trigger_id=123, started_at=_five_minutes_ago())
    completed = _collector_run("completed", "success")
    completed["updated_at"] = "2020-01-01T00:00:00Z"
    active = _collector_run("in_progress", run_id=2)
    stored = _ensure_harness(monkeypatch, cycle, [completed, active])
    result = orchestrator.ensure_collector("owner/repo", "token", 472, HEAD)
    assert result.state == "WAITING_FOR_REVIEWER"
    assert stored["published"] == []


def test_newer_successful_collector_prevents_premature_settlement(monkeypatch):
    from datetime import UTC, datetime

    cycle = make_cycle(trigger_id=123, started_at=_five_minutes_ago())
    old = _collector_run("completed", "success", run_id=1)
    old["updated_at"] = "2020-01-01T00:00:00Z"
    new = _collector_run("completed", "success", run_id=2)
    new["updated_at"] = datetime.now(UTC).isoformat()
    stored = _ensure_harness(monkeypatch, cycle, [old, new])
    assert orchestrator.ensure_collector("owner/repo", "token", 472, HEAD).state == "WAITING_FOR_REVIEWER"
    assert stored["published"] == []


def test_malformed_latest_success_timestamp_fails_closed(monkeypatch):
    cycle = make_cycle(trigger_id=123, started_at=_five_minutes_ago())
    old = _collector_run("completed", "success", run_id=1)
    old["updated_at"] = "2020-01-01T00:00:00Z"
    new = _collector_run("completed", "success", run_id=2)
    new["updated_at"] = "not-a-date"
    stored = _ensure_harness(monkeypatch, cycle, [old, new])
    assert orchestrator.ensure_collector("owner/repo", "token", 472, HEAD).state == "WAITING_FOR_REVIEWER"
    assert stored["published"] == []


def test_completed_collector_rejects_naive_timestamps(monkeypatch):
    cycle = make_cycle(trigger_id=123, started_at=_five_minutes_ago())
    run = _collector_run("completed", "success")
    run["updated_at"] = "2020-01-01T00:00:00"
    stored = _ensure_harness(monkeypatch, cycle, [run])
    assert orchestrator.ensure_collector("owner/repo", "token", 472, HEAD).state == "WAITING_FOR_REVIEWER"
    assert stored["published"] == []


def test_completed_collector_does_not_overwrite_concurrent_terminal(monkeypatch):
    cycle = make_cycle(trigger_id=123, started_at=_five_minutes_ago())
    run = _collector_run("completed", "success")
    run["updated_at"] = "2020-01-01T00:00:00Z"
    stored = _ensure_harness(monkeypatch, cycle, [run])
    terminal = replace(cycle, state="REVIEWER_UNAVAILABLE")
    reads = iter([cycle, terminal])
    monkeypatch.setattr(orchestrator, "read_cycle", lambda *_args: ("present", next(reads), None))
    assert orchestrator.ensure_collector("owner/repo", "token", 472, HEAD).state == "REVIEWER_UNAVAILABLE"
    assert stored["published"] == []


def test_duplicate_collector_appearing_at_terminal_boundary_blocks_timeout(monkeypatch):
    cycle = make_cycle(trigger_id=123, started_at=_five_minutes_ago())
    successful = _collector_run("completed", "success")
    successful["updated_at"] = "2020-01-01T00:00:00Z"
    runs = [successful]
    stored = _ensure_harness(monkeypatch, cycle, runs)
    original_read = orchestrator.read_cycle
    reads = 0

    def racing_read(*args):
        nonlocal reads
        reads += 1
        if reads == 2:
            runs.append(_collector_run("in_progress", run_id=2))
        return original_read(*args)

    monkeypatch.setattr(orchestrator, "read_cycle", racing_read)
    result = orchestrator.ensure_collector("owner/repo", "token", 472, HEAD)
    assert result.state == "WAITING_FOR_REVIEWER"
    assert stored["published"] == []


def test_pool_exhaustion_uses_native_receipt_validator(monkeypatch):
    monkeypatch.setattr(orchestrator, "collector_receipt_problem", lambda *_a, **_k: "reject from native validator")
    result = orchestrator.pool_exhaustion(
        {},
        repository="owner/repo",
        pr_number=472,
        head_sha=HEAD,
        run_id=123,
        run_attempt=1,
        claims_id="d" * 64,
        generation_id="",
        pool={},
    )
    assert result.exhausted is False
    assert "reject from native validator" in result.reason


@pytest.mark.parametrize(
    ("case", "expected"),
    [
        ("valid", "present"),
        ("historical_base", "present"),
        ("candidate_event", "absent"),
        ("candidate_event_on_main", "absent"),
        ("wrong_head", "absent"),
        ("wrong_branch", "absent"),
        ("wrong_pr", "absent"),
        ("wrong_base", "absent"),
        ("foreign_base_repo", "absent"),
        ("foreign_head_repo", "absent"),
        ("wrong_bound_head", "absent"),
        ("missing_pr", "absent"),
        ("diverged_base", "absent"),
    ],
)
def test_read_cycle_binds_pull_request_target_provenance(monkeypatch, case, expected):
    base_sha = "e" * 40
    association = {
        "number": 472,
        "head": {"sha": HEAD, "ref": "feature", "repo": {"id": 1}},
        "base": {"sha": base_sha, "ref": "main", "repo": {"id": 2}},
    }
    run = {
        "id": 123,
        "event": "pull_request_target",
        "head_branch": "feature",
        "head_sha": HEAD,
        "path": ".github/workflows/hunter-governance-review.yml",
        "pull_requests": [association],
    }
    if case.startswith("candidate_event"):
        run["event"] = "pull_request"
    if case == "candidate_event_on_main":
        run.update(head_branch="main", head_sha=base_sha)
    if case == "wrong_head":
        run["head_sha"] = "b" * 40
    if case == "wrong_branch":
        run["head_branch"] = "other"
    if case == "wrong_pr":
        association["number"] = 473
    if case == "wrong_base":
        association["base"]["ref"] = "other"
    if case == "foreign_base_repo":
        association["base"]["repo"]["id"] = 3
    if case == "foreign_head_repo":
        association["head"]["repo"]["id"] = 3
    if case == "wrong_bound_head":
        association["head"]["sha"] = "b" * 40
    if case == "missing_pr":
        run["pull_requests"] = []
    if case in {"historical_base", "diverged_base"}:
        association["base"]["sha"] = "c" * 40

    def request(_repository, _token, _method, path, _payload=None):
        if path == "pulls/472":
            return {
                "state": "open",
                "head": {"sha": HEAD, "ref": "feature", "repo": {"id": 1}},
                "base": {"ref": "main", "repo": {"id": 2}},
            }
        if path == f"commits/{HEAD}/statuses?per_page=100":
            return [
                {
                    "context": "Hunter Review Orchestration / PR #472",
                    "description": f"WAITING_FOR_REVIEWER|local|0|{'d' * 64}",
                    "target_url": "https://github.com/owner/repo/actions/runs/123",
                    "creator": {"login": "github-actions[bot]"},
                }
            ]
        if path == "":
            return {"default_branch": "main", "id": 2}
        if path == "commits/main":
            return {"sha": base_sha}
        if path == f"compare/{'c' * 40}...{base_sha}":
            return {"status": "ahead" if case == "historical_base" else "diverged"}
        if path == "actions/runs/123":
            return run
        raise AssertionError(path)

    monkeypatch.setattr(orchestrator, "request_json", request)
    state, cycle, _ = orchestrator.read_cycle("owner/repo", "token", 472, HEAD)
    assert state == expected
    assert (cycle is not None) == (expected == "present")


# --- M2: candidate-reachable status/check publication (PR #592 slice 1) -------


#: The only boundary GitHub evaluates against the run's real ref that a definition
#: can place on a privileged job to refuse candidate-ref execution. `github.ref` is
#: derived from the dispatched ref, so a candidate cannot forge it by editing a
#: workflow on its own branch.
DEFAULT_BRANCH_REF_GUARD = "github.ref == format('refs/heads/{0}', github.event.repository.default_branch)"
#: A hardcoded comparison against this repository's actual default branch is an
#: equally unforgeable boundary (Issue #527): `github.ref` still reflects the real
#: dispatched ref, and a candidate branch cannot make its own `github.ref` equal a
#: literal it does not control either. Several already-canonical jobs (for example
#: `hunter-issue-agent-knowledge.yml`'s `knowledge-ingest`) use this equivalent form.
_HARDCODED_DEFAULT_BRANCH_REF_GUARD = "github.ref == 'refs/heads/main'"


def _enforces_default_branch_ref(job):
    """True when the job refuses to run off the trusted default-branch ref.

    The comparison is evaluated by GitHub against `github.ref`: a `workflow_dispatch`
    run on a candidate branch yields `refs/heads/<candidate>`, so a job carrying this
    boundary is skipped rather than executing candidate-authored privileged steps.
    """
    if not isinstance(job, dict):
        return False
    condition = job.get("if")
    if not isinstance(condition, str):
        return False
    return DEFAULT_BRANCH_REF_GUARD in condition or _HARDCODED_DEFAULT_BRANCH_REF_GUARD in condition


def _candidate_status_publishers(document):
    """Candidate-owned workflow definitions must never receive status/check write authority.

    A definition is candidate-owned when GitHub can execute the candidate's own copy
    of it. The `pull_request`-class triggers run the head branch's file, and a `push`
    outside the default branch runs the pushed file: those definitions are always
    candidate-controlled, and a boundary guard cannot rescue them because the
    candidate can simply delete it from the file that runs.

    `workflow_dispatch` also runs the dispatched ref's file, so a dispatch-reachable
    status/check publisher is candidate-reachable *unless every job that inherits a
    status/check-writing permission refuses to run off the trusted default-branch ref*
    (`DEFAULT_BRANCH_REF_GUARD`). `pull_request_target` resolves from the base branch,
    and `workflow_run`, `schedule` and a default-branch `push` always run the trusted
    default-branch file, so none of them can carry a candidate-authored step -- which
    is exactly the trust model `test_trusted_orchestration_runs_only_from_workflows_
    without_pull_request_triggers` enforces for the orchestrator itself.
    """
    if not isinstance(document, dict):
        return []
    triggers = _triggers(document)
    push = document.get("on", document.get(True))
    push = push.get("push") if isinstance(push, dict) else None
    main_only_push = (
        isinstance(push, dict)
        and push.get("branches") == ["main"]
        and not push.get("branches-ignore")
        and not push.get("tags")
    )
    head_resolved = bool({"pull_request", "pull_request_review", "pull_request_review_comment"} & set(triggers)) or (
        "push" in triggers and not main_only_push
    )
    dispatch_reachable = "workflow_dispatch" in triggers
    if not (head_resolved or dispatch_reachable):
        return []
    jobs = document.get("jobs")
    job_items = [(name, job) for name, job in jobs.items() if isinstance(job, dict)] if isinstance(jobs, dict) else []
    job_blocks = [job.get("permissions") for _, job in job_items]
    top_block = document.get("permissions")
    if top_block is None and any(block is None for block in job_blocks):
        # No top-level baseline leaves every block-less job on the repository
        # default token. A job may pin itself instead (the replay-validate
        # pattern: contents: read on every job), but an unpinned job is an
        # unbounded one.
        return ["missing-workflow-permissions"]
    all_jobs_guarded = bool(job_items) and all(_enforces_default_branch_ref(job) for _, job in job_items)
    # The workflow-level block reaches every job, so it is trusted only when every
    # job carries the boundary; a job-level block is trusted only on that job.
    blocks = [(top_block, all_jobs_guarded)]
    blocks.extend((job.get("permissions"), _enforces_default_branch_ref(job)) for _, job in job_items)
    unsafe = []
    for block, guarded in blocks:
        if head_resolved or not guarded:
            if isinstance(block, str) and block.strip() == "write-all":
                unsafe.append("write-all")
            elif isinstance(block, dict):
                unsafe.extend(
                    key for key in ("statuses", "checks") if str(block.get(key, "")).strip() in WORKFLOW_DRIVING
                )
    return unsafe


def test_candidate_workflows_cannot_publish_protected_commit_statuses():
    unsafe = [(path.name, _candidate_status_publishers(document)) for path, document in _workflow_documents()]
    assert [(name, grants) for name, grants in unsafe if grants] == []


@pytest.mark.parametrize(
    "trigger",
    [
        "on: pull_request",
        "on: pull_request_review",
        "on: pull_request_review_comment",
        "on: [push, pull_request]",
        '"on": {pull_request: null}',
        "on: push",
        "on: {push: {branches-ignore: [main]}}",
        "on: {push: {branches: [feature, main]}}",
    ],
)
@pytest.mark.parametrize(
    "grant", ["permissions: {statuses: write}", "permissions: {checks: write}", "permissions: write-all"]
)
def test_candidate_status_spoofing_mutation_is_rejected(trigger, grant):
    assert _candidate_status_publishers(yaml.safe_load(f"{trigger}\n{grant}\n"))


@pytest.mark.parametrize("scope", ["statuses", "checks"])
def test_job_override_cannot_publish_protected_status(scope):
    document = yaml.safe_load(
        f"on: pull_request\npermissions: {{{scope}: read}}\njobs:\n  spoof:\n    permissions: {{{scope}: write}}\n"
    )
    assert _candidate_status_publishers(document) == [scope]


def test_job_write_all_cannot_publish_protected_status():
    document = yaml.safe_load(
        "on: pull_request\npermissions: {contents: read}\njobs:\n  spoof:\n    permissions: write-all\n"
    )
    assert _candidate_status_publishers(document) == ["write-all"]


def test_candidate_missing_explicit_permission_baseline_is_rejected():
    document = yaml.safe_load("on: pull_request\njobs:\n  build:\n    runs-on: ubuntu-latest\n")
    assert _candidate_status_publishers(document) == ["missing-workflow-permissions"]


def test_main_only_push_is_trusted():
    document = yaml.safe_load("on: {push: {branches: [main]}}\npermissions: {statuses: write}\n")
    assert _candidate_status_publishers(document) == []


def test_commit_status_pagination_keeps_old_trusted_dispatch_proof(monkeypatch):
    calls = []
    proof = {
        "context": "Hunter Collector Dispatch Proof / PR #472",
        "creator": {"login": "github-actions[bot]"},
        "id": 7,
    }

    def request(_repo, _token, _method, path, _payload=None):
        calls.append(path)
        if path.endswith("page=100"):
            return [{"id": n} for n in range(100)]
        if path.endswith("page=2"):
            return [proof]
        raise AssertionError(path)

    monkeypatch.setattr(orchestrator, "request_json", request)
    statuses = orchestrator._all_commit_statuses("owner/repo", "token", HEAD)
    assert len(statuses) == 101
    assert proof in statuses
    assert len(calls) == 2


def test_pr592_defect_registry_never_claims_unverified_findings_prevented():
    """The learning ledger must not silently promote historical review titles."""
    import json
    import re

    root = REPOSITORY_ROOT
    ledger = json.loads((root / "docs" / "PR592_COPILOT_FINDING_LEDGER.json").read_text())
    registry = json.loads((root / "docs" / "DEFECT_REGISTRY.json").read_text())
    by_id = {entry["id"]: entry for entry in registry["defects"]}
    assert len(ledger["findings"]) == ledger["captured_findings"] == 43
    for finding in ledger["findings"]:
        assert finding["id"] in by_id
        assert finding["status"] != "prevented"
        assert finding.get("verification")
        evidence = finding.get("regression_evidence")
        if evidence:
            # A cited regression must resolve to a real test, not just a plausible
            # symbol: unverifiable evidence reads as prevention that does not exist.
            for part in (token.strip() for token in evidence.split(";")):
                file_part, _, selector = part.partition("::")
                target = REPOSITORY_ROOT / file_part
                assert target.is_file(), part
                assert re.search(rf"(def|class)\s+{re.escape(selector)}\b", target.read_text(encoding="utf-8")), part


def test_missing_workflow_permission_baseline_is_detected_in_action_guard():
    """An unpinned job under no workflow-level baseline is an unbounded one.

    The workflow-level block is not the only place a baseline can live: a
    workflow may pin every job instead (the replay-validate pattern). What the
    guard must never miss is a job left on the repository default token.
    """
    unpinned = yaml.safe_load("on: pull_request\njobs: {build: {runs-on: ubuntu-latest}}\n")
    assert _candidate_status_publishers(unpinned) == ["missing-workflow-permissions"]
    pinned = yaml.safe_load(
        "on: pull_request\njobs: {build: {runs-on: ubuntu-latest, permissions: {contents: read}}}\n"
    )
    assert _candidate_status_publishers(pinned) == []


def test_workflow_dispatch_status_publisher_without_boundary_is_candidate_reachable():
    """`workflow_dispatch` runs the dispatched ref's file, so it is not trusted by event identity."""
    document = yaml.safe_load(
        "on: workflow_dispatch\npermissions: {statuses: write}\njobs: {publish: {runs-on: ubuntu-latest}}\n"
    )
    assert _candidate_status_publishers(document) == ["statuses"]


def test_workflow_dispatch_status_publisher_with_default_branch_boundary_is_trusted():
    document = yaml.safe_load(
        "on: workflow_dispatch\npermissions: {statuses: write}\n"
        "jobs:\n"
        "  publish:\n"
        "    runs-on: ubuntu-latest\n"
        f"    if: {DEFAULT_BRANCH_REF_GUARD}\n"
    )
    assert _candidate_status_publishers(document) == []


def test_one_unguarded_job_reopens_a_dispatch_reachable_workflow():
    document = yaml.safe_load(
        "on: workflow_dispatch\npermissions: {statuses: write}\n"
        "jobs:\n"
        "  guarded:\n"
        "    runs-on: ubuntu-latest\n"
        f"    if: {DEFAULT_BRANCH_REF_GUARD}\n"
        "  unguarded:\n"
        "    runs-on: ubuntu-latest\n"
    )
    assert _candidate_status_publishers(document) == ["statuses"]


def test_head_resolved_workflow_cannot_hide_behind_a_boundary_guard():
    """A candidate can delete a boundary guard from the file that actually runs."""
    document = yaml.safe_load(
        "on: pull_request\npermissions: {statuses: write}\n"
        "jobs:\n"
        "  publish:\n"
        "    runs-on: ubuntu-latest\n"
        f"    if: {DEFAULT_BRANCH_REF_GUARD}\n"
    )
    assert _candidate_status_publishers(document) == ["statuses"]


def _publishes_protected_checks(document):
    if not isinstance(document, dict):
        return False
    blocks = [document.get("permissions")]
    jobs = document.get("jobs")
    if isinstance(jobs, dict):
        blocks.extend(job.get("permissions") for job in jobs.values() if isinstance(job, dict))
    for block in blocks:
        if isinstance(block, str) and block.strip() == "write-all":
            return True
        if isinstance(block, dict):
            levels = [str(block.get(key, "")).strip() for key in ("statuses", "checks")]
            if any(level in WORKFLOW_DRIVING for level in levels):
                return True
    return False


def test_status_publishing_workflows_are_never_head_resolved():
    publishing = [
        (path.name, _triggers(document))
        for path, document in _workflow_documents()
        if isinstance(document, dict) and _publishes_protected_checks(document)
    ]
    assert publishing, "no workflow publishes protected commit statuses"
    for name, triggers in publishing:
        assert "pull_request" not in triggers, name
    assert "hunter-governance-reconcile.yml" in {name for name, _ in publishing}


def test_no_dispatch_entry_point_selects_a_git_ref():
    selectors = {"ref", "branch", "revision", "head_ref", "git_ref", "target_ref"}
    for path, document in _workflow_documents():
        if not isinstance(document, dict):
            continue
        on = document.get("on", document.get(True))
        if not isinstance(on, dict) or "workflow_dispatch" not in on:
            continue
        block = on.get("workflow_dispatch") or {}
        inputs = set(block.get("inputs") or {}) if isinstance(block, dict) else set()
        assert not (inputs & selectors), path.name


def test_commit_status_history_is_bounded_and_fails_closed(monkeypatch):
    """The bounded window fails closed instead of spending a job's API budget."""
    calls = []

    def request(_repo, _token, _method, path, _payload=None):
        calls.append(path)
        if path.startswith(f"commits/{HEAD}/statuses"):
            return [{"context": "x", "state": "success"}] * 100
        raise AssertionError(path)

    monkeypatch.setattr(orchestrator, "request_json", request)
    monkeypatch.setattr(orchestrator, "COMMIT_STATUS_MAX_PAGES", 3)
    with pytest.raises(ValueError, match="bounded"):
        orchestrator._all_commit_statuses("owner/repo", "token", HEAD)
    assert len(calls) == 3


def test_an_unreadable_status_history_fails_the_cycle_closed(monkeypatch):
    """No half-read history: an unreadable listing derives an absent cycle."""

    def request(_repo, _token, _method, path, _payload=None):
        if path.startswith(f"commits/{HEAD}/statuses"):
            raise ValueError("commit status history exceeds the bounded inspection window")
        if path == "pulls/472":
            return {"state": "open", "head": {"sha": HEAD}}
        if path == "":
            return {"default_branch": "main"}
        raise AssertionError(path)

    monkeypatch.setattr(orchestrator, "request_json", request)
    state, cycle, diagnostic = orchestrator.read_cycle("owner/repo", "token", 472, HEAD)
    assert (state, cycle, diagnostic) == ("absent", None, None)


def test_reconcile_distinguishes_exact_head_waiting_from_execution_failure():
    from pathlib import Path

    workflow = Path(".github/workflows/hunter-governance-reconcile.yml").read_text()
    assert "orchestration_rc=0" in workflow
    assert "orchestration_rc=$?" in workflow
    assert '"${orchestration_rc}" -eq 3' in workflow
    assert "WAITING_FOR_EXACT_HEAD_REVIEW for PR #" in workflow
    assert '"${orchestration_rc}" -ne 0' in workflow
    assert "failures=1" in workflow


def test_orchestrator_unavailable_is_pending_not_completed(monkeypatch):
    def unavailable(*args, **kwargs):
        raise orchestrator.transport.GitHubUnavailable(
            "temporary", attempts=1, last=orchestrator.transport.GitHubRequestError("temporary", category="transient")
        )

    monkeypatch.setattr(orchestrator, "ensure_current", unavailable)
    monkeypatch.setattr(sys, "argv", ["orchestrator", "ensure", "--repository", "owner/repo", "--pr", "472"])
    assert orchestrator.main() == 4


def test_collector_completion_publication_outage_preserves_success(monkeypatch):
    def unavailable(*args, **kwargs):
        raise orchestrator.transport.GitHubUnavailable(
            "temporary",
            attempts=1,
            last=orchestrator.transport.GitHubRequestError("temporary", category="transient"),
        )

    monkeypatch.setattr(orchestrator, "publish_collector_completion", unavailable)
    monkeypatch.setattr(orchestrator, "finalize_exhausted_pool", lambda *a, **kw: "SKIPPED")
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "orchestrator",
            "collector-complete",
            "--repository",
            "owner/repo",
            "--pr",
            "472",
            "--head",
            HEAD,
            "--run-id",
            "12345",
        ],
    )
    assert orchestrator.main() == 0


def test_reconcile_expected_head_rejects_raced_orchestrator_before_side_effects(monkeypatch):
    monkeypatch.setattr(
        orchestrator,
        "request_json",
        lambda *_args, **_kwargs: {"state": "open", "draft": False, "head": {"sha": "b" * 40}},
    )
    monkeypatch.setattr(
        orchestrator,
        "review_request_state",
        lambda *_args, **_kwargs: pytest.fail("raced HEAD must not reach review dispatch"),
    )
    with pytest.raises(orchestrator.ReconcileHeadChanged):
        orchestrator.ensure_current("owner/repo", "token", 748, expected_head="a" * 40)


def test_reconcile_workflow_passes_expected_head_to_both_trusted_controllers():
    from pathlib import Path

    source = (Path(__file__).resolve().parents[1] / ".github/workflows/hunter-governance-reconcile.yml").read_text()
    assert '--expected-head "${invocation_head}"' in source
    assert source.count('--expected-head "${invocation_head}"') == 2
    assert source.count('if [ "${') >= 1
    assert source.count('"-eq 5"') == 0  # Bash compares the numeric result, not a string.
    assert source.count(" -eq 5 ]") == 2
    # Two trusted controller calls plus the Issue #575 post-marker HEAD race.
    assert source.count("suppressing invocation outcome markers") == 3


def test_exact_head_codex_completion_prevents_new_collector_dispatch(monkeypatch):
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_REPOSITORY", "owner/repo")
    published = []
    dispatched = []
    monkeypatch.setattr(orchestrator, "reviewer_pool_config_digest", lambda: "d" * 64)
    monkeypatch.setattr(orchestrator, "read_cycle", lambda *_args: ("absent", None, None))
    monkeypatch.setattr(orchestrator, "exact_head_codex_completion", lambda *_args: True)
    monkeypatch.setattr(orchestrator, "current_run_id", lambda: 777)
    monkeypatch.setattr(orchestrator, "publish_cycle", lambda *_args, cycle, sink=published: sink.append(cycle))
    monkeypatch.setattr(orchestrator, "dispatch_collector", lambda *_args: dispatched.append(True))

    result = orchestrator.ensure_collector("owner/repo", "token", 757, HEAD)

    assert result.state == "REVIEW_COMPLETED_NO_AUTHORITY"
    assert result.provider_id == "codex"
    assert dispatched == []
    assert published == [result]


def test_exact_head_codex_completion_terminalizes_existing_waiting_cycle(monkeypatch):
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_REPOSITORY", "owner/repo")
    existing = make_cycle(state="WAITING_FOR_REVIEWER", trigger_id=44354386709)
    published = []
    dispatched = []
    monkeypatch.setattr(orchestrator, "reviewer_pool_config_digest", lambda digest=existing.config_digest: digest)
    monkeypatch.setattr(orchestrator, "read_cycle", lambda *_args: ("present", existing, None))
    monkeypatch.setattr(orchestrator, "exact_head_codex_completion", lambda *_args: True)
    monkeypatch.setattr(orchestrator, "publish_cycle", lambda *_args, cycle, sink=published: sink.append(cycle))
    monkeypatch.setattr(orchestrator, "dispatch_collector", lambda *_args: dispatched.append(True))

    result = orchestrator.ensure_collector("owner/repo", "token", existing.pr_number, existing.head_sha)

    assert result.state == "REVIEW_COMPLETED_NO_AUTHORITY"
    assert result.provider_id == "codex"
    assert result.trigger_id == existing.trigger_id
    assert dispatched == []
    assert published == [result]


def test_exact_head_codex_completion_never_overwrites_real_terminal_authority(monkeypatch):
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_REPOSITORY", "owner/repo")
    for state in ("REVIEW_CLEAR", "FINDINGS_OPEN", "REVIEW_COMPLETED_NO_AUTHORITY"):
        existing = make_cycle(state=state, trigger_id=123)
        published = []
        monkeypatch.setattr(orchestrator, "reviewer_pool_config_digest", lambda digest=existing.config_digest: digest)
        monkeypatch.setattr(orchestrator, "read_cycle", lambda *_args, current=existing: ("present", current, None))
        monkeypatch.setattr(orchestrator, "exact_head_codex_completion", lambda *_args: True)
        monkeypatch.setattr(orchestrator, "publish_cycle", lambda *_args, cycle, sink=published: sink.append(cycle))
        result = orchestrator.ensure_collector("owner/repo", "token", existing.pr_number, existing.head_sha)
        assert result == existing
        assert published == []


def test_exact_head_codex_completion_helper_binds_author_and_head(monkeypatch):
    import json

    envelope = (
        "<!-- codex-pull-request-review-summary -->\n"
        "<!-- codex-review-state:v1 "
        + json.dumps(
            {
                "code_review": {
                    "commit_sha": HEAD,
                    "status": "completed",
                    "has_any_findings": None,
                    "has_unresolved_findings": None,
                }
            }
        )
        + " -->\n<details><summary>Codex Review Summary</summary></details>"
    )
    pool = {
        "agents": [
            {
                "id": "codex",
                "enabled": True,
                "priority": 1,
                "github_login": "chatgpt-codex-connector[bot]",
            }
        ]
    }
    monkeypatch.setattr(orchestrator.pre_ready, "load_reviewer_pool", lambda: (pool, ""))
    monkeypatch.setattr(orchestrator.pre_ready, "enabled_pool_reviewers", lambda _pool: _pool["agents"])

    def comments(_repo, _token, method, path, _payload=None):
        assert method == "GET"
        assert path == "issues/757/comments?per_page=100&page=1"
        return [{"user": {"login": "chatgpt-codex-connector[bot]"}, "body": envelope}]

    monkeypatch.setattr(orchestrator, "request_json", comments)
    assert orchestrator.exact_head_codex_completion("owner/repo", "token", 757, HEAD) is True

    monkeypatch.setattr(
        orchestrator,
        "request_json",
        lambda *_args, **_kwargs: [{"user": {"login": "github-actions[bot]"}, "body": envelope}],
    )
    assert orchestrator.exact_head_codex_completion("owner/repo", "token", 757, HEAD) is False

    wrong_head = envelope.replace(HEAD, "b" * 40)
    monkeypatch.setattr(
        orchestrator,
        "request_json",
        lambda *_args, **_kwargs: [{"user": {"login": "chatgpt-codex-connector[bot]"}, "body": wrong_head}],
    )
    assert orchestrator.exact_head_codex_completion("owner/repo", "token", 757, HEAD) is False


def test_trusted_native_ready_requires_exact_repository_pr_and_head(monkeypatch, tmp_path):
    import json

    repo = "owner/repo"
    path = tmp_path / "event.json"
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_REPOSITORY", repo)
    monkeypatch.setenv("GITHUB_EVENT_NAME", "pull_request_target")
    monkeypatch.setenv(
        "GITHUB_WORKFLOW_REF", f"{repo}/.github/workflows/hunter-governance-reconcile.yml@refs/heads/main"
    )
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(path))
    payload = {
        "action": "ready_for_review",
        "number": 472,
        "repository": {"full_name": repo, "default_branch": "main"},
        "pull_request": {
            "state": "open",
            "draft": False,
            "head": {"sha": HEAD},
            "base": {"ref": "main", "repo": {"full_name": repo}},
        },
    }
    path.write_text(json.dumps(payload))
    assert orchestrator.trusted_native_ready_event(repo, 472, HEAD)
    assert not orchestrator.trusted_native_ready_event(repo, 473, HEAD)
    assert not orchestrator.trusted_native_ready_event(repo, 472, "b" * 40)
    monkeypatch.setenv(
        "GITHUB_WORKFLOW_REF", f"{repo}/.github/workflows/hunter-governance-reconcile.yml@refs/heads/topic"
    )
    assert not orchestrator.trusted_native_ready_event(repo, 472, HEAD)


def test_native_ready_defers_collector_and_recovers_only_once(monkeypatch):
    prior = None
    clock = [False]
    dispatches = []

    def store(_repo, _token, _head, *, cycle):
        nonlocal prior
        prior = cycle

    monkeypatch.setattr(orchestrator, "reviewer_pool_config_digest", lambda: "d" * 64)
    monkeypatch.setattr(orchestrator, "read_cycle", lambda *_args: ("present" if prior else "absent", prior, None))
    monkeypatch.setattr(orchestrator, "current_run_id", lambda: 777)
    monkeypatch.setattr(orchestrator, "trusted_native_ready_event", lambda *_args: True)
    monkeypatch.setattr(orchestrator, "_codex_only_native_pool", lambda: True)
    monkeypatch.setattr(orchestrator, "_older_than", lambda *_args: clock[0])
    monkeypatch.setattr(orchestrator, "collector_liveness", lambda *_args: ("missing", 0))
    monkeypatch.setattr(orchestrator, "publish_cycle", store)
    monkeypatch.setattr(orchestrator, "dispatch_collector", lambda *_args: dispatches.append(prior.provider_id))
    monkeypatch.setattr(orchestrator, "completed_collector_settled", lambda *_args: False)
    monkeypatch.setattr(orchestrator, "_active_collector_still_running", lambda *_args: False)
    monkeypatch.setattr(orchestrator, "collector_runs", lambda *_args: [])

    def reconcile():
        return orchestrator.ensure_collector("owner/repo", "token", 472, HEAD)

    assert reconcile().provider_id == "native-codex"
    assert reconcile().state == "WAITING_FOR_REVIEWER"
    assert dispatches == []
    clock[0] = True
    assert reconcile().provider_id == "native-codex-recovery"
    reconcile()
    assert dispatches == ["native-codex-recovery"]


def test_native_unreadable_recovery_expires_without_dispatch_or_clear(monkeypatch):
    prior = make_cycle(provider_id="native-codex", trigger_id=777)
    writes = []

    def unreadable(*_args):
        raise transport.GitHubRequestError("unreadable", category="transport")

    monkeypatch.setattr(orchestrator, "reviewer_pool_config_digest", lambda: prior.config_digest)
    monkeypatch.setattr(orchestrator, "read_cycle", lambda *_args: ("present", prior, None))
    monkeypatch.setattr(orchestrator, "_older_than", lambda *_args: True)
    monkeypatch.setattr(orchestrator, "collector_liveness", unreadable)
    monkeypatch.setattr(orchestrator, "publish_cycle", lambda *_args, cycle: writes.append(cycle))
    monkeypatch.setattr(orchestrator, "dispatch_collector", lambda *_args: pytest.fail("unreadable is not absence"))
    result = orchestrator.ensure_collector("owner/repo", "token", 472, HEAD)
    assert result.state == "REVIEW_TIMED_OUT"
    assert writes == [result]
