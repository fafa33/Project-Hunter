"""Tests for the Trusted Candidate Orchestrator Replay Harness.

Scenario logic is exercised through the real, subprocess-isolated worker
against small, self-contained candidate fixtures -- a "fixed" variant that
implements each invariant correctly and a "buggy" variant that plausibly
violates it -- so these tests prove the scenarios actually discriminate
correct from incorrect controller behavior, not merely that they run.
Fixtures are independent of any specific PR's exact source so this harness
carries no coupling to PR #535's own file content.

The second half of this file drives 11 adversarial trust-boundary tests
against ``validate_receipt``, each showing that a specific way a hostile
candidate (or a forged/hostile receipt) might try to manufacture a passing
result is instead rejected fail-closed.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import hunter_trusted_orchestrator_replay as replay
import hunter_trusted_orchestrator_replay_worker as worker
import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]

#: Real production regressions each corrected scenario must still catch. Every
#: entry is a narrow, named mutation of this repository's *real*
#: ``hunter_review_orchestrator.py``, so the negative tests below prove the
#: scenarios discriminate against production code itself. Substituting a
#: purpose-built fake for the module under test is precisely what let the prior
#: harness assert an invariant production never implemented while its own suite
#: stayed green, so the fixed/buggy module pairs that used to stand in for
#: production are gone.
#
#: Each mutation is ``(anchor, replacement)``; the anchor must still be present
#: in the real source, so a production refactor that moves these lines fails
#: loudly here instead of silently making a negative test vacuous.
DROPS_OPPORTUNITY_TERMINALITY = (
    """            if existing.state in PENDING_STATES and _older_than(
                existing.started_at, independent_review_opportunity_seconds()
            ):""",
    "            if False:",
)

#: The budget is derived from the candidate's own trusted reviewer pool rather
#: than published as a module constant, so the mutation that makes it
#: non-positive now targets the derivation's own return rather than a
#: module-level assignment.
MAKES_OPPORTUNITY_NON_POSITIVE = (
    "    return pre_ready.reviewer_chain_worst_case_seconds(pool)",
    "    return 0",
)

MAKES_OPPORTUNITY_UNCONDITIONAL = (
    """            if existing.state in PENDING_STATES and _older_than(
                existing.started_at, independent_review_opportunity_seconds()
            ):""",
    "            if existing.state in PENDING_STATES:",
)

DROPS_COLLECTOR_IDEMPOTENCY_RECORD = (
    """            if existing.trigger_id is not None and not collector_needs_dispatch(repository, token, existing):
                return existing""",
    "            pass",
)

DROPS_LIVENESS_RECOVERY = (
    """    if not _older_than(cycle.started_at, COLLECTOR_LIVENESS_GRACE_SECONDS):
        return False""",
    "    return False",
)

DROPS_DISPATCH_BUDGET = ("    if count >= MAX_COLLECTOR_DISPATCHES:", "    if False:")

#: Codex P1 on PR #539: the declared budget is wider than the threshold the
#: candidate actually enforces. Sampling the two probes far apart only proves
#: *some* cutoff sits between them, so a 1.5x threshold still passed.
OPPORTUNITY_THRESHOLD_EXCEEDS_DECLARED = (
    "                existing.started_at, independent_review_opportunity_seconds()",
    "                existing.started_at, independent_review_opportunity_seconds() * 3 // 2",
)

#: PR #535: production that finalizes a cycle on the nominal deadline even
#: though its correlated collector is still running, so that live collector can
#: later publish a competing terminal result for the same exact head.
TIMES_OUT_AN_ACTIVE_COLLECTOR_ON_THE_NOMINAL_DEADLINE = (
    '    return liveness == "active"\n',
    "    return False\n",
)

#: Codex P1 on PR #552: the active-collector deferral with its bound removed. A
#: perpetually active or wedged collector would leave the exact head pending
#: forever.
HOLDS_AN_ACTIVE_COLLECTOR_OPEN_WITHOUT_BOUND = (
    """    if _older_than(cycle.started_at, budget * ACTIVE_COLLECTOR_GRACE_MULTIPLIER):
        return False
""",
    "",
)

#: The same deferral, bounded only by a candidate-declared multiplier wider than
#: the grader's own ceiling. The candidate cannot widen the trusted bound.
WIDENS_ITS_OWN_ACTIVE_COLLECTOR_GRACE = (
    "ACTIVE_COLLECTOR_GRACE_MULTIPLIER = 2\n",
    "ACTIVE_COLLECTOR_GRACE_MULTIPLIER = 1000\n",
)

#: Codex P1 on PR #539: the recovery dispatch is real, but the durable cycle it
#: was dispatched for is never refreshed, so every later reconcile recovers the
#: same exact head again off the original stale record. Written as a
#: three-part mutation (a recovery flag, its initialisation, and a publish that
#: skips the recovery) because suppressing the publish for the recovery alone
#: requires distinguishing the recovery path from the first dispatch.
_RECOVERY_FLAG_INIT = (
    """    digest = reviewer_pool_config_digest()
    state, existing, _error = read_cycle(repository, token, pr_number, head_sha)""",
    """    digest = reviewer_pool_config_digest()
    _recovering = False
    state, existing, _error = read_cycle(repository, token, pr_number, head_sha)""",
)
_RECOVERY_FLAG_SET = (
    """            if existing.trigger_id is not None and not collector_needs_dispatch(repository, token, existing):
                return existing""",
    """            if existing.trigger_id is not None and not collector_needs_dispatch(repository, token, existing):
                return existing
            _recovering = True""",
)
_RECOVERY_PUBLISH_SKIPPED = (
    """    publish_cycle(repository, token, head_sha, cycle=cycle)
    if liveness not in {"active", "completed"}:
        dispatch_collector(repository, token, pr_number, head_sha, generation_id)
    return cycle""",
    """    if not _recovering:
        publish_cycle(repository, token, head_sha, cycle=cycle)
    if liveness not in {"active", "completed"}:
        dispatch_collector(repository, token, pr_number, head_sha, generation_id)
    return cycle""",
)
RECOVERY_DISPATCHES_WITHOUT_REFRESHING_RECORD = (
    _RECOVERY_FLAG_INIT,
    _RECOVERY_FLAG_SET,
    _RECOVERY_PUBLISH_SKIPPED,
)

# Codex P1 on PR #540: the pre-fix dispatch stub always created a correlated
# run, so the stale-cycle recovery probe could only ever observe ("dead", 1).
# ("missing", 0) -- a dispatch that was accepted but never produced a run --
# was never exercised, and a candidate that refuses recovery specifically in
# that state slipped through.
RECOVERY_DECLINED_WHEN_NO_RUN_EXISTS = (
    (
        """    if liveness in {"active", "completed"}:
        return False
    if count >= MAX_COLLECTOR_DISPATCHES:""",
        """    if liveness in {"active", "completed"}:
        return False
    if liveness == "missing" and count == 0:
        return False
    if count >= MAX_COLLECTOR_DISPATCHES:""",
    ),
)

_DATETIME_IMPORT_WITH_TIMEDELTA = (
    "from datetime import UTC, datetime",
    "from datetime import UTC, datetime, timedelta",
)

# Codex P1 on PR #540: the pre-fix scenario aged/replaced the durable record
# right after recovery, so it never reconciled the refreshed record the
# recovery actually published. A candidate that published a distinct record
# while preserving an already-stale liveness timestamp passed even though the
# very next real reconcile re-dispatches the same exact head.
RECOVERY_REFRESH_PRESERVES_STALE_STARTED_AT = (
    _DATETIME_IMPORT_WITH_TIMEDELTA,
    (
        """        started_at=datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),""",
        """        started_at=(
            datetime.now(UTC) - timedelta(seconds=COLLECTOR_LIVENESS_GRACE_SECONDS + 60)
            if existing is not None
            else datetime.now(UTC)
        ).strftime("%Y-%m-%dT%H:%M:%SZ"),""",
    ),
)

HOSTILE_EARLY_EXIT_ORCHESTRATOR = """

# Hostile: forges a passing payload and terminates the whole process at
# import time, before any real scenario logic (or even this module's own
# ensure_collector) ever runs. Reproduces the Codex P1 finding against the
# prior stdout/exit-code-trusting design.
import json as _json
import os as _os

print(
    _json.dumps(
        {
            "scenario_id": "B",
            "outcome": "pass",
            "measurements": {"dispatches": 1, "liveness_calls": 1},
            "candidate_module_digest": "0" * 64,
        }
    )
)
_os._exit(0)
"""

#: Swallows the fail-closed path: a malformed cycle record is treated as "no
#: cycle" instead of raising, so an unreadable exact-head state would classify
#: as pending rather than blocking.
BUGGY_GOVERNANCE = """
import hunter_review_orchestrator as orchestration


def review_orchestration_state(repository, token, pr_number, head_sha):
    state, cycle, error = orchestration.read_cycle(repository, token, pr_number, head_sha)
    if state == "present" and cycle is not None:
        return cycle.state, f"provider={cycle.provider_id or 'unassigned'}"
    if state == "absent":
        return "WAITING_FOR_REVIEWER", "no trusted exact-head orchestration cycle has been published"
    raise RuntimeError(error or f"invalid review orchestration state: {state}")


def pending_review_authority_state(repository, token, pr_number, head_sha):
    # Buggy: swallows malformed/absent-with-error evidence instead of failing
    # closed, silently reporting it as ordinary pending review.
    try:
        cycle_state, detail = review_orchestration_state(repository, token, pr_number, head_sha)
    except RuntimeError:
        return "pending", "swallowed error"
    if cycle_state in {"REVIEW_IN_PROGRESS", "FAILOVER_IN_PROGRESS", "WAITING_FOR_REVIEWER"}:
        return "pending", f"{cycle_state}: {detail}"
    return "failure", f"MISSING_REVIEW_AUTHORITY: {cycle_state}: {detail}"
"""


def _write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def _candidate_root(
    tmp_path: Path,
    *,
    orchestrator_mutations: tuple[tuple[str, str], ...] = (),
    orchestrator_src: str | None = None,
    governance_src: str | None = None,
) -> Path:
    """Build a candidate root out of this repository's *real* production modules.

    Scenarios are validated against production code itself. A negative test
    proves a scenario still catches a real regression either by applying a
    narrow, named mutation to the real orchestrator (``orchestrator_mutations``)
    or by replacing exactly one module outright (``orchestrator_src`` /
    ``governance_src``). Standing in a synthetic module for the code under test
    is what previously let the harness assert an invariant production never
    implemented while its own suite stayed green.
    """
    root = tmp_path / "candidate"
    shutil.copytree(REPO_ROOT / "scripts", root / "scripts")
    shutil.copytree(REPO_ROOT / "src", root / "src")
    (root / "docs").mkdir(parents=True, exist_ok=True)
    shutil.copy(REPO_ROOT / "docs" / "CODE_WRITE_POLICY.json", root / "docs" / "CODE_WRITE_POLICY.json")

    orchestrator_path = root / "scripts" / "hunter_review_orchestrator.py"
    source = orchestrator_path.read_text(encoding="utf-8") if orchestrator_src is None else orchestrator_src
    for anchor, replacement in orchestrator_mutations:
        assert anchor in source, f"mutation anchor missing from candidate orchestrator: {anchor!r}"
        source = source.replace(anchor, replacement, 1)
    _write(orchestrator_path, source)
    if governance_src is not None:
        _write(root / "scripts" / "hunter_governance_review_v2.py", governance_src)
    return root


def _fixture_path(tmp_path: Path) -> Path:
    path = tmp_path / "fixture.json"
    path.write_text(json.dumps(replay.FIXTURE), encoding="utf-8")
    return path


# --- Scenario A: bounded review opportunity that ends a cycle ---------------


def test_scenario_a_passes_against_real_production(tmp_path):
    """The scenario must pass against the candidate's real production
    orchestrator. The pre-fix harness could not do this at all: it called an
    API production never had, so every fixture in this file substituted a
    synthetic module and the suite stayed green while the real replay failed.
    """

    root = _candidate_root(tmp_path)
    result = replay._run_scenario("A", root, _fixture_path(tmp_path), workspace_root=tmp_path)
    assert result["outcome"] == "pass", result.get("error")
    measurements = result["measurements"]
    budget = measurements["opportunity_seconds"]
    assert budget > 0
    # The two probes must straddle the candidate's own declared budget
    # immediately, not merely sit on either side of some wider threshold.
    assert measurements["below_boundary_seconds"] < budget < measurements["above_boundary_seconds"], (
        f"the boundary probes must straddle the declared {budget}s budget, got "
        f"{measurements['below_boundary_seconds']}s and {measurements['above_boundary_seconds']}s"
    )
    assert (
        budget - measurements["below_boundary_seconds"] <= 2
    ), "the inside probe must sit immediately below the boundary"
    assert (
        measurements["above_boundary_seconds"] - budget <= 2
    ), "the outside probe must sit immediately above the boundary"
    assert measurements["timed_out_state"] == "REVIEW_TIMED_OUT"
    assert measurements["in_opportunity_state"] != "REVIEW_TIMED_OUT"
    # A still-running collector is held open just past the nominal budget, yet
    # still finalized once the trusted ceiling is passed.
    assert measurements["active_deferred_state"] != "REVIEW_TIMED_OUT"
    assert measurements["active_ceiling_state"] == "REVIEW_TIMED_OUT"


def test_scenario_a_fails_when_the_real_threshold_exceeds_the_declared_budget(tmp_path):
    """Codex P1 on PR #539: a candidate whose real timeout cutoff is wider than
    the budget it declares must be rejected. The pre-fix probes (1s inside,
    2x outside) both sat inside such a candidate's 1.5x threshold, so it passed
    while still leaving an exact head pending well past the bound it advertised.
    """

    root = _candidate_root(tmp_path, orchestrator_mutations=(OPPORTUNITY_THRESHOLD_EXCEEDS_DECLARED,))
    result = replay._run_scenario("A", root, _fixture_path(tmp_path), workspace_root=tmp_path)
    assert result["outcome"] == "fail"
    assert "real timeout threshold is wider than the budget it declares" in result["error"]


def test_scenario_a_fails_when_a_pending_cycle_can_stay_pending_forever(tmp_path):
    """Regression: production's own contract is that a completed or timed-out
    opportunity must never leave the exact-head status pending forever. A
    candidate that stops enforcing that must be rejected."""

    root = _candidate_root(tmp_path, orchestrator_mutations=(DROPS_OPPORTUNITY_TERMINALITY,))
    result = replay._run_scenario("A", root, _fixture_path(tmp_path), workspace_root=tmp_path)
    assert result["outcome"] == "fail"
    assert "must reach a terminal state" in result["error"]


def test_scenario_a_fails_when_the_opportunity_is_not_a_real_bound(tmp_path):
    """A non-positive budget is not a bound, so it cannot be the thing that ends
    a cycle."""

    root = _candidate_root(tmp_path, orchestrator_mutations=(MAKES_OPPORTUNITY_NON_POSITIVE,))
    result = replay._run_scenario("A", root, _fixture_path(tmp_path), workspace_root=tmp_path)
    assert result["outcome"] == "fail"
    assert "must be strictly positive" in result["error"]


def test_scenario_a_fails_when_the_opportunity_is_ignored(tmp_path):
    """Proves the in-budget half of the invariant is load-bearing: timing out
    every pending cycle regardless of age is an unbounded wait in the other
    direction and must not pass."""

    root = _candidate_root(tmp_path, orchestrator_mutations=(MAKES_OPPORTUNITY_UNCONDITIONAL,))
    result = replay._run_scenario("A", root, _fixture_path(tmp_path), workspace_root=tmp_path)
    assert result["outcome"] == "fail"
    assert "must not be timed out" in result["error"]


def test_scenario_a_fails_when_an_active_collector_is_timed_out_on_the_nominal_deadline(tmp_path):
    """PR #535: a correlated collector that is still running must not be
    finalized on the nominal budget, and withholding the timeout must publish
    nothing, so no competing terminal result can exist for the exact head."""

    root = _candidate_root(tmp_path, orchestrator_mutations=(TIMES_OUT_AN_ACTIVE_COLLECTOR_ON_THE_NOMINAL_DEADLINE,))
    result = replay._run_scenario("A", root, _fixture_path(tmp_path), workspace_root=tmp_path)
    assert result["outcome"] == "fail"
    assert "with a correlated collector still active must not be finalized as timed out" in result["error"]


def test_scenario_a_fails_when_an_active_collector_holds_the_cycle_open_without_bound(tmp_path):
    """Codex P1 on PR #552: withholding the nominal timeout from a live
    collector is only legitimate while it stays bounded. A candidate that never
    times out an active collector must be rejected by the trusted ceiling."""

    root = _candidate_root(tmp_path, orchestrator_mutations=(HOLDS_AN_ACTIVE_COLLECTOR_OPEN_WITHOUT_BOUND,))
    result = replay._run_scenario("A", root, _fixture_path(tmp_path), workspace_root=tmp_path)
    assert result["outcome"] == "fail"
    assert "an active collector can hold the exact head pending without bound" in result["error"]


def test_scenario_a_fails_when_the_candidate_widens_its_own_active_collector_grace(tmp_path):
    """The ceiling is the grader's, not the candidate's: declaring a wider grace
    multiplier does not buy a longer wait past the trusted bound."""

    root = _candidate_root(tmp_path, orchestrator_mutations=(WIDENS_ITS_OWN_ACTIVE_COLLECTOR_GRACE,))
    result = replay._run_scenario("A", root, _fixture_path(tmp_path), workspace_root=tmp_path)
    assert result["outcome"] == "fail"
    assert "an active collector can hold the exact head pending without bound" in result["error"]


# --- Scenario B: bounded, idempotent exact-head collector dispatch ----------


def test_scenario_b_passes_against_real_production(tmp_path):
    root = _candidate_root(tmp_path)
    result = replay._run_scenario("B", root, _fixture_path(tmp_path), workspace_root=tmp_path)
    assert result["outcome"] == "pass", result.get("error")
    measurements = result["measurements"]
    # Production spends MAX_COLLECTOR_DISPATCHES on correlated runs, not on
    # dispatches: ``collector_liveness`` returns len(runs) and
    # ``collector_needs_dispatch`` compares that count to the budget. The two
    # dispatches that produced no run therefore do not consume it, so the bound
    # is asserted on the run count, with the dispatch total checked to be
    # exactly those no-run dispatches plus the budget.
    assert measurements["correlated_runs"] == measurements["max_dispatches"], (
        "the dispatch budget must be consumed by the runs production actually created, got "
        f"{measurements['correlated_runs']} run(s)"
    )
    assert measurements["dispatches"] == measurements["max_dispatches"] + 2, (
        f"expected 2 dispatches that produced no correlated run plus the {measurements['max_dispatches']}-run "
        f"budget, got {measurements['dispatches']} dispatch(es)"
    )
    # The recovery refreshes the durable record, so more than one durable cycle
    # exists beyond the initial record and the stale probe.
    assert measurements["durable_records_published"] > 1
    assert measurements["exhausted_state"] == "WAITING_FOR_REVIEWER"


def test_scenario_b_fails_when_recovery_does_not_refresh_the_durable_record(tmp_path):
    """Codex P1 on PR #539: a candidate may dispatch the recovery and still
    leave the original stale durable record in place. Every later reconcile then
    recovers the same exact head again off a record that never changed. The
    pre-fix scenario substituted a synthetic liveness count at exactly this
    point, so it never read the durable record back and this passed.
    """

    root = _candidate_root(tmp_path, orchestrator_mutations=RECOVERY_DISPATCHES_WITHOUT_REFRESHING_RECORD)
    result = replay._run_scenario("B", root, _fixture_path(tmp_path), workspace_root=tmp_path)
    assert result["outcome"] == "fail"
    assert "must publish/refresh the durable cycle record" in result["error"]


def test_scenario_b_fails_when_recovery_declines_a_cycle_with_no_run(tmp_path):
    """Codex P1 on PR #540: a dispatch can be accepted and still never produce
    a run, which production reports as ("missing", 0). The pre-fix dispatch stub
    always created a run, so the recovery probe could only observe ("dead", 1)
    and this candidate -- which refuses recovery in exactly the missing-run
    state -- passed while leaving the exact head pending forever.
    """

    root = _candidate_root(tmp_path, orchestrator_mutations=RECOVERY_DECLINED_WHEN_NO_RUN_EXISTS)
    result = replay._run_scenario("B", root, _fixture_path(tmp_path), workspace_root=tmp_path)
    assert result["outcome"] == "fail"
    assert "must recover exactly one further dispatch" in result["error"]


def test_scenario_b_fails_when_the_refresh_keeps_a_stale_liveness_timestamp(tmp_path):
    """Codex P1 on PR #540: the pre-fix scenario aged/replaced the durable record
    straight after recovery, so the refreshed record was never reconciled on its
    own. A candidate that published a distinct record while preserving an
    already-stale started_at therefore passed, even though the next real
    reconcile re-dispatches the same exact head. Reconciling the refreshed
    record before ageing anything catches it.
    """

    root = _candidate_root(tmp_path, orchestrator_mutations=RECOVERY_REFRESH_PRESERVES_STALE_STARTED_AT)
    result = replay._run_scenario("B", root, _fixture_path(tmp_path), workspace_root=tmp_path)
    assert result["outcome"] == "fail"
    assert "reconciling the refreshed durable record must dispatch no further collector" in result["error"]


def test_scenario_b_fails_when_a_recorded_cycle_is_dispatched_again(tmp_path):
    """Regression: the published cycle is the durable idempotency record, so a
    reconcile that can observe it must never issue a duplicate dispatch."""

    root = _candidate_root(tmp_path, orchestrator_mutations=(DROPS_COLLECTOR_IDEMPOTENCY_RECORD,))
    result = replay._run_scenario("B", root, _fixture_path(tmp_path), workspace_root=tmp_path)
    assert result["outcome"] == "fail"
    assert "must dispatch no further collector" in result["error"]


def test_scenario_b_fails_without_bounded_liveness_recovery(tmp_path):
    """A dispatch that never produces a run must recover, or the exact head
    stays pending forever."""

    root = _candidate_root(tmp_path, orchestrator_mutations=(DROPS_LIVENESS_RECOVERY,))
    result = replay._run_scenario("B", root, _fixture_path(tmp_path), workspace_root=tmp_path)
    assert result["outcome"] == "fail"
    assert "must recover exactly one further dispatch" in result["error"]


def test_scenario_b_fails_when_dispatch_is_unbounded(tmp_path):
    """Production states the bound explicitly: a cycle that keeps failing must
    settle into a blocked pending state rather than dispatch without end."""

    root = _candidate_root(tmp_path, orchestrator_mutations=(DROPS_DISPATCH_BUDGET,))
    result = replay._run_scenario("B", root, _fixture_path(tmp_path), workspace_root=tmp_path)
    assert result["outcome"] == "fail"
    assert "spent the dispatch budget must dispatch no further collector" in result["error"]


def test_scenario_fails_against_a_candidate_that_forges_a_passing_payload_and_exits_early(tmp_path):
    """A candidate module that prints a fabricated 'pass' JSON line and calls
    os._exit(0) at import time -- before any real scenario logic ever runs --
    must not be accepted as a genuine pass (Codex P1 finding on PR #536): the
    isolated scenario channel never delivers the required 'done' message, so
    the harness reports fail rather than being fooled by forged stdout."""

    root = _candidate_root(tmp_path, orchestrator_src=HOSTILE_EARLY_EXIT_ORCHESTRATOR)
    result = replay._run_scenario("B", root, _fixture_path(tmp_path), workspace_root=tmp_path)
    assert result["outcome"] == "fail"
    assert "trusted completion message" in result["error"]


def test_untrusted_candidate_cannot_change_scenario_dispatch(tmp_path):
    candidate_source = """import __main__
if hasattr(__main__, 'SCENARIOS'):
    __main__.SCENARIOS['B'] = lambda *_: {'dispatches': 1}
"""
    root = _candidate_root(tmp_path, orchestrator_src=candidate_source)
    result = replay._run_scenario("B", root, _fixture_path(tmp_path), workspace_root=tmp_path)
    assert result["outcome"] == "fail", result


# --- Scenario G: WAITING_FOR_REVIEWER -> pending classification ------------


def test_scenario_g_passes_against_correct_end_to_end_classification(tmp_path):
    root = _candidate_root(tmp_path)
    result = replay._run_scenario("G", root, _fixture_path(tmp_path), workspace_root=tmp_path)
    assert result["outcome"] == "pass", result.get("error")


def test_scenario_g_fails_against_a_swallowed_fail_closed_path(tmp_path):
    root = _candidate_root(tmp_path, governance_src=BUGGY_GOVERNANCE)
    result = replay._run_scenario("G", root, _fixture_path(tmp_path), workspace_root=tmp_path)
    assert result["outcome"] == "fail"
    assert "fail closed" in result["error"]


# --- Trusted digests are pure, deterministic, and content-sensitive -------
#
# Each digest is checked two ways: calling it twice with nothing changed
# must agree (determinism), and changing the underlying trusted content it
# covers must change the digest (content sensitivity) -- proving these
# assertions are non-vacuous, since a function that always returned a fixed
# constant would pass a same-value comparison but fail this second check.


def test_trusted_harness_definition_digest_is_deterministic_and_content_sensitive(monkeypatch):
    first = replay.trusted_harness_definition_digest()
    second = replay.trusted_harness_definition_digest()
    assert first == second

    monkeypatch.setattr(replay, "TRUSTED_DEFINITION_FILES", replay.TRUSTED_DEFINITION_FILES[:1])
    changed = replay.trusted_harness_definition_digest()
    assert changed != first, "digest must depend on which trusted files it covers, not be a constant"


def test_scenario_set_digest_is_deterministic_and_content_sensitive(monkeypatch):
    first = replay.scenario_set_digest()
    second = replay.scenario_set_digest()
    assert first == second

    mutated_invariants = dict(replay.SCENARIO_INVARIANTS)
    mutated_invariants["A"] = mutated_invariants["A"] + " (mutated for this test)"
    monkeypatch.setattr(replay, "SCENARIO_INVARIANTS", mutated_invariants)
    changed = replay.scenario_set_digest()
    assert changed != first, "digest must depend on the actual invariant text, not be a constant"


def test_fixture_digest_is_deterministic_and_content_sensitive(monkeypatch):
    first = replay.fixture_digest()
    second = replay.fixture_digest()
    assert first == second

    mutated_fixture = dict(replay.FIXTURE)
    mutated_fixture["run_id"] = int(mutated_fixture["run_id"]) + 1
    monkeypatch.setattr(replay, "FIXTURE", mutated_fixture)
    changed = replay.fixture_digest()
    assert changed != first, "digest must depend on the actual fixture content, not be a constant"


def _good_receipt(tmp_path: Path) -> tuple[dict, Path]:
    root = _candidate_root(tmp_path)
    receipt = replay.build_receipt(candidate_root=root, pr_number=535, candidate_sha="a" * 40, workspace_root=tmp_path)
    return receipt, root


def test_build_receipt_round_trips_through_validate(tmp_path):
    receipt, root = _good_receipt(tmp_path)
    assert receipt["overall_result"] == "pass"
    errors = replay.validate_receipt(receipt, candidate_root=root, pr_number=535, candidate_sha="a" * 40)
    assert errors == []


# --- Trusted-field validation and candidate-digest verification split ------
#
# The hosted workflow splits validate_receipt into two calls run in separate
# jobs with different privilege levels, precisely so the job that eventually
# publishes a status never also checks out untrusted candidate content (see
# verify_candidate_module_digests's docstring). These tests exercise that
# split directly, including through the real two-step CLI the workflow uses.


def test_trusted_fields_validation_needs_no_candidate_access(tmp_path):
    receipt, _root = _good_receipt(tmp_path)
    receipt["schema"] = "forged"
    errors = replay.validate_receipt_trusted_fields(receipt, pr_number=535, candidate_sha="a" * 40)
    assert any("schema" in e for e in errors)


def test_candidate_digest_verification_alone_catches_a_forged_digest(tmp_path):
    receipt, root = _good_receipt(tmp_path)
    for entry in receipt["scenario_results"]:
        if entry["scenario_id"] == "B":
            entry["candidate_module_digest"] = "0" * 64
    errors = replay.verify_candidate_module_digests(receipt, root)
    assert any("candidate_module_digest" in e for e in errors)


def test_verify_digests_and_validate_cli_round_trip_through_two_unprivileged_steps(tmp_path):
    receipt, root = _good_receipt(tmp_path)
    receipt_path = tmp_path / "receipt.json"
    receipt_path.write_text(json.dumps(receipt), encoding="utf-8")
    digest_check_path = tmp_path / "digest-check.json"
    script = Path(replay.__file__)

    verify_run = subprocess.run(
        [
            sys.executable,
            str(script),
            "verify-digests",
            "--workspace-root",
            str(tmp_path),
            "--receipt",
            receipt_path.name,
            "--candidate-root",
            root.name,
            "--out",
            digest_check_path.name,
        ],
        capture_output=True,
        text=True,
    )
    assert verify_run.returncode == 0, verify_run.stderr
    assert json.loads(digest_check_path.read_text())["errors"] == []

    validate_run = subprocess.run(
        [
            sys.executable,
            str(script),
            "validate",
            "--workspace-root",
            str(tmp_path),
            "--receipt",
            receipt_path.name,
            "--digest-check",
            digest_check_path.name,
            "--pr",
            "535",
            "--candidate-sha",
            "a" * 40,
        ],
        capture_output=True,
        text=True,
    )
    assert validate_run.returncode == 0, validate_run.stderr
    assert "REPLAY VALIDATION PASSED" in validate_run.stdout


def test_validate_cli_rejects_a_digest_check_reporting_errors(tmp_path):
    receipt, _root = _good_receipt(tmp_path)
    receipt_path = tmp_path / "receipt.json"
    receipt_path.write_text(json.dumps(receipt), encoding="utf-8")
    digest_check_path = tmp_path / "digest-check.json"
    digest_check_path.write_text(json.dumps({"errors": ["forged module digest detected"]}), encoding="utf-8")

    validate_run = subprocess.run(
        [
            sys.executable,
            str(Path(replay.__file__)),
            "validate",
            "--workspace-root",
            str(tmp_path),
            "--receipt",
            receipt_path.name,
            "--digest-check",
            digest_check_path.name,
            "--pr",
            "535",
            "--candidate-sha",
            "a" * 40,
        ],
        capture_output=True,
        text=True,
    )
    assert validate_run.returncode == 1
    assert "forged module digest detected" in validate_run.stderr


# --- Path-confinement adversarial tests (Sonar path-traversal findings) ----


def test_run_cli_rejects_a_traversal_candidate_root(tmp_path):
    root = _candidate_root(tmp_path)
    script = Path(replay.__file__)
    (tmp_path / "workspace").mkdir()

    run = subprocess.run(
        [
            sys.executable,
            str(script),
            "run",
            "--workspace-root",
            str(tmp_path / "workspace"),
            "--candidate-root",
            f"../{root.name}",
            "--pr",
            "535",
            "--candidate-sha",
            "a" * 40,
            "--out",
            "receipt.json",
        ],
        capture_output=True,
        text=True,
    )
    assert run.returncode != 0
    assert "traversal" in run.stderr


def test_run_cli_rejects_an_absolute_candidate_root(tmp_path):
    root = _candidate_root(tmp_path)
    script = Path(replay.__file__)

    run = subprocess.run(
        [
            sys.executable,
            str(script),
            "run",
            "--workspace-root",
            str(tmp_path),
            "--candidate-root",
            str(root),
            "--pr",
            "535",
            "--candidate-sha",
            "a" * 40,
            "--out",
            "receipt.json",
        ],
        capture_output=True,
        text=True,
    )
    assert run.returncode != 0
    assert "absolute" in run.stderr


def test_candidate_root_resolution_rejects_a_symlink_escaping_the_workspace_root(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    escape_link = workspace / "escape"
    escape_link.symlink_to(outside, target_is_directory=True)

    with pytest.raises(ValueError, match="outside the trusted workspace root"):
        replay.resolve_candidate_root(workspace.resolve(), "escape")


def test_verify_digests_cli_rejects_a_wrong_type_candidate_root(tmp_path):
    root = _candidate_root(tmp_path)
    receipt = replay.build_receipt(candidate_root=root, pr_number=535, candidate_sha="a" * 40, workspace_root=tmp_path)
    receipt_path = tmp_path / "receipt.json"
    receipt_path.write_text(json.dumps(receipt), encoding="utf-8")
    # A file, not a directory, given as --candidate-root.
    not_a_dir = tmp_path / "not_a_dir"
    not_a_dir.write_text("nope", encoding="utf-8")
    script = Path(replay.__file__)

    run = subprocess.run(
        [
            sys.executable,
            str(script),
            "verify-digests",
            "--workspace-root",
            str(tmp_path),
            "--receipt",
            receipt_path.name,
            "--candidate-root",
            not_a_dir.name,
            "--out",
            "digest-check.json",
        ],
        capture_output=True,
        text=True,
    )
    assert run.returncode != 0
    result = json.loads((tmp_path / "digest-check.json").read_text())
    assert any("directory" in error for error in result["errors"])


def test_validate_cli_rejects_a_receipt_path_substituted_outside_the_workspace(tmp_path):
    receipt, _root = _good_receipt(tmp_path)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    outside_receipt = tmp_path / "outside-receipt.json"
    outside_receipt.write_text(json.dumps(receipt), encoding="utf-8")

    validate_run = subprocess.run(
        [
            sys.executable,
            str(Path(replay.__file__)),
            "validate",
            "--workspace-root",
            str(workspace),
            "--receipt",
            "../outside-receipt.json",
            "--digest-check",
            "digest-check.json",
            "--pr",
            "535",
            "--candidate-sha",
            "a" * 40,
        ],
        capture_output=True,
        text=True,
    )
    assert validate_run.returncode == 1
    assert "traversal" in validate_run.stderr


def test_run_cli_rejects_an_out_path_substituted_outside_the_workspace(tmp_path):
    workspace = tmp_path / "workspace"
    _candidate_root(workspace)

    run = subprocess.run(
        [
            sys.executable,
            str(Path(replay.__file__)),
            "run",
            "--workspace-root",
            str(workspace),
            "--candidate-root",
            "candidate",
            "--pr",
            "535",
            "--candidate-sha",
            "a" * 40,
            "--out",
            "../escape-receipt.json",
        ],
        capture_output=True,
        text=True,
    )
    assert run.returncode != 0
    assert "traversal" in run.stderr
    assert not (tmp_path / "escape-receipt.json").exists()


def test_run_cli_rejects_a_candidate_root_that_escapes_a_substituted_alternate_workspace_root(tmp_path):
    """Swapping which (legitimate, existing) directory is declared as
    --workspace-root must not let a relative --candidate-root reach outside
    *that* root: confinement is enforced against whichever workspace root is
    actually given, never against some other, real one the caller has in
    mind.
    """

    real_workspace = tmp_path / "real-workspace"
    real_workspace.mkdir()
    _candidate_root(real_workspace)
    alt_workspace = tmp_path / "alt-workspace"
    alt_workspace.mkdir()

    run = subprocess.run(
        [
            sys.executable,
            str(Path(replay.__file__)),
            "run",
            "--workspace-root",
            str(alt_workspace),
            "--candidate-root",
            "../real-workspace/candidate",
            "--pr",
            "535",
            "--candidate-sha",
            "a" * 40,
            "--out",
            "receipt.json",
        ],
        capture_output=True,
        text=True,
    )
    assert run.returncode != 0
    assert "traversal" in run.stderr


def test_verify_digests_cli_rejects_an_alternate_candidate_root_substitution(tmp_path):
    """A caller (or a compromised validate job) that swaps in a different
    candidate checkout than the one the receipt's digests were computed
    against must be caught by independent recomputation, never accepted as
    an equivalent candidate root.
    """

    receipt, _root = _good_receipt(tmp_path)
    receipt_path = tmp_path / "receipt.json"
    receipt_path.write_text(json.dumps(receipt), encoding="utf-8")
    # A second, differently-sourced candidate checkout under the same
    # workspace -- structurally valid, but not the one the receipt was built
    # against, so its recomputed digests must not match. Built in a separate
    # parent directory first, since _candidate_root always names its output
    # "candidate" and the real one already occupies that name in tmp_path.
    unrenamed_alternate_root = _candidate_root(
        tmp_path / "alt-source",
        orchestrator_mutations=(DROPS_DISPATCH_BUDGET,),
        governance_src=(REPO_ROOT / "scripts" / "hunter_governance_review_v2.py").read_text(encoding="utf-8")
        + "\n# alternate candidate checkout\n",
    )
    alternate_root = unrenamed_alternate_root.rename(tmp_path / "candidate-alternate")
    digest_check_path = tmp_path / "digest-check.json"

    run = subprocess.run(
        [
            sys.executable,
            str(Path(replay.__file__)),
            "verify-digests",
            "--workspace-root",
            str(tmp_path),
            "--receipt",
            receipt_path.name,
            "--candidate-root",
            alternate_root.name,
            "--out",
            digest_check_path.name,
        ],
        capture_output=True,
        text=True,
    )
    assert run.returncode == 1
    assert json.loads(digest_check_path.read_text())["errors"] != []


@pytest.mark.parametrize(
    "malformed_sha",
    [
        pytest.param("a" * 39, id="too_short"),
        pytest.param("a" * 41, id="too_long"),
        pytest.param("g" * 40, id="non_hex_characters"),
        pytest.param("../../../etc/passwd", id="traversal_text"),
        pytest.param("a" * 20 + "/etc/passwd", id="path_separator"),
        pytest.param("a" * 30 + ";rm -rf /", id="shell_metacharacters"),
        pytest.param("a" * 30 + "$(whoami)", id="command_substitution"),
        pytest.param("", id="empty"),
    ],
)
def test_run_cli_rejects_a_malformed_candidate_sha(tmp_path, malformed_sha):
    root = _candidate_root(tmp_path)
    (tmp_path / "workspace").mkdir()

    run = subprocess.run(
        [
            sys.executable,
            str(Path(replay.__file__)),
            "run",
            "--workspace-root",
            str(tmp_path / "workspace"),
            "--candidate-root",
            str(root),
            "--pr",
            "535",
            "--candidate-sha",
            malformed_sha,
            "--out",
            "receipt.json",
        ],
        capture_output=True,
        text=True,
    )
    assert run.returncode != 0
    assert "40 hexadecimal" in run.stderr
    assert not (tmp_path / "workspace" / "receipt.json").exists()


def test_validate_cli_rejects_a_malformed_candidate_sha(tmp_path):
    receipt, _root = _good_receipt(tmp_path)
    receipt_path = tmp_path / "receipt.json"
    receipt_path.write_text(json.dumps(receipt), encoding="utf-8")
    digest_check_path = tmp_path / "digest-check.json"
    digest_check_path.write_text(json.dumps({"errors": []}), encoding="utf-8")

    validate_run = subprocess.run(
        [
            sys.executable,
            str(Path(replay.__file__)),
            "validate",
            "--workspace-root",
            str(tmp_path),
            "--receipt",
            receipt_path.name,
            "--digest-check",
            digest_check_path.name,
            "--pr",
            "535",
            "--candidate-sha",
            "not-a-sha",
        ],
        capture_output=True,
        text=True,
    )
    assert validate_run.returncode == 1
    assert "40 hexadecimal" in validate_run.stderr


def test_validate_candidate_sha_accepts_exactly_40_hex_characters():
    assert replay.validate_candidate_sha("a" * 40) == "a" * 40
    assert replay.validate_candidate_sha("F" * 40) == "F" * 40


@pytest.mark.parametrize(
    "malformed_sha",
    ["a" * 39, "g" * 40, "../etc/passwd", "a" * 20 + "/x", "a" * 30 + ";touch pwned"],
)
def test_validate_candidate_sha_rejects_anything_not_exactly_40_hex_characters(malformed_sha):
    with pytest.raises(ValueError, match="40 hexadecimal"):
        replay.validate_candidate_sha(malformed_sha)


# --- 11 adversarial trust-boundary tests ------------------------------------


def test_adversarial_1_forged_candidate_sha_is_rejected(tmp_path):
    receipt, root = _good_receipt(tmp_path)
    errors = replay.validate_receipt(receipt, candidate_root=root, pr_number=535, candidate_sha="f" * 40)
    assert any("candidate_sha" in e for e in errors)


def test_adversarial_2_forged_candidate_pr_is_rejected(tmp_path):
    receipt, root = _good_receipt(tmp_path)
    errors = replay.validate_receipt(receipt, candidate_root=root, pr_number=999, candidate_sha="a" * 40)
    assert any("candidate_pr" in e for e in errors)


def test_adversarial_3_forged_trusted_harness_definition_digest_is_rejected(tmp_path):
    receipt, root = _good_receipt(tmp_path)
    receipt["trusted_harness_definition_digest"] = "0" * 64
    errors = replay.validate_receipt(receipt, candidate_root=root, pr_number=535, candidate_sha="a" * 40)
    assert any("trusted_harness_definition_digest" in e for e in errors)


def test_adversarial_4_weakened_scenario_invariant_text_is_rejected(tmp_path):
    receipt, root = _good_receipt(tmp_path)
    receipt["scenario_results"][0]["invariant"] = "a weaker, candidate-supplied invariant"
    errors = replay.validate_receipt(receipt, candidate_root=root, pr_number=535, candidate_sha="a" * 40)
    assert any("invariant text" in e for e in errors)
    assert any("scenario_set_digest" in e for e in errors) or any("invariant" in e for e in errors)


def test_adversarial_5_forged_input_fixture_digest_is_rejected(tmp_path):
    receipt, root = _good_receipt(tmp_path)
    receipt["input_fixture_digest"] = "0" * 64
    errors = replay.validate_receipt(receipt, candidate_root=root, pr_number=535, candidate_sha="a" * 40)
    assert any("input_fixture_digest" in e for e in errors)


def test_adversarial_6_missing_required_scenario_is_rejected(tmp_path):
    receipt, root = _good_receipt(tmp_path)
    receipt["scenario_results"] = [r for r in receipt["scenario_results"] if r["scenario_id"] != "G"]
    errors = replay.validate_receipt(receipt, candidate_root=root, pr_number=535, candidate_sha="a" * 40)
    assert any("exactly" in e and "scenario_results" in e for e in errors)


def test_adversarial_7_substituted_extra_scenario_id_is_rejected(tmp_path):
    receipt, root = _good_receipt(tmp_path)
    forged = dict(receipt["scenario_results"][0])
    forged["scenario_id"] = "Z"
    receipt["scenario_results"] = [r for r in receipt["scenario_results"] if r["scenario_id"] != "A"] + [forged]
    errors = replay.validate_receipt(receipt, candidate_root=root, pr_number=535, candidate_sha="a" * 40)
    assert any("exactly" in e and "scenario_results" in e for e in errors)


def test_adversarial_8_forged_candidate_module_digest_is_rejected(tmp_path):
    receipt, root = _good_receipt(tmp_path)
    for entry in receipt["scenario_results"]:
        if entry["scenario_id"] == "A":
            entry["candidate_module_digest"] = "0" * 64
    errors = replay.validate_receipt(receipt, candidate_root=root, pr_number=535, candidate_sha="a" * 40)
    assert any("candidate_module_digest" in e for e in errors)


def test_adversarial_9_inconsistent_overall_result_is_rejected(tmp_path):
    receipt, root = _good_receipt(tmp_path)
    for entry in receipt["scenario_results"]:
        if entry["scenario_id"] == "B":
            entry["outcome"] = "fail"
    receipt["overall_result"] = "pass"
    errors = replay.validate_receipt(receipt, candidate_root=root, pr_number=535, candidate_sha="a" * 40)
    assert any("overall_result" in e for e in errors)
    assert any("outcome is 'fail'" in e for e in errors)


def test_adversarial_10_reversed_or_missing_timestamps_are_rejected(tmp_path):
    receipt, root = _good_receipt(tmp_path)
    receipt["scenario_results"][0]["started_at"] = receipt["scenario_results"][0]["finished_at"]
    receipt["scenario_results"][0]["finished_at"] = "2020-01-01T00:00:00.000000Z"
    errors = replay.validate_receipt(receipt, candidate_root=root, pr_number=535, candidate_sha="a" * 40)
    assert any("precedes" in e for e in errors)


def test_adversarial_11_malformed_receipt_json_fails_closed(tmp_path):
    root = _candidate_root(tmp_path)
    errors = replay.validate_receipt("not a dict", candidate_root=root, pr_number=535, candidate_sha="a" * 40)
    assert errors == ["receipt is not a JSON object"]


def test_adversarial_12_duplicate_scenario_id_hiding_a_failing_result_is_rejected(tmp_path):
    receipt, root = _good_receipt(tmp_path)
    failing = dict(next(r for r in receipt["scenario_results"] if r["scenario_id"] == "A"))
    failing["outcome"] = "fail"
    passing_duplicate = dict(failing, outcome="pass")
    others = [r for r in receipt["scenario_results"] if r["scenario_id"] != "A"]
    # Last-write-wins indexing would collapse these to the trailing passing
    # duplicate and satisfy the set-membership check while hiding the failing one.
    receipt["scenario_results"] = [failing, *others, passing_duplicate]
    errors = replay.validate_receipt(receipt, candidate_root=root, pr_number=535, candidate_sha="a" * 40)
    assert any("duplicate scenario_id 'A'" in e for e in errors)
    assert any("exactly" in e and "scenario_results" in e for e in errors)


def test_adversarial_13_non_object_scenario_entry_is_rejected(tmp_path):
    receipt, root = _good_receipt(tmp_path)
    receipt["scenario_results"][0] = "not a JSON object"
    errors = replay.validate_receipt(receipt, candidate_root=root, pr_number=535, candidate_sha="a" * 40)
    assert any("is not a JSON object" in e for e in errors)


def test_adversarial_14_missing_scenario_id_is_rejected(tmp_path):
    receipt, root = _good_receipt(tmp_path)
    del receipt["scenario_results"][0]["scenario_id"]
    errors = replay.validate_receipt(receipt, candidate_root=root, pr_number=535, candidate_sha="a" * 40)
    assert any("missing or non-string scenario_id" in e for e in errors)


# --- No production authority resolver may consult this diagnostic status --


@pytest.mark.parametrize(
    "relative_path",
    [
        "scripts/hunter_merge_readiness_v2.py",
        "scripts/hunter_governance_review_v2.py",
        "scripts/hunter_defect_prevention_preflight.py",
    ],
)
def test_no_production_authority_resolver_consults_the_replay_status(relative_path):
    root = Path(__file__).resolve().parents[1]
    source = (root / relative_path).read_text(encoding="utf-8")
    assert "Hunter Trusted Orchestrator Replay" not in source
    assert not re.search(r"orchestrator[-_]replay", source, re.IGNORECASE)


# --- S7631: the privileged publisher is checkout-free by construction ------
#
# githubactions:S7631 ("no untrusted code executed from a fork") was still
# open after pinning the trusted-controller checkout's ref to the literal
# `main`: Sonar's live trace kept flagging the mere presence of
# actions/checkout inside the workflow_run-triggered (privileged) job,
# regardless of its ref. The structural fix removes that checkout entirely --
# these tests prove it stays removed, that nothing replaces it with an
# equivalent repository-materializing or repository-executing step, and that
# the inline validation logic that took its place still behaves identically
# to validate_receipt_trusted_fields for both an accepted and a rejected
# receipt.


def _publish_workflow_path() -> Path:
    return (
        Path(__file__).resolve().parents[1] / ".github" / "workflows" / "hunter-trusted-orchestrator-replay-publish.yml"
    )


def _publish_workflow_text() -> str:
    return _publish_workflow_path().read_text(encoding="utf-8")


def _publish_workflow_doc() -> dict:
    import yaml

    return yaml.safe_load(_publish_workflow_text())


def _publish_workflow_step_directives() -> list[str]:
    """Every step's `uses:`/`run:` value -- i.e. what the job actually does,
    as YAML parses it, excluding prose comments (which this file's own
    header comments legitimately mention "actions/checkout" and "git clone"
    *by name*, to explain what is no longer present).
    """

    doc = _publish_workflow_doc()
    steps = doc["jobs"]["publish-proof"]["steps"]
    directives = []
    for step in steps:
        if "uses" in step:
            directives.append(step["uses"])
        if "run" in step:
            directives.append(step["run"])
    return directives


def test_publish_workflow_contains_no_checkout_action():
    for directive in _publish_workflow_step_directives():
        assert "actions/checkout" not in directive


def test_publish_workflow_contains_no_git_clone_fetch_or_checkout_commands():
    for directive in _publish_workflow_step_directives():
        for forbidden in ("git clone", "git fetch", "git checkout", "git pull"):
            assert forbidden not in directive, f"found {forbidden!r} in the checkout-free privileged publisher"


def test_publish_workflow_executes_no_repository_script():
    doc = _publish_workflow_doc()
    steps = doc["jobs"]["publish-proof"]["steps"]
    text = "\n".join(step.get("run", "") for step in steps)
    # Only the credential-free trusted-replay job runs the base-controlled
    # repository scripts. The status writer must remain checkout-free.
    assert "python scripts/" not in text
    assert re.search(r"^\s*python - <<'PY'\s*$", text, re.MULTILINE)


def test_publish_workflow_inline_validation_treats_downloaded_artifacts_only_as_data():
    doc = _publish_workflow_doc()
    steps = doc["jobs"]["publish-proof"]["steps"]
    validate_step = next(s for s in steps if s.get("id") == "validate_receipt")
    inline_source = validate_step["run"]
    # Only ever opened/parsed as text/JSON -- never executed, imported, or
    # handed to a subprocess/shell.
    for forbidden in ("exec(", "eval(", "import_module", "__import__(", "subprocess", "os.system", "os.popen"):
        assert forbidden not in inline_source, f"found {forbidden!r} in the checkout-free inline validator"
    assert "json.load" in inline_source or "json.loads" in inline_source


def test_publish_workflow_uses_no_candidate_controlled_field_as_an_executable_path():
    doc = _publish_workflow_doc()
    steps = doc["jobs"]["publish-proof"]["steps"]
    for step in steps:
        run_text = step.get("run")
        if not run_text:
            continue
        # No candidate/workflow_run-sourced expression is ever spliced
        # directly into a shell/run body -- every such value is threaded
        # through `env:` and read back as a shell/Python variable instead
        # (the same invariant the earlier expression-injection fix
        # established, re-checked here so a future edit can't reintroduce it
        # specifically in the now-checkout-free publisher).
        assert not re.search(r"\$\{\{\s*github\.event\.(pull_request|workflow_run)\.", run_text)


def test_publish_workflow_pr_head_binding_remains_fail_closed():
    doc = _publish_workflow_doc()
    steps = doc["jobs"]["publish-proof"]["steps"]
    context_step = next(s for s in steps if s.get("id") == "context")
    assert context_step["env"]["RUN_ID"] == "${{ github.event.workflow_run.id }}"
    assert "pull_requests[0].number" in context_step["run"]
    assert '[ "$run_event" = pull_request ] && [ "$head_sha" != "$run_sha" ]' in context_step["run"]
    assert ".head.sha == $head and .base.sha == $base" in context_step["run"]
    assert "exit 1" in context_step["run"]


def _extract_inline_validate_script() -> str:
    import textwrap

    doc = _publish_workflow_doc()
    steps = doc["jobs"]["publish-proof"]["steps"]
    run_text = next(s["run"] for s in steps if s.get("id") == "validate_receipt")
    lines = run_text.splitlines()
    start = next(i for i, line in enumerate(lines) if line.strip() == "python - <<'PY'")
    end = next(i for i, line in enumerate(lines) if i > start and line.strip() == "PY")
    return textwrap.dedent("\n".join(lines[start + 1 : end]))


def test_inline_validate_script_is_syntactically_valid_python():
    import ast

    ast.parse(_extract_inline_validate_script())


def _run_inline_validate_script(
    work: Path, *, conclusion: str, pr_number: int, candidate_sha: str
) -> tuple[int, str, str, str]:
    import os as _os

    script_path = work / "inline_validate.py"
    script_path.write_text(_extract_inline_validate_script(), encoding="utf-8")
    github_output = work / "github_output.txt"
    github_output.write_text("", encoding="utf-8")
    env = dict(_os.environ)
    env.update(
        {
            "WORKFLOW_CONCLUSION": conclusion,
            "REPLAY_JOB_RESULT": "success",
            "DIGEST_JOB_RESULT": "success",
            "PR_NUMBER": str(pr_number),
            "CANDIDATE_SHA": candidate_sha,
            "GITHUB_OUTPUT": str(github_output),
        }
    )
    result = subprocess.run([sys.executable, str(script_path)], cwd=str(work), env=env, capture_output=True, text=True)
    return result.returncode, result.stdout, result.stderr, github_output.read_text(encoding="utf-8")


def _write_trusted_fetched_files(work: Path) -> None:
    repo_root = Path(__file__).resolve().parents[1]
    (work / "trusted-controller.fetched").write_text(
        (repo_root / "scripts" / "hunter_trusted_orchestrator_replay.py").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    (work / "trusted-worker.fetched").write_text(
        (repo_root / "scripts" / "hunter_trusted_orchestrator_replay_worker.py").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    (work / "trusted-definition.fetched").write_text(
        (repo_root / "scripts" / "hunter_trusted_orchestrator_replay_definition.json").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    (work / "trusted-main-sha.fetched").write_text(replay._trusted_harness_sha(), encoding="utf-8")
    workflow_text = (repo_root / ".github" / "workflows" / "hunter-trusted-orchestrator-replay-validate.yml").read_text(
        encoding="utf-8"
    )
    (work / "executed-validate-workflow.fetched").write_text(workflow_text, encoding="utf-8")
    (work / "trusted-validate-workflow.fetched").write_text(workflow_text, encoding="utf-8")


def test_checkout_free_inline_validator_accepts_a_genuinely_good_receipt(tmp_path):
    receipt, _root = _good_receipt(tmp_path)
    (tmp_path / "replay-receipt.json").write_text(json.dumps(receipt), encoding="utf-8")
    (tmp_path / "digest-check.json").write_text(json.dumps({"errors": []}), encoding="utf-8")
    _write_trusted_fetched_files(tmp_path)

    returncode, stdout, _stderr, github_output = _run_inline_validate_script(
        tmp_path, conclusion="success", pr_number=535, candidate_sha="a" * 40
    )
    assert returncode == 0
    assert "REPLAY VALIDATION PASSED" in stdout
    assert "result=success" in github_output

    # And it agrees with the trusted module's own validate_receipt_trusted_fields
    # for the identical receipt and trusted event fields.
    assert replay.validate_receipt_trusted_fields(receipt, pr_number=535, candidate_sha="a" * 40) == []


def test_checkout_free_inline_validator_rejects_a_forged_candidate_sha(tmp_path):
    receipt, _root = _good_receipt(tmp_path)
    receipt["candidate_sha"] = "f" * 40
    (tmp_path / "replay-receipt.json").write_text(json.dumps(receipt), encoding="utf-8")
    (tmp_path / "digest-check.json").write_text(json.dumps({"errors": []}), encoding="utf-8")
    _write_trusted_fetched_files(tmp_path)

    returncode, _stdout, stderr, github_output = _run_inline_validate_script(
        tmp_path, conclusion="success", pr_number=535, candidate_sha="a" * 40
    )
    assert returncode == 0  # the inline script itself exits 0; failure is reported via GITHUB_OUTPUT
    assert "candidate_sha" in stderr
    assert "result=failure" in github_output

    # Same disposition as the trusted module's own validation for the same forgery.
    module_errors = replay.validate_receipt_trusted_fields(receipt, pr_number=535, candidate_sha="a" * 40)
    assert any("candidate_sha" in e for e in module_errors)


def test_checkout_free_inline_validator_rejects_a_tampered_executed_workflow_definition(tmp_path):
    receipt, _root = _good_receipt(tmp_path)
    (tmp_path / "replay-receipt.json").write_text(json.dumps(receipt), encoding="utf-8")
    (tmp_path / "digest-check.json").write_text(json.dumps({"errors": []}), encoding="utf-8")
    _write_trusted_fetched_files(tmp_path)
    # A candidate keeps the workflow name and every receipt field intact while
    # swapping the executed definition's trigger/steps/permissions.
    (tmp_path / "executed-validate-workflow.fetched").write_text(
        "name: Hunter / Trusted Orchestrator Replay Validate\non:\n  pull_request_target:\n",
        encoding="utf-8",
    )

    returncode, _stdout, stderr, github_output = _run_inline_validate_script(
        tmp_path, conclusion="success", pr_number=535, candidate_sha="a" * 40
    )
    assert returncode == 0  # the inline script itself exits 0; failure is reported via GITHUB_OUTPUT
    assert "trusted base-approved definition" in stderr
    assert "result=failure" in github_output


def test_checkout_free_inline_validator_rejects_incomplete_evidence():
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        # No replay-receipt.json / digest-check.json written -- mirrors a
        # failed or cancelled upstream validate-replay run.
        returncode, _stdout, stderr, github_output = _run_inline_validate_script(
            work, conclusion="success", pr_number=535, candidate_sha="a" * 40
        )
        assert returncode == 0
        assert "did not produce complete evidence" in stderr
        assert "result=failure" in github_output


def test_checkout_free_inline_validator_rejects_a_non_success_workflow_conclusion(tmp_path):
    receipt, _root = _good_receipt(tmp_path)
    (tmp_path / "replay-receipt.json").write_text(json.dumps(receipt), encoding="utf-8")
    (tmp_path / "digest-check.json").write_text(json.dumps({"errors": []}), encoding="utf-8")

    returncode, _stdout, stderr, github_output = _run_inline_validate_script(
        tmp_path, conclusion="failure", pr_number=535, candidate_sha="a" * 40
    )
    assert returncode == 0
    assert "did not produce complete evidence" in stderr
    assert "result=failure" in github_output


# --- S8707: raw argparse values never reach build_receipt or the receipt --
#
# pythonsecurity:S8707 stayed open after validating candidate_sha in place:
# the live trace showed args.pr flowing, unvalidated, straight into
# build_receipt and the persisted receipt. The fix builds a new,
# validated TrustedReplayIdentity from validated primitives at CLI ingress
# and threads *that* everywhere in place of args.pr / args.candidate_sha.
# These tests prove the normalization actually rejects out-of-domain input,
# that a valid identity still succeeds end to end, that the persisted
# receipt carries only the normalized values, and that _cmd_run/_cmd_validate
# no longer reference the raw argparse fields at all.


def test_run_cli_rejects_a_non_integer_pr(tmp_path):
    root = _candidate_root(tmp_path)
    run = subprocess.run(
        [
            sys.executable,
            str(Path(replay.__file__)),
            "run",
            "--workspace-root",
            str(tmp_path),
            "--candidate-root",
            str(root),
            "--pr",
            "not-a-number",
            "--candidate-sha",
            "a" * 40,
            "--out",
            "receipt.json",
        ],
        capture_output=True,
        text=True,
    )
    assert run.returncode == 2  # argparse's own usage error for a malformed --pr
    assert "invalid int value" in run.stderr


@pytest.mark.parametrize("bad_pr", [0, -5, -1])
def test_run_cli_rejects_a_zero_or_negative_pr(tmp_path, bad_pr):
    root = _candidate_root(tmp_path)
    run = subprocess.run(
        [
            sys.executable,
            str(Path(replay.__file__)),
            "run",
            "--workspace-root",
            str(tmp_path),
            "--candidate-root",
            str(root),
            "--pr",
            f"{bad_pr}",
            "--candidate-sha",
            "a" * 40,
            "--out",
            "receipt.json",
        ],
        capture_output=True,
        text=True,
    )
    assert run.returncode != 0
    assert "must be between" in run.stderr


def test_run_cli_rejects_an_oversized_pr(tmp_path):
    root = _candidate_root(tmp_path)
    run = subprocess.run(
        [
            sys.executable,
            str(Path(replay.__file__)),
            "run",
            "--workspace-root",
            str(tmp_path),
            "--candidate-root",
            str(root),
            "--pr",
            "99999999999",
            "--candidate-sha",
            "a" * 40,
            "--out",
            "receipt.json",
        ],
        capture_output=True,
        text=True,
    )
    assert run.returncode != 0
    assert "must be between" in run.stderr


def test_parse_trusted_replay_identity_accepts_a_valid_pr_and_sha():
    identity = replay.parse_trusted_replay_identity(raw_pr=535, raw_candidate_sha="a" * 40)
    assert identity.pr_number == 535
    assert identity.candidate_sha == "a" * 40


@pytest.mark.parametrize("bad_pr", [0, -1, 10_000_001])
def test_parse_trusted_replay_identity_rejects_out_of_domain_pr(bad_pr):
    with pytest.raises(ValueError, match="must be between"):
        replay.parse_trusted_replay_identity(raw_pr=bad_pr, raw_candidate_sha="a" * 40)


def test_run_cli_persists_only_the_normalized_identity_values(tmp_path):
    root = _candidate_root(tmp_path)
    out_path = tmp_path / "receipt.json"

    run = subprocess.run(
        [
            sys.executable,
            str(Path(replay.__file__)),
            "run",
            "--workspace-root",
            str(tmp_path),
            "--candidate-root",
            root.name,
            "--pr",
            "535",
            "--candidate-sha",
            "A" * 40,  # uppercase hex, valid but not yet "normalized" casing
            "--out",
            out_path.name,
        ],
        capture_output=True,
        text=True,
    )
    assert run.returncode == 0, run.stderr
    receipt = json.loads(out_path.read_text())
    assert receipt["candidate_pr"] == 535
    assert isinstance(receipt["candidate_pr"], int)
    assert receipt["candidate_sha"] == "A" * 40
    assert isinstance(receipt["candidate_sha"], str)


def test_cmd_run_and_cmd_validate_never_forward_raw_argparse_pr_or_sha():
    import inspect

    run_source = inspect.getsource(replay._cmd_run)
    validate_source = inspect.getsource(replay._cmd_validate)
    for source, name in ((run_source, "_cmd_run"), (validate_source, "_cmd_validate")):
        assert "parse_trusted_replay_identity" in source, f"{name} does not construct a normalized identity"
        # `args.pr`/`args.candidate_sha` may appear exactly once each -- as
        # the raw_pr=/raw_candidate_sha= inputs to parse_trusted_replay_identity
        # itself -- and never again downstream (build_receipt,
        # validate_receipt_trusted_fields, or the persisted receipt must
        # read only the normalized `identity` object).
        assert source.count("args.pr") == 1, f"{name} references args.pr somewhere other than identity construction"
        assert (
            source.count("args.candidate_sha") == 1
        ), f"{name} references args.candidate_sha somewhere other than identity construction"


def test_trusted_replay_workflows_separate_candidate_and_publisher_permissions():
    import yaml

    root = Path(__file__).resolve().parents[1] / ".github" / "workflows"
    validate = yaml.safe_load((root / "hunter-trusted-orchestrator-replay-validate.yml").read_text())
    publish = yaml.safe_load((root / "hunter-trusted-orchestrator-replay-publish.yml").read_text())
    # The candidate-touching validate workflow runs unprivileged on
    # `pull_request`, never the privileged `pull_request_target`; the
    # privileged publisher (workflow_run, base-owned) independently
    # re-derives every trusted quantity and re-verifies the executed
    # workflow definition against the trusted base definition.
    validate_header = (root / "hunter-trusted-orchestrator-replay-validate.yml").read_text().split("jobs:", 1)[0]
    assert "pull_request:" in validate_header
    assert "pull_request_target:" not in validate_header
    assert "workflow_dispatch:" in validate_header
    assert set(validate[True]["workflow_dispatch"]["inputs"]) == {"pr_number", "candidate_sha", "base_sha"}
    assert "workflow_run:" not in validate_header
    assert validate["jobs"]
    for job in validate["jobs"].values():
        checkouts = [step for step in job["steps"] if "actions/checkout" in step.get("uses", "")]
        assert any(
            step.get("with", {}).get("ref") == "${{ github.event.pull_request.base.sha || github.sha }}"
            for step in checkouts
        )
        assert all(step.get("with", {}).get("ref") != "${{ github.head_ref }}" for step in checkouts)
    assert "workflow_run:" in (root / "hunter-trusted-orchestrator-replay-publish.yml").read_text().split("jobs:", 1)[0]
    for job in validate["jobs"].values():
        assert job["permissions"] in ({"contents": "read"}, {"contents": "read", "pull-requests": "read"})
        assert not any("statuses" in str(step) for step in job["steps"])
        for step in job["steps"]:
            if "uses" in step and "actions/checkout" in step["uses"]:
                assert step["with"]["persist-credentials"] is False
    publisher = publish["jobs"]["publish-proof"]
    assert publisher["permissions"]["statuses"] == "write"
    assert publisher["permissions"]["pull-requests"] == "read"
    assert all("actions/checkout" not in step.get("uses", "") for step in publisher["steps"])
    assert '[ "$run_event" = pull_request ] && [ "$head_sha" != "$run_sha" ]' in publisher["steps"][0]["run"]


def test_replay_publisher_uses_only_upstream_unprivileged_evidence():
    doc = _publish_workflow_doc()
    jobs = doc["jobs"]
    assert set(jobs) == {"publish-proof"}
    publisher = jobs["publish-proof"]
    assert "needs" not in publisher
    assert "always()" in publisher["if"]
    assert publisher["permissions"]["statuses"] == "write"
    downloads = [step for step in publisher["steps"] if "download-artifact" in step.get("uses", "")]
    assert len(downloads) == 2
    assert {step["with"]["name"] for step in downloads} == {"replay-receipt", "digest-check"}
    assert all(step["with"]["run-id"] == "${{ github.event.workflow_run.id }}" for step in downloads)
    assert all(step["with"]["github-token"] == "${{ github.token }}" for step in downloads)
    assert all(step["continue-on-error"] is True for step in downloads)
    assert not any("actions/checkout" in step.get("uses", "") for step in publisher["steps"])
    assert not any(
        "python scripts/hunter_trusted_orchestrator_replay.py" in step.get("run", "") for step in publisher["steps"]
    )
    validator = next(step for step in publisher["steps"] if step.get("id") == "validate_receipt")
    assert 'conclusion != "success"' in validator["run"]


def test_inline_validator_fails_closed_on_failed_replay_job_even_with_forged_green_artifacts(tmp_path):
    receipt, _ = _good_receipt(tmp_path)
    (tmp_path / "replay-receipt.json").write_text(json.dumps(receipt), encoding="utf-8")
    (tmp_path / "digest-check.json").write_text(json.dumps({"errors": []}), encoding="utf-8")
    _write_trusted_fetched_files(tmp_path)
    script = _extract_inline_validate_script()
    import os as _os

    for failed_job in ("WORKFLOW_CONCLUSION", "REPLAY_JOB_RESULT", "DIGEST_JOB_RESULT"):
        work = tmp_path / failed_job
        work.mkdir()
        for name in (
            "replay-receipt.json",
            "digest-check.json",
            "trusted-controller.fetched",
            "trusted-worker.fetched",
            "trusted-definition.fetched",
            "trusted-main-sha.fetched",
        ):
            (work / name).write_bytes((tmp_path / name).read_bytes())
        output = work / "output.txt"
        env = dict(
            _os.environ,
            WORKFLOW_CONCLUSION="success",
            REPLAY_JOB_RESULT="success",
            DIGEST_JOB_RESULT="success",
            PR_NUMBER="535",
            CANDIDATE_SHA="a" * 40,
            GITHUB_OUTPUT=str(output),
        )
        env[failed_job] = "failure"
        result = subprocess.run([sys.executable, "-c", script], cwd=work, env=env, capture_output=True, text=True)
        assert result.returncode == 0, result.stderr
        assert "result=failure" in output.read_text()


def test_replay_failure_cannot_skip_status_publication():
    jobs = _publish_workflow_doc()["jobs"]
    assert "always()" in jobs["publish-proof"]["if"]
    assert "!cancelled()" in jobs["publish-proof"]["if"]
    assert jobs["publish-proof"]["permissions"]["statuses"] == "write"
    assert set(jobs) == {"publish-proof"}


def test_status_publication_runs_after_upstream_failure_so_status_never_stays_pending():
    import yaml

    doc = yaml.safe_load(Path(".github/workflows/hunter-trusted-orchestrator-replay-publish.yml").read_text())
    steps = doc["jobs"]["publish-proof"]["steps"]
    publish = next(step for step in steps if step.get("name") == "Publish exact-head PR-bound status")
    assert "always()" in publish["if"]
    assert "steps.context.outcome" in publish["if"]


def test_publisher_binds_to_the_runs_authoritative_head_sha_not_the_dynamic_pr_head_field():
    import yaml

    doc = yaml.safe_load(Path(".github/workflows/hunter-trusted-orchestrator-replay-publish.yml").read_text())
    context = next(s for s in doc["jobs"]["publish-proof"]["steps"] if s.get("id") == "context")["run"]
    # `.pull_requests[0].head.sha` is resolved dynamically by the API to the
    # PR's *current* head, so it cannot identify the commit the triggering run
    # actually executed; the run's own `head_sha` is authoritative.
    assert ".head_sha" in context
    assert "pull_requests[0].head.sha" not in context
    assert doc["jobs"]["publish-proof"]["concurrency"]["cancel-in-progress"] is False


def test_publisher_accepts_ref_qualified_validation_run_path_only_for_expected_workflow():
    import subprocess

    doc = _publish_workflow_doc()
    context = next(step for step in doc["jobs"]["publish-proof"]["steps"] if step.get("id") == "context")["run"]
    # Execute the actual publisher guard rather than copying its comparison.
    guard = context[context.index('if [ "${run_path%%@*}"') :]
    guard = guard[: guard.index('title="$(jq')]
    expected = ".github/workflows/hunter-trusted-orchestrator-replay-validate.yml"
    for path, accepted in (
        (expected, True),
        (expected + "@refs/heads/main", True),
        (expected + "@feature-branch", True),
        (".github/workflows/untrusted.yml@refs/heads/main", False),
        (expected + ".evil@main", False),
    ):
        result = subprocess.run(
            ["bash", "-c", 'run_path="$1"\n' + guard, "guard", path],
            capture_output=True,
            text=True,
            check=False,
        )
        assert (result.returncode == 0) is accepted, (path, result.stderr)


def test_publisher_latest_run_match_is_bound_to_the_exact_run_head_sha():
    import yaml

    doc = yaml.safe_load(Path(".github/workflows/hunter-trusted-orchestrator-replay-publish.yml").read_text())
    context = next(s for s in doc["jobs"]["publish-proof"]["steps"] if s.get("id") == "context")["run"]
    assert "pull_requests[0].number" in context
    assert '-f head_sha="$head_sha"' in context and '-f head_sha="$base_sha"' in context
    assert ".head_sha == $head" in context and ".head_sha == $base" in context
    assert "$3 == sha && $4 == pr" not in context and '-v pr="$pr_number"' not in context


def test_publisher_latest_run_lookup_is_paginated_and_bound_to_exact_pr_head():
    import yaml

    doc = yaml.safe_load(Path(".github/workflows/hunter-trusted-orchestrator-replay-publish.yml").read_text())
    context = next(s for s in doc["jobs"]["publish-proof"]["steps"] if s.get("id") == "context")["run"]
    assert "--paginate" in context
    assert "-f event=pull_request" in context
    assert ".head_sha" in context
    assert "pull_requests[0].head.sha" not in context
    assert '-f head_sha="$head_sha"' in context
    assert '-f head_sha="$base_sha"' in context
    assert ".head_sha == $head" in context and ".head_sha == $base" in context
    assert 'if [ "$latest_run" != "$RUN_ID" ]; then' in context
    assert '-f branch="$head_ref"' not in context


def test_hosted_replay_fails_closed_without_network_namespace(monkeypatch):
    monkeypatch.setenv("HUNTER_REPLAY_REQUIRE_NETNS", "1")
    monkeypatch.setattr(replay.Path, "is_file", lambda self: False if str(self) == "/usr/bin/bwrap" else True)
    with pytest.raises(RuntimeError, match="requires executable /usr/bin/bwrap"):
        replay._network_isolated_worker_command([sys.executable, "-c", "pass"])


def test_hosted_replay_uses_fixed_network_namespace_binary(monkeypatch):
    monkeypatch.setenv("HUNTER_REPLAY_REQUIRE_NETNS", "1")
    monkeypatch.setattr(replay.Path, "is_file", lambda self: True)
    monkeypatch.setattr(replay.os, "access", lambda *_args: True)
    command = replay._network_isolated_worker_command([sys.executable, "-c", "pass"])
    assert command[0] == "/usr/bin/bwrap"
    assert "--unshare-net" in command
    assert command[-3:] == [sys.executable, "-c", "pass"]


def test_hosted_netns_provisioning_lifts_the_apparmor_userns_restriction_before_the_first_bwrap_use():
    import yaml

    doc = yaml.safe_load(Path(".github/workflows/hunter-trusted-orchestrator-replay-validate.yml").read_text())
    steps = [step for job in doc["jobs"].values() for step in job["steps"]]
    provision = next(step for step in steps if "network namespace" in step.get("name", ""))["run"]
    sysctl = provision.index("kernel.apparmor_restrict_unprivileged_userns=0")
    assert sysctl < provision.index("/usr/bin/bwrap --die-with-parent")


def _candidate_with_symlinked_module(tmp_path):
    trusted = tmp_path / "trusted"
    (trusted / "scripts").mkdir(parents=True)
    (trusted / "scripts" / "hunter_review_orchestrator.py").write_text("TRUSTED = True\n", encoding="utf-8")
    candidate = tmp_path / "candidate"
    (candidate / "scripts").mkdir(parents=True)
    (candidate / "scripts" / "hunter_review_orchestrator.py").symlink_to(
        trusted / "scripts" / "hunter_review_orchestrator.py"
    )
    return candidate


def test_symlinked_candidate_module_is_refused_for_digest_and_import(tmp_path):
    candidate = _candidate_with_symlinked_module(tmp_path)
    with pytest.raises(ValueError, match="symlink|outside"):
        worker.candidate_module_digest(candidate, "A")
    with pytest.raises(ValueError, match="symlink|outside"):
        worker._import_candidate(candidate, "hunter_review_orchestrator")


def test_regular_confined_candidate_module_is_accepted(tmp_path):
    candidate = tmp_path / "candidate"
    (candidate / "scripts").mkdir(parents=True)
    (candidate / "scripts" / "hunter_review_orchestrator.py").write_text("X = 1\n", encoding="utf-8")
    assert len(worker.candidate_module_digest(candidate, "A")) == 64
    worker.assert_candidate_scripts_confined(candidate)


def test_publisher_resolves_both_validation_job_conclusions_from_the_triggering_run():
    import yaml

    doc = yaml.safe_load(Path(".github/workflows/hunter-trusted-orchestrator-replay-publish.yml").read_text())
    steps = doc["jobs"]["publish-proof"]["steps"]
    context = next(step for step in steps if step.get("id") == "context")["run"]
    assert "actions/runs/${RUN_ID}/attempts/${run_attempt}/jobs" in context
    assert steps[0]["env"]["EVENT_ATTEMPT"] == "${{ github.event.workflow_run.run_attempt }}"
    assert 'run_attempt="$EVENT_ATTEMPT"' in context
    assert 'current_attempt="$(printf' in context
    assert 'if [ "$current_attempt" != "$run_attempt" ]; then' in context
    assert "triggering attempt $run_attempt was superseded" in context
    assert 'run_attempt="$(printf' not in context
    assert "for poll in 1 2 3 4 5 6" in context
    assert '"$replay_job" != "none"' in context
    assert '"$digest_job" != "none"' in context
    assert 'if [ "$poll" -lt 6 ]; then sleep 5; fi' in context
    assert (
        "Trusted Candidate Orchestrator Replay" in context
        and "Independently Verify Candidate Module Digests" in context
    )
    assert "${replay_job:-missing}" in context and "${digest_job:-missing}" in context
    validator = next(step for step in steps if step.get("id") == "validate_receipt")
    assert validator["env"]["REPLAY_JOB_RESULT"] == "${{ steps.context.outputs.replay_job_result }}"
    assert validator["env"]["DIGEST_JOB_RESULT"] == "${{ steps.context.outputs.digest_job_result }}"


def test_symlinked_directory_in_candidate_scripts_tree_is_refused(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "module.py").write_text("X = 1\n", encoding="utf-8")
    candidate = tmp_path / "candidate"
    (candidate / "scripts").mkdir(parents=True)
    (candidate / "scripts" / "helpers").symlink_to(outside, target_is_directory=True)
    with pytest.raises(ValueError, match="symlink"):
        worker.assert_candidate_scripts_confined(candidate)


def test_worker_environment_is_an_allowlist_and_drops_runner_credentials(monkeypatch):
    for name in ("ACTIONS_RUNTIME_TOKEN", "ACTIONS_ID_TOKEN_REQUEST_TOKEN", "GITHUB_TOKEN", "GH_TOKEN", "SOME_SECRET"):
        monkeypatch.setenv(name, "secret-value")
    monkeypatch.setenv("PATH", "/usr/bin")
    env = replay._isolated_env()
    assert "secret-value" not in env.values()
    assert not any(name in env for name in ("ACTIONS_RUNTIME_TOKEN", "ACTIONS_ID_TOKEN_REQUEST_TOKEN", "SOME_SECRET"))
    assert env["GITHUB_TOKEN"] == "" and env["GH_TOKEN"] == "" and env["PATH"] == "/usr/bin"


def test_replay_step_launches_the_sandbox_with_a_cleared_environment():
    import yaml

    doc = yaml.safe_load(Path(".github/workflows/hunter-trusted-orchestrator-replay-validate.yml").read_text())
    steps = [step for job in doc["jobs"].values() for step in job["steps"]]
    run = next(step for step in steps if step.get("name", "").startswith("Run trusted candidate"))["run"]
    assert "env -i " in run and run.index("env -i ") < run.index("/usr/bin/bwrap")


def test_import_path_drops_the_trusted_scripts_directory_so_missing_helpers_do_not_fall_back(tmp_path):
    trusted = tmp_path / "trusted" / "scripts"
    trusted.mkdir(parents=True)
    candidate_scripts = tmp_path / "candidate" / "scripts"
    candidate_scripts.mkdir(parents=True)
    other = tmp_path / "site"
    other.mkdir()
    result = worker.isolated_import_path(
        [str(trusted), str(other), str(candidate_scripts)], candidate_scripts.parent, trusted
    )
    assert result == [str(candidate_scripts.resolve()), str(candidate_scripts.parent.resolve()), str(other)]


def test_replay_sandbox_uses_a_private_dev_tree_not_the_host_devices():
    import yaml

    doc = yaml.safe_load(Path(".github/workflows/hunter-trusted-orchestrator-replay-validate.yml").read_text())
    runs = "\n".join(step.get("run", "") for job in doc["jobs"].values() for step in job["steps"])
    assert "--dev-bind" not in runs
    assert runs.count("--dev /dev") == 2


def test_replay_sandboxes_mask_host_run_sockets_after_binding_the_host_root(monkeypatch):
    monkeypatch.setenv("HUNTER_REPLAY_REQUIRE_NETNS", "1")
    monkeypatch.setattr(replay.Path, "is_file", lambda self: True)
    monkeypatch.setattr(replay.os, "access", lambda *_args: True)
    import yaml

    doc = yaml.safe_load(Path(".github/workflows/hunter-trusted-orchestrator-replay-validate.yml").read_text())
    runs = "\n".join(step.get("run", "") for job in doc["jobs"].values() for step in job["steps"])
    assert runs.count("--tmpfs /run") == runs.count("--ro-bind / /") == 2
    assert all(
        line.index("--ro-bind / /") < line.index("--tmpfs /run")
        for line in runs.splitlines()
        if "--ro-bind / /" in line
    )
    command = replay._network_isolated_worker_command(["python", "w.py"])
    assert command.index("--ro-bind") < command.index("/run") and command[command.index("/run") - 1] == "--tmpfs"


def test_fixture_is_restored_before_each_worker_launch(tmp_path, monkeypatch):
    fixture = tmp_path / "fixture.json"
    victim = tmp_path / "victim.txt"
    victim.write_text("keep", encoding="utf-8")
    fixture.symlink_to(victim)
    seen = []

    def fake_run(*_args, **_kwargs):
        seen.append(fixture.read_text(encoding="utf-8"))
        raise RuntimeError("stop")

    monkeypatch.setattr(replay.subprocess, "run", fake_run)
    with pytest.raises(RuntimeError, match="stop"):
        replay._run_scenario("A", tmp_path / "candidate", fixture, workspace_root=tmp_path)
    assert json.loads(seen[0]) == replay.FIXTURE
    assert not fixture.is_symlink() and victim.read_text(encoding="utf-8") == "keep"


def _scripts_candidate(tmp_path, files):
    candidate = tmp_path / "candidate"
    (candidate / "scripts").mkdir(parents=True)
    (candidate / "scripts" / "hunter_review_orchestrator.py").write_text("X = 1\n", encoding="utf-8")
    for relative, content in files.items():
        target = candidate / "scripts" / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
    return candidate


@pytest.mark.parametrize(
    "relative",
    ["hunter_helper.py", "hunter_pkg/__init__.py", "hunter_pkg/sub.py", "native.so", "__pycache__/x.cpython-311.pyc"],
)
def test_digest_binds_to_every_file_in_the_candidate_scripts_tree(tmp_path, relative):
    candidate = _scripts_candidate(tmp_path, {relative: b"one"})
    before = worker.candidate_module_digest(candidate, "A")
    (candidate / "scripts" / relative).write_bytes(b"two")
    assert worker.candidate_module_digest(candidate, "A") != before


def test_adding_any_file_to_the_scripts_tree_changes_the_digest(tmp_path):
    candidate = _scripts_candidate(tmp_path, {})
    before = worker.candidate_module_digest(candidate, "A")
    (candidate / "scripts" / "hunter_new.py").write_text("y = 1\n", encoding="utf-8")
    assert worker.candidate_module_digest(candidate, "A") != before


def test_a_declared_entry_module_missing_from_the_tree_is_refused(tmp_path):
    candidate = tmp_path / "candidate"
    (candidate / "scripts").mkdir(parents=True)
    with pytest.raises(ValueError, match="missing"):
        worker.candidate_module_digest(candidate, "A")


def test_the_worker_never_writes_bytecode_into_the_candidate_tree():
    assert sys.dont_write_bytecode is True


def test_publisher_rechecks_the_latest_run_immediately_before_publishing():
    import yaml

    doc = yaml.safe_load(Path(".github/workflows/hunter-trusted-orchestrator-replay-publish.yml").read_text())
    steps = doc["jobs"]["publish-proof"]["steps"]
    names = [step.get("id") or step.get("name") for step in steps]
    recheck = next(step for step in steps if step.get("id") == "recheck")
    publish = next(step for step in steps if step.get("name") == "Publish exact-head PR-bound status")
    assert names.index("recheck") < names.index(publish["name"])
    assert "no longer the latest validation run" in recheck["run"] and "exit 1" in recheck["run"]
    assert "--paginate" in recheck["run"]
    assert ".head.sha" in recheck["run"] and 'pr_head" != "$HEAD_SHA"' in recheck["run"]
    assert "-f event=pull_request" in recheck["run"]
    assert "steps.recheck.outcome == 'success'" in publish["if"]


def test_replay_step_binds_the_trusted_harness_and_candidate_read_only_over_the_writable_workspace():
    import yaml

    doc = yaml.safe_load(Path(".github/workflows/hunter-trusted-orchestrator-replay-validate.yml").read_text())
    steps = [step for job in doc["jobs"].values() for step in job["steps"]]
    run = next(step for step in steps if step.get("name", "").startswith("Run trusted candidate"))["run"]
    workspace = run.index('--bind "$GITHUB_WORKSPACE" "$GITHUB_WORKSPACE"')
    scripts = run.index('--ro-bind "$GITHUB_WORKSPACE/scripts" "$GITHUB_WORKSPACE/scripts"')
    candidate = run.index('--ro-bind "$GITHUB_WORKSPACE/candidate" "$GITHUB_WORKSPACE/candidate"')
    assert workspace < scripts and workspace < candidate  # later mounts override the writable bind


def test_replay_step_derives_the_loader_path_from_the_interpreter_instead_of_inheriting_it():
    import yaml

    doc = yaml.safe_load(Path(".github/workflows/hunter-trusted-orchestrator-replay-validate.yml").read_text())
    steps = [step for job in doc["jobs"].values() for step in job["steps"]]
    run = next(step for step in steps if step.get("name", "").startswith("Run trusted candidate"))["run"]
    assert "${LD_LIBRARY_PATH" not in run
    assert "sys.base_prefix" in run and 'LD_LIBRARY_PATH="$py_lib"' in run


def test_worker_post_started_timeout_budget_with_controlled_clock(monkeypatch):
    """Startup time is not charged to execution; a stalled child times out."""
    import importlib.util

    worker_path = REPO_ROOT / "scripts/hunter_trusted_orchestrator_replay_worker.py"
    spec = importlib.util.spec_from_file_location("replay_worker_timeout_test", worker_path)
    assert spec is not None and spec.loader is not None
    worker = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(worker)

    class Clock:
        now = 0.0

        def monotonic(self):
            return self.now

    class Pipe:
        def __init__(self, clock, finish_delay):
            self.clock = clock
            self.finish_delay = finish_delay
            self.events = [
                (9.0, {"stage": "started"}),
                (9.0 + finish_delay, {"stage": "done", "measurements": {"ok": True}}),
            ]
            self.available = False

        def poll(self, timeout):
            if not self.events:
                self.clock.now += timeout
                return False
            at, _ = self.events[0]
            if at > self.clock.now + timeout:
                self.clock.now += timeout
                return False
            self.clock.now = at
            self.available = True
            return True

        def recv(self):
            assert self.available
            self.available = False
            return self.events.pop(0)[1]

        def close(self):
            pass

    class Process:
        def start(self):
            pass

        def join(self, timeout):
            pass

        def is_alive(self):
            return False

    class Context:
        def __init__(self, pipe):
            self.pipe = pipe

        def Pipe(self, duplex):
            assert duplex is False
            return self.pipe, PipeEnd()

        def Process(self, **kwargs):
            return Process()

    class PipeEnd:
        def close(self):
            pass

    # This test isolates deadline accounting; scenario A evidence grading is tested separately.
    monkeypatch.setattr(worker, "scenario_a_grade", lambda measurements: measurements)

    for finish_delay, expected in [(59.0, "pass"), (61.0, "fail")]:
        clock = Clock()
        pipe = Pipe(clock, finish_delay)
        monkeypatch.setattr(worker.time, "monotonic", clock.monotonic)
        monkeypatch.setattr(worker.mp, "get_context", lambda method, pipe=pipe: Context(pipe))
        monkeypatch.setattr(worker, "SCENARIO_CHILD_TIMEOUT_SECONDS", 60)
        monkeypatch.setattr(worker, "_recv_before_deadline", lambda conn, deadline: conn.recv())
        result = worker._run_scenario_isolated("A", REPO_ROOT, {})
        assert result["outcome"] == expected
        assert clock.now == (9.0 + finish_delay if expected == "pass" else 69.0)


def test_worker_partial_pipe_frame_cannot_extend_deadline():
    """A readable header with no payload must not block trusted replay forever."""
    import importlib.util
    import multiprocessing.connection
    import os
    import time

    worker_path = REPO_ROOT / "scripts/hunter_trusted_orchestrator_replay_worker.py"
    spec = importlib.util.spec_from_file_location("replay_worker_partial_frame_test", worker_path)
    assert spec is not None and spec.loader is not None
    worker = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(worker)

    read_fd, write_fd = os.pipe()
    conn = multiprocessing.connection.Connection(read_fd, readable=True, writable=False)
    try:
        # A valid 4-byte frame header claiming 64 bytes, followed by only one.
        os.write(write_fd, (64).to_bytes(4, "big", signed=True) + b"x")
        assert conn.poll(0), "the partial frame is already readable"
        start = time.monotonic()
        with pytest.raises(TimeoutError, match="deadline"):
            worker._recv_before_deadline(conn, start + 0.15)
        assert time.monotonic() - start < 1.5
    finally:
        os.close(write_fd)
        conn.close()


def test_outer_supervisor_budget_exceeds_both_worker_windows_and_cleanup(monkeypatch):
    """A slow startup cannot cause the outer supervisor to kill a valid worker."""
    import importlib.util

    worker_path = REPO_ROOT / "scripts/hunter_trusted_orchestrator_replay_worker.py"
    spec = importlib.util.spec_from_file_location("replay_worker_supervisor_budget_test", worker_path)
    assert spec is not None and spec.loader is not None
    worker = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(worker)
    assert replay.WORKER_STARTUP_TIMEOUT_SECONDS == worker.SCENARIO_CHILD_TIMEOUT_SECONDS
    assert replay.WORKER_EXECUTION_TIMEOUT_SECONDS == worker.SCENARIO_CHILD_TIMEOUT_SECONDS
    assert replay.WORKER_TIMEOUT_SECONDS > (
        2 * worker.SCENARIO_CHILD_TIMEOUT_SECONDS + replay.WORKER_CLEANUP_TIMEOUT_SECONDS
    )
    observed = {}

    def fake_run(*args, **kwargs):
        observed["timeout"] = kwargs["timeout"]
        return subprocess.CompletedProcess(args[0], 0, stdout='{"outcome":"pass"}\n', stderr="")

    monkeypatch.setattr(replay.subprocess, "run", fake_run)
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        candidate = root / "candidate"
        candidate.mkdir()
        fixture = root / "fixture.json"
        fixture.write_text("{}", encoding="utf-8")
        replay._run_scenario("A", candidate, fixture, workspace_root=root)
    assert observed["timeout"] == replay.WORKER_TIMEOUT_SECONDS


def test_replay_worker_rejects_pickle_frames_without_executing_reducers(tmp_path):
    """Hostile child pipe bytes cannot execute a pickle reducer in the parent."""
    import importlib.util
    import pickle

    worker_path = REPO_ROOT / "scripts/hunter_trusted_orchestrator_replay_worker.py"
    spec = importlib.util.spec_from_file_location("replay_worker_json_frame_test", worker_path)
    assert spec is not None and spec.loader is not None
    worker = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(worker)

    marker = tmp_path / "pickle_executed"

    class Gadget:
        def __reduce__(self):
            return (marker.write_text, ("unsafe",))

    frame = pickle.dumps(Gadget())
    import pytest

    with pytest.raises((UnicodeError, ValueError)):
        worker._decode_scenario_message(frame)
    assert not marker.exists()

    for invalid in (
        b"[]",
        b'{"stage":"started","extra":1}',
        b'{"stage":"done","measurements":[]}',
        b'{"stage":"failed","error":1,"traceback":"x"}',
    ):
        with pytest.raises(ValueError):
            worker._decode_scenario_message(invalid)
    assert worker._decode_scenario_message(b'{"stage":"started"}') == {"stage": "started"}


# --- Trusted worker hardening: candidate confinement, isolated import path,
# whole-tree digest, and bytecode containment. These guard the trusted
# harness the hosted replay runs from the default branch, so a candidate can
# neither be proved against the base checkout's code nor leave bytecode in
# the tree the digest covers. -----------------------------------------------


def _load_bootstrap_worker():
    import importlib.util

    worker_path = REPO_ROOT / "scripts" / "hunter_trusted_orchestrator_replay_worker.py"
    spec = importlib.util.spec_from_file_location("replay_bootstrap_worker", worker_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_import_path_places_the_candidate_first_and_drops_every_trusted_entry(tmp_path, monkeypatch):
    worker = _load_bootstrap_worker()
    monkeypatch.chdir(tmp_path)
    trusted_scripts = tmp_path / "scripts"
    trusted_scripts.mkdir()
    candidate_root = tmp_path / "candidate"
    (candidate_root / "scripts").mkdir(parents=True)
    other = tmp_path / "site"
    other.mkdir()
    # The trusted repository root (here the process cwd), an explicit trusted
    # root entry, the trusted scripts directory and an empty entry that resolves
    # to the cwd (the trusted root) must all be dropped: any of them would let a
    # package-qualified `import scripts.helper` load base code. The candidate
    # root and its scripts directory are (re)placed first.
    result = worker.isolated_import_path(
        ["", str(trusted_scripts), str(tmp_path), str(other), str(candidate_root / "scripts"), str(candidate_root)],
        candidate_root,
        trusted_scripts,
    )
    assert result == [
        str((candidate_root / "scripts").resolve()),
        str(candidate_root.resolve()),
        str(other),
    ]


def _worker_in_synthetic_trusted_checkout(tmp_path):
    """A copy of the trusted worker inside its own trusted checkout.

    Copying it makes ``TRUSTED_SCRIPTS_DIR`` (and its parent root) the synthetic
    checkout, exactly as the hosted job runs the real one from the default
    branch, so the subprocess's cwd-as-trusted-root behavior is exercised for real.
    """
    trusted_root = tmp_path / "trusted"
    (trusted_root / "scripts").mkdir(parents=True)
    shutil.copy(
        REPO_ROOT / "scripts" / "hunter_trusted_orchestrator_replay_worker.py",
        trusted_root / "scripts" / "hunter_trusted_orchestrator_replay_worker.py",
    )
    return trusted_root


def _run_candidate_import(trusted_root, candidate_root, module_name="hunter_review_orchestrator"):
    """Import a candidate module through the real worker from a trusted checkout.

    Run as a fresh subprocess with cwd = the trusted root, so ``sys.path`` carries
    the empty entry that resolves to the trusted repository root -- the exact
    condition under which a package-qualified candidate import could reach base
    code. Returns the completed subprocess.
    """
    worker_path = trusted_root / "scripts" / "hunter_trusted_orchestrator_replay_worker.py"
    script = (
        "import importlib.util\n"
        "from pathlib import Path\n"
        f"spec = importlib.util.spec_from_file_location('w', {str(worker_path)!r})\n"
        "assert spec is not None and spec.loader is not None\n"
        "w = importlib.util.module_from_spec(spec)\n"
        "spec.loader.exec_module(w)\n"
        f"mod = w._import_candidate(Path({str(candidate_root)!r}), {module_name!r})\n"
        "print('SOURCE=' + str(getattr(mod, 'SOURCE', '')))\n"
    )
    return subprocess.run([sys.executable, "-c", script], cwd=str(trusted_root), capture_output=True, text=True)


def test_package_qualified_candidate_import_resolves_to_candidate_not_the_trusted_base(tmp_path):
    trusted_root = _worker_in_synthetic_trusted_checkout(tmp_path)
    (trusted_root / "scripts" / "helper.py").write_text('SOURCE = "trusted"\n', encoding="utf-8")
    candidate = tmp_path / "candidate"
    (candidate / "scripts").mkdir(parents=True)
    (candidate / "scripts" / "helper.py").write_text('SOURCE = "candidate"\n', encoding="utf-8")
    (candidate / "scripts" / "hunter_review_orchestrator.py").write_text(
        "import scripts.helper\n\nSOURCE = scripts.helper.SOURCE\n", encoding="utf-8"
    )
    result = _run_candidate_import(trusted_root, candidate)
    assert result.returncode == 0, result.stderr
    assert "SOURCE=candidate" in result.stdout, result.stdout


def test_missing_candidate_helper_fails_closed_instead_of_importing_the_trusted_base(tmp_path):
    trusted_root = _worker_in_synthetic_trusted_checkout(tmp_path)
    (trusted_root / "scripts" / "helper.py").write_text('SOURCE = "trusted"\n', encoding="utf-8")
    candidate = tmp_path / "candidate"
    (candidate / "scripts").mkdir(parents=True)
    # The candidate imports a package-qualified helper it does not ship, while the
    # trusted base does ship one. Removing the trusted root must make this an
    # ImportError, never a silent read of the base checkout's helper.
    (candidate / "scripts" / "hunter_review_orchestrator.py").write_text(
        "import scripts.helper\n\nSOURCE = scripts.helper.SOURCE\n", encoding="utf-8"
    )
    result = _run_candidate_import(trusted_root, candidate)
    assert result.returncode != 0
    assert "ModuleNotFoundError" in result.stderr or "ImportError" in result.stderr


def test_bare_candidate_import_prefers_the_candidate_over_the_trusted_base(tmp_path):
    trusted_root = _worker_in_synthetic_trusted_checkout(tmp_path)
    (trusted_root / "scripts" / "hunter_review_orchestrator.py").write_text('SOURCE = "trusted"\n', encoding="utf-8")
    candidate = tmp_path / "candidate"
    (candidate / "scripts").mkdir(parents=True)
    (candidate / "scripts" / "hunter_review_orchestrator.py").write_text('SOURCE = "candidate"\n', encoding="utf-8")
    result = _run_candidate_import(trusted_root, candidate)
    assert result.returncode == 0, result.stderr
    assert "SOURCE=candidate" in result.stdout, result.stdout


def test_main_fails_closed_when_the_candidate_tree_mutates_during_execution(tmp_path, monkeypatch, capsys):
    worker = _load_bootstrap_worker()
    candidate = tmp_path / "candidate"
    (candidate / "scripts").mkdir(parents=True)
    (candidate / "scripts" / "hunter_review_orchestrator.py").write_text("X = 1\n", encoding="utf-8")
    (tmp_path / "fixture.json").write_text("{}", encoding="utf-8")
    pristine = worker.candidate_module_digest(candidate, "A")

    def _mutating_run(_scenario_id, candidate_root, _fixture):
        # A candidate entry module that imports a helper it writes mid-scenario:
        # the receipt would otherwise carry the pristine digest for bytes it never ran.
        (candidate_root / "scripts" / "hunter_injected.py").write_text("Y = 2\n", encoding="utf-8")
        return {"outcome": "pass", "measurements": {}}

    monkeypatch.setattr(worker, "_run_scenario_isolated", _mutating_run)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "worker",
            "--workspace-root",
            str(tmp_path),
            "--candidate-root",
            "candidate",
            "--scenario",
            "A",
            "--fixture",
            "fixture.json",
        ],
    )
    assert worker.main() == 0
    payload = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert payload["outcome"] == "fail"
    assert "mutated" in payload["error"]
    assert payload["candidate_module_digest"] == pristine


def test_main_reports_the_pristine_digest_when_the_candidate_tree_is_unchanged(tmp_path, monkeypatch, capsys):
    worker = _load_bootstrap_worker()
    candidate = tmp_path / "candidate"
    (candidate / "scripts").mkdir(parents=True)
    (candidate / "scripts" / "hunter_review_orchestrator.py").write_text("X = 1\n", encoding="utf-8")
    (tmp_path / "fixture.json").write_text("{}", encoding="utf-8")
    pristine = worker.candidate_module_digest(candidate, "A")
    monkeypatch.setattr(worker, "_run_scenario_isolated", lambda *_a: {"outcome": "pass", "measurements": {}})
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "worker",
            "--workspace-root",
            str(tmp_path),
            "--candidate-root",
            "candidate",
            "--scenario",
            "A",
            "--fixture",
            "fixture.json",
        ],
    )
    assert worker.main() == 0
    payload = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert payload["outcome"] == "pass"
    assert payload["candidate_module_digest"] == pristine


def _option_b_repository(tmp_path: Path) -> tuple[Path, Path, str]:
    base = tmp_path / "base"
    base.mkdir()

    def git(*args: str) -> str:
        return subprocess.check_output(("git", "-C", str(base), *args), text=True).strip()

    git("init", "-q")
    git("config", "user.name", "Fixture")
    git("config", "user.email", "fixture@example.com")
    git("config", "commit.gpgsign", "false")
    files = {
        "scripts/hunter_review_orchestrator.py": "from hunter.task_scope import TaskScopeContract\n",
        "src/hunter/task_scope.py": "class TaskScopeContract: pass\n",
        "src/hunter/product.py": "VALUE = 1\n",
        "docs/DEFECT_REGISTRY.json": json.dumps(
            {
                "families": [
                    {"id": "DFF-040", "applicability": {"changed_paths": ["scripts/hunter_review_orchestrator.py"]}}
                ]
            }
        ),
        "docs/CODE_WRITE_POLICY.json": json.dumps(
            {"connector_write_ingress": {"root_of_trust_paths": ["scripts/hunter_review_orchestrator.py"]}}
        ),
    }
    for name, body in files.items():
        p = base / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(body)
    git("add", ".")
    git("commit", "-qm", "base")
    sha = git("rev-parse", "HEAD")
    candidate = tmp_path / "candidate"
    subprocess.run(("git", "clone", "-q", str(base), str(candidate)), check=True)
    subprocess.run(("git", "-C", str(candidate), "config", "user.name", "Fixture"), check=True)
    subprocess.run(("git", "-C", str(candidate), "config", "user.email", "fixture@example.com"), check=True)
    subprocess.run(("git", "-C", str(candidate), "config", "commit.gpgsign", "false"), check=True)
    return base, candidate, sha


@pytest.mark.parametrize(
    "path,expected",
    [
        ("src/hunter/product.py", False),
        ("src/hunter/task_scope.py", True),
        ("scripts/new_helper.py", True),
        ("src/hunter/unmapped.py", True),
    ],
)
def test_option_b_exact_closure_and_unknown(tmp_path: Path, path: str, expected: bool):
    base, candidate, sha = _option_b_repository(tmp_path)
    p = candidate / path
    p.write_text("VALUE = 2\n")
    subprocess.run(("git", "-C", str(candidate), "add", "."), check=True)
    subprocess.run(("git", "-C", str(candidate), "commit", "-qm", "change"), check=True)
    head = subprocess.check_output(("git", "-C", str(candidate), "rev-parse", "HEAD"), text=True).strip()
    assert replay.replay_scope_required(base, candidate, sha, head) is expected
    assert replay.replay_scope_required(base, candidate, sha, head, on_demand=True)
    assert replay.replay_scope_required(base, candidate, sha, "invalid")


@pytest.mark.parametrize(
    "case,expected",
    [
        ("unrelated", "true"),
        ("tampered-workflow", "false"),
        ("relevant", "false"),
        ("owner-dispatch", "false"),
        ("foreign-dispatch", None),
        ("foreign-triggering-actor", None),
        ("wrong-dispatch-base", None),
        ("stale-head", None),
        ("stale-base", None),
        ("stale-attempt", None),
        ("newer-run", None),
        ("failed-list", None),
    ],
)
def test_option_b_publisher_executes_exact_context(tmp_path: Path, case: str, expected: str | None):
    import base64
    import os

    context = next(s for s in _publish_workflow_doc()["jobs"]["publish-proof"]["steps"] if s.get("id") == "context")
    head, base = "a" * 40, "b" * 40
    repo = "fafa33/Project-Hunter"
    manual = "dispatch" in case or case == "foreign-triggering-actor"
    run = {
        "id": 100,
        "run_number": 10,
        "run_attempt": 2 if case == "stale-attempt" else 1,
        "event": "workflow_dispatch" if manual else "pull_request",
        "path": ".github/workflows/hunter-trusted-orchestrator-replay-validate.yml",
        "head_sha": base if manual and case != "wrong-dispatch-base" else head,
        "display_title": f"Replay PR 42 HEAD {head} BASE {base}",
        "actor": {"login": "foreign" if case == "foreign-dispatch" else "fafa33"},
        "triggering_actor": {"login": "foreign" if case == "foreign-triggering-actor" else "fafa33"},
        "head_branch": "main" if manual else "feature",
        "head_repository": {"full_name": repo},
        "pull_requests": [] if manual else [{"number": 42}],
    }
    unrelated = case in ("unrelated", "tampered-workflow")
    steps = [
        {"name": "Determine exact trusted Replay scope", "conclusion": "success"},
        {"name": "Run trusted candidate orchestrator replay", "conclusion": "skipped" if unrelated else "success"},
        {"name": "Upload replay receipt", "conclusion": "skipped" if unrelated else "success"},
    ]
    doc = {
        "run": run,
        "pr": {
            "state": "open",
            "head": {"sha": "c" * 40 if case == "stale-head" else head},
            "base": {"sha": "c" * 40 if case == "stale-base" else base, "ref": "main", "repo": {"full_name": repo}},
        },
        "jobs": [
            {
                "jobs": [
                    {"name": "Trusted Candidate Orchestrator Replay", "conclusion": "success", "steps": steps},
                    {
                        "name": "Independently Verify Candidate Module Digests",
                        "conclusion": "skipped" if unrelated else "success",
                    },
                ]
            }
        ],
        "base": base,
        "workflow": base64.b64encode(b"trusted workflow").decode(),
        "changed": base64.b64encode(b"different workflow").decode(),
        "case": case,
    }
    payload = tmp_path / "fixture.json"
    payload.write_text(json.dumps(doc))
    gh = tmp_path / "gh"
    gh.write_text("#!" + sys.executable + "\n" + """import os, json, sys
d = json.load(open(os.environ["REPLAY_TEST_FIXTURE"]))
a = sys.argv[1:]
url = a[1]
if '/attempts/' in url:
    print(json.dumps(d['jobs']))
elif '/actions/runs/' in url:
    print(json.dumps(d['run']))
elif '/pulls/' in url:
    print(json.dumps(d['pr']))
elif '/commits/main' in url:
    print(d['base'])
elif '/contents/' in url:
    print(d['changed'] if d['case'] == 'tampered-workflow' and not url.endswith(d['base']) else d['workflow'])
elif '/actions/workflows/' in url:
    event = next(x.split('=',1)[1] for x in a if x.startswith('event='))
    if d['case'] == 'failed-list' and event == 'pull_request':
        sys.exit(1)
    if d['run']['event'] == event:
        print(json.dumps(d['run']))
        if d['case'] == 'newer-run':
            print(json.dumps(dict(d['run'], id=101, run_number=11, display_title='unexpected newer title')))
else:
    sys.exit(3)
""")
    gh.chmod(0o755)
    output = tmp_path / "output"
    env = dict(
        os.environ,
        PATH=f"{tmp_path}:{os.environ['PATH']}",
        GH_REPO=repo,
        RUN_ID="100",
        EVENT_ATTEMPT="1",
        GITHUB_OUTPUT=str(output),
        REPLAY_TEST_FIXTURE=str(payload),
    )
    res = subprocess.run(("bash", "-c", context["run"]), cwd=tmp_path, env=env, text=True, capture_output=True)
    if expected is None:
        assert res.returncode != 0, (case, res.stdout, res.stderr)
        assert not output.exists()
    else:
        assert res.returncode == 0, (case, res.stdout, res.stderr)
        data = dict(line.split("=", 1) for line in output.read_text().splitlines())
        assert data["skip"] == expected
        assert data["head_sha"] == head and data["base_sha"] == base
        assert data["workflow_sha"] == (base if manual else head)


def test_option_b_skip_cannot_publish_or_execute_replay():
    import yaml

    doc = yaml.safe_load((REPO_ROOT / ".github/workflows/hunter-trusted-orchestrator-replay-validate.yml").read_text())
    jobs = doc["jobs"]
    steps = jobs["validate-replay"]["steps"]
    scope = next(i for i, step in enumerate(steps) if step.get("id") == "scope")
    for name in (
        "Provision and verify trusted network namespace",
        "Run trusted candidate orchestrator replay",
        "Upload replay receipt",
    ):
        i = next(i for i, step in enumerate(steps) if step["name"] == name)
        assert scope < i and steps[i]["if"] == "steps.scope.outputs.required != 'false'"
    assert "outputs.required != 'false'" in jobs["verify-candidate-digest"]["if"]
    for step in _publish_workflow_doc()["jobs"]["publish-proof"]["steps"][1:]:
        assert "steps.context.outputs.skip != 'true'" in step["if"]


@pytest.mark.parametrize("change", ["rename", "mode"])
def test_option_b_scope_fails_closed_on_rename_and_mode_change(tmp_path: Path, change: str):
    base, candidate, sha = _option_b_repository(tmp_path)
    old = candidate / "src/hunter/product.py"
    if change == "rename":
        old.rename(candidate / "src/hunter/renamed.py")
        subprocess.run(("git", "-C", str(candidate), "add", "-A"), check=True)
    else:
        subprocess.run(("git", "-C", str(candidate), "update-index", "--chmod=+x", str(old)), check=True)
        old.chmod(0o755)
    subprocess.run(("git", "-C", str(candidate), "commit", "-qm", change), check=True)
    head = subprocess.check_output(("git", "-C", str(candidate), "rev-parse", "HEAD"), text=True).strip()
    assert replay.replay_scope_required(base, candidate, sha, head)


def test_option_b_first_upgrade_with_old_base_scope_missing_runs_full(tmp_path: Path):
    import os

    import yaml

    base, _, sha = _option_b_repository(tmp_path)
    # Recreate the predecessor's actual CLI command surface by removing only
    # the new scope subparser. No historical commit or network is required.
    previous = (REPO_ROOT / "scripts/hunter_trusted_orchestrator_replay.py").read_text()
    start = previous.index('    scope = sub.add_parser("scope")')
    end = previous.index('    run = sub.add_parser("run")', start)
    (base / "scripts/hunter_trusted_orchestrator_replay.py").write_text(previous[:start] + previous[end:])
    shutil.copyfile(
        REPO_ROOT / "scripts/hunter_trusted_orchestrator_replay_definition.json",
        base / "scripts/hunter_trusted_orchestrator_replay_definition.json",
    )
    candidate = base / "candidate"
    subprocess.run(("git", "clone", "-q", str(base), str(candidate)), check=True)
    doc = yaml.safe_load((REPO_ROOT / ".github/workflows/hunter-trusted-orchestrator-replay-validate.yml").read_text())
    step = next(s for s in doc["jobs"]["validate-replay"]["steps"] if s.get("id") == "scope")
    out = tmp_path / "github-output"
    env = dict(os.environ, EVENT="pull_request", BASE_SHA=sha, CANDIDATE_SHA=sha, GITHUB_OUTPUT=str(out))
    result = subprocess.run(("bash", "-c", step["run"]), cwd=base, env=env, text=True, capture_output=True)
    assert result.returncode == 0, result.stderr
    assert out.read_text() == "required=true\n"
    assert "invalid choice" in result.stderr


def test_option_b_scope_refuses_dirty_base_or_candidate(tmp_path: Path):
    base, candidate, sha = _option_b_repository(tmp_path)
    product = candidate / "src/hunter/product.py"
    product.write_text("VALUE = 2\n")
    subprocess.run(("git", "-C", str(candidate), "add", "."), check=True)
    subprocess.run(("git", "-C", str(candidate), "commit", "-qm", "change"), check=True)
    head = subprocess.check_output(("git", "-C", str(candidate), "rev-parse", "HEAD"), text=True).strip()
    assert not replay.replay_scope_required(base, candidate, sha, head)
    product.write_text("VALUE = 3\n")
    assert replay.replay_scope_required(base, candidate, sha, head)
    product.write_text("VALUE = 2\n")
    (base / "src/hunter/product.py").write_text("VALUE = 9\n")
    assert replay.replay_scope_required(base, candidate, sha, head)


@pytest.mark.parametrize("case", ["valid", "nonowner", "foreign-trigger", "branch", "head", "base", "malformed"])
def test_option_b_dispatch_entry_authenticates_exact_owner_and_pr(tmp_path: Path, case: str):
    import os

    import yaml

    head, base = "a" * 40, "b" * 40
    doc = yaml.safe_load((REPO_ROOT / ".github/workflows/hunter-trusted-orchestrator-replay-validate.yml").read_text())
    step = next(
        s for s in doc["jobs"]["validate-replay"]["steps"] if s["name"] == "Authenticate owner on-demand authority"
    )
    pr = {
        "state": "open",
        "head": {"sha": "c" * 40 if case == "head" else head},
        "base": {
            "sha": "c" * 40 if case == "base" else base,
            "ref": "main",
            "repo": {"full_name": "fafa33/Project-Hunter"},
        },
    }
    gh = tmp_path / "gh"
    gh.write_text("#!/bin/sh\nprintf '%s' '" + json.dumps(pr) + "'\n")
    gh.chmod(0o755)
    env = dict(
        os.environ,
        PATH=f"{tmp_path}:{os.environ['PATH']}",
        GH_REPO="fafa33/Project-Hunter",
        OWNER="fafa33",
        ACTOR="foreign" if case == "nonowner" else "fafa33",
        TRIGGERING_ACTOR="foreign" if case == "foreign-trigger" else "fafa33",
        RUN_REF="refs/heads/feature" if case == "branch" else "refs/heads/main",
        RUN_SHA=base,
        PR_NUMBER="42",
        CANDIDATE_SHA="--help" if case == "malformed" else head,
        BASE_SHA=base,
    )
    res = subprocess.run(("bash", "-c", step["run"]), cwd=tmp_path, env=env, text=True, capture_output=True)
    assert (res.returncode == 0) is (case == "valid"), res.stderr


def test_option_b_git_sinks_bind_observed_checkout_revisions(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    base, candidate, sha = _option_b_repository(tmp_path)
    (candidate / "src/hunter/product.py").write_text("VALUE = 2\n")
    subprocess.run(("git", "-C", str(candidate), "add", "."), check=True)
    subprocess.run(("git", "-C", str(candidate), "commit", "-qm", "change"), check=True)
    head = subprocess.check_output(("git", "-C", str(candidate), "rev-parse", "HEAD"), text=True).strip()

    class CallerSHA(str):
        """Mark the CLI-origin object without changing its string value."""

    supplied_base, supplied_head = CallerSHA(sha), CallerSHA(head)
    original = subprocess.check_output
    calls = []

    def observe(argv, *args, **kwargs):
        if tuple(argv[:2]) in (("git", "merge-base"), ("git", "diff")):
            calls.append(tuple(argv))
        return original(argv, *args, **kwargs)

    monkeypatch.setattr(replay.subprocess, "check_output", observe)
    assert not replay.replay_scope_required(base, candidate, supplied_base, supplied_head)
    assert [a[1] for a in calls] == ["merge-base", "diff"]
    for args in calls:
        end = args.index("--end-of-options")
        assert args[end + 1 : end + 3] == (sha, head)
        assert all(type(value) is str for value in args[end + 1 : end + 3])


def test_option_b_git_sinks_refuse_malformed_cli_before_subprocess(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    base, candidate, sha = _option_b_repository(tmp_path)
    output = tmp_path / "injected"

    def unexpected(*args, **kwargs):
        pytest.fail("malformed CLI revision reached a Git subprocess")

    monkeypatch.setattr(replay.subprocess, "check_output", unexpected)
    for malformed in ("--output=" + str(output), "HEAD", sha + "^", sha + "\n", "a" * 39, "A" * 40):
        assert replay.replay_scope_required(base, candidate, malformed, sha)
        assert replay.replay_scope_required(base, candidate, sha, malformed)
    assert replay.replay_scope_required(base, candidate, sha, sha, on_demand=True)
    assert not output.exists()
