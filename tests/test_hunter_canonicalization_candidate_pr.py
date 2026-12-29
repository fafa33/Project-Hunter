from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import hunter_ci_impact as impact
import pytest
from canonicalization_test_support import (
    BASE,
    DISPOSITIONS,
    HEAD,
    REGISTRY,
    ReadOnlyRun,
    _git,
    _observation,
    candidate_pr,
)


@pytest.fixture
def origin_repo(tmp_path: Path, request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A bare local repo seeded with the real registry, used as the git remote."""

    # This fixture is a local replica of the canonical repository. Its
    # filesystem remotes intentionally cannot identify a GitHub owner.
    # Supply the independently fixed fixture repository identity to nested
    # real guards, never derive the owner claim from candidate policy.
    monkeypatch.setenv("GITHUB_REPOSITORY", "fafa33/Project-Hunter")
    origin = tmp_path / "origin.git"
    seed = tmp_path / "seed"
    seed.mkdir()
    origin.mkdir()
    _git(["init", "-q", "--bare", "-b", "main"], cwd=origin)
    _git(["init", "-q", "-b", "main"], cwd=seed)
    _git(["config", "user.email", "fixture@example.invalid"], cwd=seed)
    _git(["config", "user.name", "Fixture"], cwd=seed)
    # Use the actual tracked candidate surface, including policy and test fixtures.
    # A hand-maintained subset cannot represent evolving preventive dependencies.
    tracked = subprocess.check_output(["git", "ls-files", "-z"]).decode().split("\0")
    for relative in filter(None, tracked):
        source = Path(relative)
        if not source.is_file():
            continue
        target = seed / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)
    _git(["add", "."], cwd=seed)
    _git(["commit", "-q", "-m", "seed"], cwd=seed)
    _git(["remote", "add", "origin", str(origin)], cwd=seed)
    _git(["push", "-q", "origin", "main"], cwd=seed)
    return origin


def _generation(origin_repo: Path) -> str:
    import subprocess

    sha = subprocess.run(
        ["git", "rev-parse", "main"], cwd=origin_repo, check=True, capture_output=True, text=True
    ).stdout.strip()
    return candidate_pr.ACTIVE_BRANCH_PREFIX + sha[:16]


def _read_plan(origin_repo, seed, pr, observations, recorder):
    return json.loads(
        candidate_pr.propose(
            pr=pr,
            head=HEAD,
            base=BASE,
            observations=observations,
            repo=str(origin_repo),
            repo_root=seed,
            run=recorder,
            read_only=True,
        )
    )


def _assert_reader_only(recorder):
    assert recorder.pr_create_calls == 0
    assert not any(
        "push" in c or ("commit" in c and "git" in c) or c[:3] == ["gh", "pr", "create"] for c in recorder.calls
    )


def _fixture_publish_prior(seed, plan, observations):
    """Set up a previously published isolated fixture ref, not a production Writer."""
    import hashlib

    branch = plan["branch"]
    _git(["checkout", "-B", branch, plan["planning_base"]], cwd=seed)
    registry = seed / candidate_pr.REGISTRY_RELATIVE_PATH
    dispositions = seed / candidate_pr.DISPOSITIONS_RELATIVE_PATH
    materialized = candidate_pr.compute_plan(
        pr=plan["source_pr"],
        head=HEAD,
        base=BASE,
        observations=observations,
        origin_registry_bytes=registry.read_bytes(),
    )
    captured, _ = candidate_pr.capture_reviewer_findings(
        observations=observations, origin_bytes=dispositions.read_bytes()
    )
    assert hashlib.sha256(materialized.registry_bytes).hexdigest() == plan["planned_registry_sha256"]
    assert hashlib.sha256(captured).hexdigest() == plan["planned_dispositions_sha256"]
    registry.write_bytes(materialized.registry_bytes)
    dispositions.write_bytes(captured)
    _git(["add", candidate_pr.REGISTRY_RELATIVE_PATH, candidate_pr.DISPOSITIONS_RELATIVE_PATH], cwd=seed)
    _git(["commit", "-m", "fixture prior approved candidate"], cwd=seed)
    _git(["push", "origin", branch], cwd=seed)


def _signed_writer_review_fixture(tmp_path, monkeypatch, document):
    import hashlib
    from types import SimpleNamespace

    plan = {"main": "d" * 40}
    for path, key in (
        (candidate_pr.REGISTRY_RELATIVE_PATH, "planned_registry_sha256"),
        (candidate_pr.DISPOSITIONS_RELATIVE_PATH, "planned_dispositions_sha256"),
    ):
        target = tmp_path / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"{}")
        plan[key] = hashlib.sha256(target.read_bytes()).hexdigest()
    request = tmp_path / candidate_pr.pre_ready.REVIEW_RELATIVE_PATH
    request.parent.mkdir(parents=True, exist_ok=True)
    request.write_text(json.dumps(document))
    monkeypatch.setattr(
        candidate_pr.pre_ready,
        "local_changes",
        lambda *a, **k: [SimpleNamespace(affected_paths=lambda: [candidate_pr.REGISTRY_RELATIVE_PATH])],
    )
    monkeypatch.setattr(candidate_pr.pre_ready, "load_families", lambda *a: ((), ""))

    def run(command):
        assert "verify-commit" in command
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    return plan, "e" * 40, run


def test_compute_plan_is_pure_and_deterministic() -> None:
    registry_bytes = REGISTRY.read_bytes()
    observations = [_observation(101)]

    first = candidate_pr.compute_plan(
        pr=101, head=HEAD, base=BASE, observations=observations, origin_registry_bytes=registry_bytes
    )
    second = candidate_pr.compute_plan(
        pr=101, head=HEAD, base=BASE, observations=observations, origin_registry_bytes=registry_bytes
    )

    assert first.changed is True
    assert first == second


def test_compute_plan_noop_for_non_confirmed_observation() -> None:
    registry_bytes = REGISTRY.read_bytes()
    observations = [_observation(102, classification="false_positive")]

    plan = candidate_pr.compute_plan(
        pr=102, head=HEAD, base=BASE, observations=observations, origin_registry_bytes=registry_bytes
    )

    assert plan.changed is False
    assert plan.registry_bytes == registry_bytes


def test_propose_noop_makes_no_git_write_or_pr_calls(origin_repo: Path, tmp_path: Path) -> None:
    recorder = ReadOnlyRun()
    plan = _read_plan(
        origin_repo, tmp_path / "seed", 201, [_observation(201, classification="false_positive")], recorder
    )
    assert plan["state"] == "NO-OP"
    _assert_reader_only(recorder)


def test_open_source_pr_defers_without_any_git_or_pr_write(origin_repo: Path, tmp_path: Path) -> None:
    recorder = ReadOnlyRun(source_merged=False)
    plan = _read_plan(origin_repo, tmp_path / "seed", 568, [_observation(568)], recorder)
    assert plan["state"] == "DEFERRED"
    _assert_reader_only(recorder)


def test_propose_opens_draft_pr_for_confirmed_finding(origin_repo: Path, tmp_path: Path, monkeypatch) -> None:
    """Historical selector: the only publication path is the approved handoff."""
    from contextlib import nullcontext

    recorder = ReadOnlyRun()
    plan = _read_plan(origin_repo, tmp_path / "seed", 301, [_observation(301)], recorder)
    assert plan["state"] == "PENDING_DELTA"
    _assert_reader_only(recorder)
    signed = "c" * 40
    state = {"pr": None, "ref": None}
    calls = []
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.setattr(candidate_pr, "_handoff_lock", lambda *a, **k: nullcontext(tmp_path))
    monkeypatch.setattr(candidate_pr, "_consume_locked", lambda *a, **k: {"action": "PREPARE_DELTA", "plan": plan})

    def verify(root, actual, expected, **kwargs):
        assert actual == plan and expected == signed and not kwargs["orphan"]
        calls.append(["verified-signed-head"])

    monkeypatch.setattr(candidate_pr, "_verify_signed_writer", verify)

    def refs(root_runner, root, actual, *, expected_branch):
        assert actual == plan and expected_branch == state["ref"]

    monkeypatch.setattr(candidate_pr, "_verify_live_writer_refs", refs)
    monkeypatch.setattr(candidate_pr, "_existing_open_pr_number", lambda *a: state["pr"])

    def run(command):
        command = list(command)
        calls.append(command)
        if "hunter_push.py" in " ".join(command):
            assert command[-2:] == ["origin", f"HEAD:refs/heads/{plan['branch']}"]
            state["ref"] = signed
        if command[:3] == ["gh", "api", "user"]:
            return subprocess.CompletedProcess(command, 0, stdout='{"login":"fafa33"}', stderr="")
        if command[:3] == ["gh", "pr", "create"]:
            state["pr"] = 901
        if command[:3] == ["gh", "pr", "view"]:
            return subprocess.CompletedProcess(
                command,
                0,
                stdout=json.dumps(
                    {
                        "state": "OPEN",
                        "headRefOid": signed,
                        "headRefName": plan["branch"],
                        "baseRefName": "main",
                        "isCrossRepository": False,
                        "headRepositoryOwner": {"login": "fafa33"},
                    }
                ),
                stderr="",
            )
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    result = candidate_pr.complete_approved_handoff(8001, root=tmp_path, expected_head=signed, run=run)
    assert result["publication"] == "PUBLISHED_DRAFT" and result["pr_number"] == 901
    pushes = [c for c in calls if "hunter_push.py" in " ".join(c)]
    assert len(pushes) == 1 and calls[0] == ["verified-signed-head"]
    create = next(c for c in calls if c[:3] == ["gh", "pr", "create"])
    assert create[create.index("--head") + 1] == plan["branch"]
    assert create[create.index("--base") + 1] == "main" and "--draft" in create
    assert all(
        c[:2] != ["git", "push"] and "merge" not in c and not any(a.startswith("--force") for a in c) for c in calls
    )


def test_propose_never_targets_main_for_write_operations(origin_repo: Path, tmp_path: Path) -> None:
    # Former direct Writer entry must fail before even reading or touching Git.
    for mode in ({}, {"read_only": False}):
        recorder = ReadOnlyRun()
        with pytest.raises(candidate_pr.CanonicalizationCandidatePrError, match="authenticated owner handoff"):
            candidate_pr.propose(
                pr=401,
                head=HEAD,
                base=BASE,
                observations=[_observation(401)],
                repo=str(origin_repo),
                repo_root=tmp_path / "seed",
                run=recorder,
                **mode,
            )
        assert not recorder.calls


def test_propose_second_run_with_identical_observations_is_idempotent_noop(origin_repo: Path, tmp_path: Path) -> None:
    seed = tmp_path / "seed"
    observations = [_observation(501)]
    first = _read_plan(origin_repo, seed, 501, observations, ReadOnlyRun())
    assert first["state"] == "PENDING_DELTA"
    _fixture_publish_prior(seed, first, observations)
    recorder = ReadOnlyRun(existing_pr=1)
    recorder.active_branch = first["branch"]
    second = _read_plan(origin_repo, seed, 501, observations, recorder)
    assert second["state"] == "NO-OP" and second["existing_pr"] == 1
    assert second["registry_sha256"] == first["planned_registry_sha256"]
    _assert_reader_only(recorder)


def test_propose_updates_existing_pr_without_creating_duplicate(origin_repo: Path, tmp_path: Path) -> None:
    seed = tmp_path / "seed"
    obs = [_observation(600)]
    first = _read_plan(origin_repo, seed, 600, obs, ReadOnlyRun())
    _fixture_publish_prior(seed, first, obs)
    recorder = ReadOnlyRun(existing_pr=42)
    recorder.active_branch = first["branch"]
    result = _read_plan(
        origin_repo,
        seed,
        601,
        [_observation(601, regression_test="test_compute_plan_noop_for_non_confirmed_observation")],
        recorder,
    )
    assert result["state"] == "PENDING_DELTA" and result["existing_pr"] == 42 and result["branch"] == first["branch"]
    _assert_reader_only(recorder)


def test_propose_accumulates_a_second_finding_onto_an_unmerged_first_candidate(
    origin_repo: Path, tmp_path: Path
) -> None:
    seed = tmp_path / "seed"
    obs = [_observation(701, regression_test="test_compute_plan_is_pure_and_deterministic")]
    first = _read_plan(origin_repo, seed, 701, obs, ReadOnlyRun())
    _fixture_publish_prior(seed, first, obs)
    recorder = ReadOnlyRun(existing_pr=99)
    recorder.active_branch = first["branch"]
    second_obs = [_observation(702, regression_test="test_compute_plan_noop_for_non_confirmed_observation")]
    second = _read_plan(origin_repo, seed, 702, second_obs, recorder)
    assert second["state"] == "PENDING_DELTA" and second["existing_pr"] == 99
    assert second["registry_sha256"] == first["planned_registry_sha256"]
    _fixture_publish_prior(seed, second, second_obs)
    branch_registry = subprocess.check_output(
        ["git", "show", f"{first['branch']}:docs/DEFECT_REGISTRY.json"], cwd=origin_repo, text=True
    )
    assert "test_compute_plan_is_pure_and_deterministic" in branch_registry
    assert "test_compute_plan_noop_for_non_confirmed_observation" in branch_registry
    _assert_reader_only(recorder)


def test_propose_rebuilds_fresh_once_dedicated_branch_is_stale(origin_repo: Path, tmp_path: Path) -> None:
    seed = tmp_path / "seed"
    obs = [_observation(801)]
    first = _read_plan(origin_repo, seed, 801, obs, ReadOnlyRun())
    _fixture_publish_prior(seed, first, obs)
    _git(["checkout", "main"], cwd=seed)
    _git(["merge", "--ff-only", first["branch"]], cwd=seed)
    _git(["push", "origin", "main"], cwd=seed)
    merged_tip = subprocess.check_output(["git", "rev-parse", first["branch"]], cwd=seed, text=True).strip()

    class MergedSourceRun(ReadOnlyRun):
        def _fake_gh(self, command):
            if command[:3] == ["gh", "pr", "list"] and "merged" in command and first["branch"] in command:
                return subprocess.CompletedProcess(command, 0, stdout=merged_tip + "\n", stderr="")
            return super()._fake_gh(command)

    recorder = MergedSourceRun()
    second = _read_plan(
        origin_repo,
        seed,
        802,
        [_observation(802, regression_test="test_compute_plan_noop_for_non_confirmed_observation")],
        recorder,
    )
    assert second["state"] == "PENDING_DELTA" and second["planning_base"] == second["main"]
    assert second["branch"] != first["branch"]
    _assert_reader_only(recorder)


def test_propose_records_canonicalized_commits_under_the_bound_writer_identity(
    origin_repo: Path, tmp_path: Path, monkeypatch
) -> None:
    """The canonical Writer now refuses hostile provenance rather than minting a second commit."""
    import hunter_writer_provenance as provenance

    seed = tmp_path / "seed"
    binding, error = provenance.load_binding(seed / "docs/CODE_WRITE_POLICY.json")
    assert binding is not None, error
    writer = binding.identity_for("fafa33")
    assert writer is not None
    good = provenance.CommitProvenance(
        HEAD, writer.canonical_name, writer.canonical_email, writer.canonical_name, writer.canonical_email
    )
    assert provenance.evaluate_commit(binding, good).ok
    for corrupted in (
        provenance.CommitProvenance(
            HEAD,
            "GIT Hostile Author",
            "git-hostile-author@example.invalid",
            writer.canonical_name,
            writer.canonical_email,
        ),
        provenance.CommitProvenance(
            HEAD,
            writer.canonical_name,
            writer.canonical_email,
            "GIT Hostile Committer",
            "git-hostile-committer@example.invalid",
        ),
    ):
        verdict = provenance.evaluate_commit(binding, corrupted)
        assert not verdict.ok and "authorization-bound writer identity" in verdict.reason
    for name in ("GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL", "EMAIL"):
        monkeypatch.setenv(name, "hostile@example.invalid")
    recorder = ReadOnlyRun()
    with pytest.raises(candidate_pr.CanonicalizationCandidatePrError, match="authenticated owner handoff"):
        candidate_pr.propose(
            pr=811,
            head=HEAD,
            base=BASE,
            observations=[_observation(811)],
            repo=str(origin_repo),
            repo_root=seed,
            run=recorder,
        )
    assert not recorder.calls


def test_candidate_preventive_failure_diagnostic_is_bounded_and_attributed(tmp_path: Path) -> None:
    """The retired nested writer no longer reformats DPM's authoritative diagnostic."""
    report = tmp_path / "report.xml"
    report.write_text(
        '<testsuite tests="3" failures="2" skipped="1">'
        '<testcase classname="tests.test_contract" name="test_pending"><skipped/></testcase>'
        '<testcase classname="tests.test_contract" name="test_real"><failure message="untrusted raw detail">'
        "tests/test_contract.py:51: AssertionError</failure></testcase>"
        '<testcase classname="tests.test_contract" name="test_foreign"><failure>'
        "../foreign.py:19: AssertionError</failure></testcase></testsuite>"
    )
    outcomes = impact._junit_counts(report, "tests/test_contract.py")["outcomes"]
    rows = {row["name"]: row for row in outcomes}
    assert rows["test_real"]["status"] == "failed" and rows["test_real"]["failure_line"] == 51
    assert rows["test_pending"]["status"] == "skipped" and "failure_line" not in rows["test_pending"]
    assert rows["test_foreign"]["status"] == "failed" and "failure_line" not in rows["test_foreign"]
    wire = json.dumps(outcomes)
    assert len(wire) < 400 and all(value not in wire for value in ("untrusted", "raw detail", "../foreign.py"))


def test_propose_reconciles_an_orphaned_branch_left_by_a_failed_pr_create(origin_repo: Path, tmp_path: Path) -> None:
    seed = tmp_path / "seed"
    observations = [_observation(901)]
    first = _read_plan(origin_repo, seed, 901, observations, ReadOnlyRun())
    _fixture_publish_prior(seed, first, observations)
    recovery = ReadOnlyRun()
    result = _read_plan(origin_repo, seed, 901, observations, recovery)
    assert result["state"] == "PENDING_ORPHAN" and result["previous_sha"]
    assert result["registry_sha256"] == first["planned_registry_sha256"]
    _assert_reader_only(recovery)


def test_github_review_finding_is_durably_captured_even_before_classification(
    origin_repo: Path, tmp_path: Path
) -> None:
    observation = {
        "source": "github-review",
        "provider": "github-review",
        "event_id": "review-comment-4114624029",
        "source_pr": 530,
        "reviewed_head_sha": HEAD,
        "reviewed_base_sha": BASE,
        "source_event_head_sha": "c" * 40,
        "reviewer": "chatgpt-codex-connector[bot]",
        "path": "scripts/x.py",
        "line": 9,
        "message": "validated reviewer finding",
        "availability": "available",
        "classification": None,
        "invariant": None,
        "affected_paths": [],
        "fix_reference": None,
        "regression_evidence": [],
        "claimed_family_id": None,
    }
    message = candidate_pr.propose(
        pr=530,
        head=HEAD,
        base=BASE,
        observations=[observation],
        repo=str(origin_repo),
        repo_root=tmp_path / "seed",
        read_only=True,
        run=ReadOnlyRun(existing_pr=None),
    )
    assert json.loads(message)["state"] == "PENDING_ADJUDICATION"
    assert json.loads(message)["raw_disposition_delta"]
    # Unclassified lifecycle evidence is retained by the workflow artifact; it
    # must not create repository work merely to persist raw evidence.
    branch = subprocess.run(
        ["git", "ls-remote", "--heads", str(origin_repo), _generation(origin_repo)],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    assert branch == ""


def test_duplicate_github_review_capture_is_idempotent(origin_repo: Path, tmp_path: Path) -> None:
    observation = {
        "source": "github-review",
        "provider": "github-review",
        "event_id": "review-comment-99",
        "source_pr": 530,
        "reviewed_head_sha": HEAD,
        "reviewed_base_sha": BASE,
        "source_event_head_sha": HEAD,
        "reviewer": "chatgpt-codex-connector[bot]",
        "path": "x.py",
        "line": 1,
        "message": "finding",
        "availability": "available",
        "classification": None,
        "invariant": None,
        "affected_paths": [],
        "fix_reference": None,
        "regression_evidence": [],
        "claimed_family_id": None,
    }
    first = candidate_pr.propose(
        pr=530,
        head=HEAD,
        base=BASE,
        observations=[observation],
        repo=str(origin_repo),
        repo_root=tmp_path / "seed",
        read_only=True,
        run=ReadOnlyRun(),
    )
    assert json.loads(first)["state"] == "PENDING_ADJUDICATION"
    second = candidate_pr.propose(
        pr=530,
        head=HEAD,
        base=BASE,
        observations=[observation],
        repo=str(origin_repo),
        repo_root=tmp_path / "seed",
        read_only=True,
        run=ReadOnlyRun(existing_pr=1),
    )
    assert json.loads(second) == json.loads(first)


def _github_review_observation(
    *,
    event_id: str = "review-comment-1001",
    source_pr: int = 530,
    message: str = "deleted comment's substantive finding text",
    path: str | None = "scripts/x.py",
    line: int | None = 9,
    reviewed_head_sha: str = HEAD,
) -> dict[str, object]:
    return {
        "source": "github-review",
        "provider": "github-review",
        "event_id": event_id,
        "source_pr": source_pr,
        "reviewed_head_sha": reviewed_head_sha,
        "reviewed_base_sha": BASE,
        "source_event_head_sha": "c" * 40,
        "reviewer": "chatgpt-codex-connector[bot]",
        "path": path,
        "line": line,
        "message": message,
        "availability": "available",
        "classification": None,
        "invariant": None,
        "affected_paths": [],
        "fix_reference": None,
        "regression_evidence": [],
        "claimed_family_id": None,
    }


def test_capture_reviewer_findings_persists_message_path_and_line_for_deleted_finding() -> None:
    """Codex P1-B (PR #530), invariants 1 and 2: the durable RFD record must
    carry the finding's own substantive content, not just provenance, so it
    stays useful after the source GitHub comment is deleted and the 90-day
    transient lifecycle artifact has expired."""
    observation = _github_review_observation(
        message="the deleted comment's actual finding text", path="scripts/example.py", line=42
    )
    rendered, added = candidate_pr.capture_reviewer_findings(
        observations=[observation], origin_bytes=DISPOSITIONS.read_bytes()
    )
    assert added == ("RFD-AUTO-530-review-comment-1001",)
    document = json.loads(rendered)
    entry = next(item for item in document["findings"] if item["id"] == "RFD-AUTO-530-review-comment-1001")
    assert entry["finding_evidence"] == {
        "message": "the deleted comment's actual finding text",
        "path": "scripts/example.py",
        "line": 42,
    }
    # Provenance identity (already captured before this fix) must still be present.
    assert entry["source_provenance"]["reviewer"] == "chatgpt-codex-connector[bot]"
    assert entry["source_provenance"]["pr_number"] == 530
    assert "c" * 40 in entry["source_provenance"]["reference"]


def test_capture_reviewer_findings_ignores_top_level_review_wrappers() -> None:
    """A top-level overview, including Codex's generic wrapper, is not a finding."""
    observations = [
        _github_review_observation(
            event_id="review-2002", message="Codex generic review wrapper", path=None, line=None
        ),
        _github_review_observation(event_id="review-2003", message="Copilot review overview", path=None, line=None),
    ]
    rendered, added = candidate_pr.capture_reviewer_findings(
        observations=observations, origin_bytes=DISPOSITIONS.read_bytes()
    )
    assert added == ()
    assert json.loads(rendered) == json.loads(DISPOSITIONS.read_bytes())


def test_capture_reviewer_findings_replay_is_idempotent_and_does_not_mutate_identity() -> None:
    """Codex P1-B (PR #530), invariant 3: replaying the same provider event
    must not create a duplicate RFD record or mutate its identity/content,
    even if the caller's HEAD/base later moved."""
    first_observation = _github_review_observation(reviewed_head_sha=HEAD)
    rendered_once, added_once = candidate_pr.capture_reviewer_findings(
        observations=[first_observation], origin_bytes=DISPOSITIONS.read_bytes()
    )
    assert len(added_once) == 1

    # Replay of the identical provider event, but as if HEAD/base moved since.
    replayed_observation = _github_review_observation(reviewed_head_sha="9" * 40)
    rendered_twice, added_twice = candidate_pr.capture_reviewer_findings(
        observations=[replayed_observation], origin_bytes=rendered_once
    )
    assert added_twice == ()
    assert rendered_twice == rendered_once
    document = json.loads(rendered_twice)
    matches = [item for item in document["findings"] if item["id"] == "RFD-AUTO-530-review-comment-1001"]
    assert len(matches) == 1


def test_capture_reviewer_findings_never_promotes_validation_state() -> None:
    """Codex P1-B (PR #530), invariant 4: durable capture alone must never
    mark a finding confirmed/resolved/canonical -- only the governed
    validation/canonicalization lifecycle may do that."""
    observation = _github_review_observation()
    rendered, _added = candidate_pr.capture_reviewer_findings(
        observations=[observation], origin_bytes=DISPOSITIONS.read_bytes()
    )
    document = json.loads(rendered)
    entry = next(item for item in document["findings"] if item["id"] == "RFD-AUTO-530-review-comment-1001")
    assert entry["validation_state"] == "unvalidated"
    assert "classification" not in entry
    assert "resolution_state" not in entry
    assert "mapped_defect_id" not in entry


def test_canonicalization_python_setup_is_portable_across_runner_accounts():
    """The self-hosted macOS canonicalization job must not assume `/Users/runner`.

    `actions/setup-python` with `cache: pip` resolves its *pip* cache directory from
    the runner account's home -- fixed below via `PIP_CACHE_DIR`. That is a separate
    mechanism from the action's own tool-cache installer, which downloads and installs
    the Python interpreter itself (before pip ever runs) into whatever `RUNNER_TOOL_CACHE`
    names, asserting that variable is defined (confirmed directly from the action's own
    vendored source) and otherwise falling back to a runner-agent default that is not
    guaranteed writable by this runner's actual account. The quoted production failure --
    `Creating Python hostedtoolcache folder... mkdir: /Users/runner: Permission denied` --
    is exactly that tool-cache path, not the pip cache; a prior fix that pinned only
    `PIP_CACHE_DIR` left this one, real failure mode unguarded. Both are now pinned to
    `runner.temp`, which every runner supplies, so no user-specific home is assumed.
    """

    import yaml

    root = Path(__file__).resolve().parents[1]
    path = root / ".github" / "workflows" / "hunter-canonicalization-auto.yml"
    workflow = yaml.safe_load(path.read_text())
    source = path.read_text()

    setup = next(
        step
        for job in workflow["jobs"].values()
        for step in job.get("steps", [])
        if step.get("name") == "Set up Python"
    )

    assert (setup.get("with") or {}).get("cache") == "pip"
    env = setup.get("env") or {}
    pip_cache = env.get("PIP_CACHE_DIR")
    assert pip_cache, "the pip-caching step must pin a portable cache directory"
    assert "${{ runner.temp }}" in pip_cache

    tool_cache = env.get("RUNNER_TOOL_CACHE")
    assert tool_cache, "the Python interpreter tool-cache installer must pin a portable directory too"
    assert "${{ runner.temp }}" in tool_cache
    assert tool_cache != pip_cache, "the tool cache and the pip cache must not collide on one directory"

    # No absolute user-home path is assumed by any executable statement. Comments
    # are excluded deliberately: this test guards the runner configuration, and the
    # step's own comment names the failure it prevents.
    executable = "\n".join(line for line in source.splitlines() if not line.lstrip().startswith("#"))
    assert "/Users/" not in executable
    assert "farhadafshari" not in executable


def test_canonicalization_provisions_pre_push_toolchain_from_setup_python():
    """Canonicalization must not inherit broken tool shims from a self-hosted runner."""
    import yaml

    path = Path(__file__).resolve().parents[1] / ".github" / "workflows" / "hunter-canonicalization-auto.yml"
    workflow = yaml.safe_load(path.read_text())
    install = next(
        step
        for job in workflow["jobs"].values()
        for step in job.get("steps", [])
        if step.get("name") == "Install trusted canonicalization engine"
    )
    command = install.get("run") or ""
    assert "'.[dev]'" in command
    assert 'sysconfig.get_path("scripts")' in command
    assert '>> "$GITHUB_PATH"' in command


def _reader_step():
    import yaml

    workflow = yaml.safe_load(Path(".github/workflows/hunter-canonicalization-auto.yml").read_text())
    job = workflow["jobs"]["canonicalize"]
    step = next(s for s in job["steps"] if s["name"] == "Plan canonical knowledge with read-only authority")
    return workflow, job, step


def test_canonicalization_provisions_github_ssh_host_key_before_push():
    # Historical selector retained: hosted reader must not use a writer SSH key.
    workflow, job, step = _reader_step()
    assert job["runs-on"] == ["self-hosted", "macOS", "hunter-reviewer"]
    assert workflow["permissions"] == {"contents": "read", "pull-requests": "read"}
    assert "git@github.com" not in step["run"]
    assert "--read-only" in step["run"]
    assert "git remote get-url origin" in step["run"]


def test_canonicalization_binds_the_push_to_the_exact_known_hosts_file_it_just_verified():
    _, _, step = _reader_step()
    assert step["env"]["GIT_CONFIG_KEY_2"] == "http.followRedirects"
    assert step["env"]["GIT_CONFIG_VALUE_2"] == "false"
    assert step["env"]["GIT_CONFIG_KEY_3"] == "protocol.allow"
    assert step["env"]["GIT_CONFIG_VALUE_3"] == "never"
    assert "protocol.https.allow" in step["run"]


def test_canonicalization_binds_identity_files_under_home_without_removing_defaults():
    _, _, step = _reader_step()
    assert step["env"]["GIT_CONFIG_KEY_0"] == "credential.helper"
    assert step["env"]["GIT_CONFIG_VALUE_0"] == ""
    assert step["env"]["GIT_CONFIG_KEY_1"] == "credential.https://github.com.helper"
    assert step["env"]["GIT_CONFIG_VALUE_1"] == "!gh auth git-credential"
    assert step["env"]["GIT_TERMINAL_PROMPT"] == "0"


def test_governed_review_request_rejects_missing_issue_criteria(tmp_path: Path, monkeypatch) -> None:
    plan, expected, run = _signed_writer_review_fixture(tmp_path, monkeypatch, {"claims": {"issue": "532"}})
    monkeypatch.setattr(candidate_pr, "_verify_writer_workspace", lambda *a, **k: "## Acceptance Criteria\n")
    with pytest.raises(candidate_pr.CanonicalizationCandidatePrError, match="no verifiable acceptance criteria"):
        candidate_pr._verify_signed_writer(tmp_path, plan, expected, orphan=False, run=run, api=lambda _: b"{}")


def test_candidate_review_request_binds_real_issue_and_never_reuses_603(tmp_path: Path, monkeypatch) -> None:
    plan, expected, run = _signed_writer_review_fixture(tmp_path, monkeypatch, {"claims": {"issue": "603"}})
    monkeypatch.setattr(
        candidate_pr, "_verify_writer_workspace", lambda *a, **k: "## Acceptance Criteria\n- real required criterion\n"
    )
    with pytest.raises(candidate_pr.CanonicalizationCandidatePrError, match="mismatched claim"):
        candidate_pr._verify_signed_writer(tmp_path, plan, expected, orphan=False, run=run, api=lambda _: b"{}")


def test_squash_merged_branch_cannot_be_reopened_as_orphan(origin_repo: Path, tmp_path: Path) -> None:
    seed = tmp_path / "seed"
    observations = [_observation(901)]
    first = _read_plan(origin_repo, seed, 901, observations, ReadOnlyRun())
    _fixture_publish_prior(seed, first, observations)
    _git(["checkout", "main"], cwd=seed)
    _git(
        [
            "checkout",
            first["branch"],
            "--",
            candidate_pr.REGISTRY_RELATIVE_PATH,
            candidate_pr.DISPOSITIONS_RELATIVE_PATH,
        ],
        cwd=seed,
    )
    _git(["commit", "-m", "squash knowledge candidate"], cwd=seed)
    _git(["push", "origin", "main"], cwd=seed)
    recovery = ReadOnlyRun()
    result = _read_plan(origin_repo, seed, 901, observations, recovery)
    assert result["state"] == "NO-OP"
    _assert_reader_only(recovery)


def test_recovery_ignores_main_only_nonknowledge_changes(origin_repo: Path, tmp_path: Path) -> None:
    seed = tmp_path / "seed"
    obs = [_observation(901)]
    first = _read_plan(origin_repo, seed, 901, obs, ReadOnlyRun())
    _fixture_publish_prior(seed, first, obs)
    _git(["checkout", "main"], cwd=seed)
    (seed / "unrelated-main-change.txt").write_text("unrelated merged change\n")
    _git(["add", "."], cwd=seed)
    _git(["commit", "-m", "unrelated main change"], cwd=seed)
    _git(["push", "origin", "main"], cwd=seed)
    recovery = ReadOnlyRun()
    result = _read_plan(origin_repo, seed, 901, obs, recovery)
    assert result["state"] == "PENDING_ORPHAN" and result["branch"] == first["branch"]
    _assert_reader_only(recovery)


def test_automatic_canonicalization_proposal_has_read_only_graphql_auth() -> None:
    """The trusted proposal step must authenticate gh GraphQL without granting write scope."""
    import yaml

    path = Path(__file__).resolve().parents[1] / ".github/workflows/hunter-canonicalization-auto.yml"
    workflow = yaml.safe_load(path.read_text())
    job = workflow["jobs"]["canonicalize"]
    assert workflow["permissions"] == {"contents": "read", "pull-requests": "read"}
    assert "permissions" not in job
    steps = {step["name"]: step for step in job["steps"]}
    proposal = steps["Plan canonical knowledge with read-only authority"]
    assert proposal["env"]["GH_TOKEN"] == "${{ github.token }}"
    assert "GITHUB_TOKEN" not in proposal["env"]
    assert "hunter_canonicalization_candidate_pr.py" in proposal["run"]
    assert "--read-only" in proposal["run"]
    assert "git@github.com" not in proposal["run"]


def test_pr_creation_does_not_inherit_read_only_workflow_token(monkeypatch) -> None:
    import subprocess

    monkeypatch.setenv("GH_TOKEN", "read-only-workflow-token")
    monkeypatch.setenv("GITHUB_TOKEN", "read-only-workflow-token")
    monkeypatch.setenv("GH_HOST", "github.com")
    calls = []

    def fake_run(command, **kwargs):
        calls.append((command, kwargs["env"]))
        return subprocess.CompletedProcess(command, 0, stdout="ok")

    monkeypatch.setattr(candidate_pr.subprocess, "run", fake_run)
    candidate_pr._default_run(["gh", "pr", "view", "615"])
    candidate_pr._default_run(["gh", "pr", "create", "--draft"])
    assert calls[0][1]["GH_TOKEN"] == "read-only-workflow-token"
    assert "GH_TOKEN" not in calls[1][1]
    assert "GITHUB_TOKEN" not in calls[1][1]
    assert calls[1][1]["GH_HOST"] == "github.com"


def test_merged_candidate_tip_requires_exact_head_sha() -> None:
    """An older merged PR must not hide a newer, still-unmerged branch tip."""
    import subprocess

    calls = []

    def run(command):
        calls.append(command)
        return subprocess.CompletedProcess(command, 0, stdout="abc123\nother456\n")

    assert candidate_pr._merged_candidate_tip(run, candidate_pr.DEDICATED_BRANCH, "abc123")
    assert not candidate_pr._merged_candidate_tip(run, candidate_pr.DEDICATED_BRANCH, "newer789")
    assert calls[0][:4] == ["gh", "pr", "list", "--head"]
    assert "merged" in calls[0]


def test_candidate_publication_is_forward_only(origin_repo: Path, tmp_path: Path) -> None:
    # Reader cannot use force or any write route, and the sole Writer's
    # actual canonical push call is exercised by the confirmed-finding test.
    recorder = ReadOnlyRun()
    result = _read_plan(origin_repo, tmp_path / "seed", 901, [_observation(901)], recorder)
    assert result["branch"].startswith("fix/hunter-canonicalization-")
    _assert_reader_only(recorder)


def test_candidate_reuses_existing_active_generation(origin_repo: Path, tmp_path: Path) -> None:
    seed = tmp_path / "seed"
    obs = [_observation(901)]
    first = _read_plan(origin_repo, seed, 901, obs, ReadOnlyRun())
    _fixture_publish_prior(seed, first, obs)
    second = ReadOnlyRun(existing_pr=42)
    second.active_branch = first["branch"]
    result = _read_plan(
        origin_repo,
        seed,
        902,
        [_observation(902, regression_test="test_compute_plan_noop_for_non_confirmed_observation")],
        second,
    )
    assert result["existing_pr"] == 42 and result["branch"] == first["branch"]
    _assert_reader_only(second)


def test_generation_discovery_recovers_orphan_after_main_moves(origin_repo: Path, tmp_path: Path) -> None:
    seed = tmp_path / "seed"
    obs = [_observation(941)]
    first = _read_plan(origin_repo, seed, 941, obs, ReadOnlyRun())
    _fixture_publish_prior(seed, first, obs)
    _git(["checkout", "main"], cwd=seed)
    _git(["commit", "--allow-empty", "-m", "main moved"], cwd=seed)
    _git(["push", "origin", "main"], cwd=seed)
    second = ReadOnlyRun()
    result = _read_plan(origin_repo, seed, 942, [_observation(942)], second)
    assert result["state"] == "PENDING_ORPHAN" and result["branch"] == first["branch"]
    _assert_reader_only(second)


def test_existing_pr_lookup_excludes_fork_owned_collision() -> None:
    calls = []

    def run(command):
        calls.append(command)
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    assert candidate_pr._existing_open_pr_number(run, "fix/hunter-canonicalization-abc") is None
    command = calls[0]
    assert "isCrossRepository" in command[command.index("--json") + 1]
    assert "headRepositoryOwner" in command[command.index("--json") + 1]
    assert ".isCrossRepository == false" in command[command.index("--jq") + 1]
    assert '.headRepositoryOwner.login == "fafa33"' in command[command.index("--jq") + 1]


def test_candidate_refuses_missing_committed_preventive_selector(origin_repo, tmp_path):
    """The same real canonical DPM executor refuses a missing committed selector."""
    import hunter_ci_impact as impact

    seed = tmp_path / "seed"
    obligations, error = impact.load_obligations(seed)
    assert not error
    selector = next(
        s
        for o in obligations
        for s in o["selectors"]
        if s.startswith("tests/test_issue_575_preventive_obligations.py::")
    )
    _git(["rm", selector.split("::")[0]], cwd=seed)
    _git(["commit", "-qm", "remove mandatory committed selector"], cwd=seed)
    record, code = impact.execute_obligations(
        seed, ({"id": "PO-MISSING", "selectors": (selector,)},), include_consumers=False
    )
    assert code != 0 and record["outcome"] == "blocked" and selector in record["selectors"]


def test_propose_accepts_registry_extension_sharing_preventive_family(origin_repo, tmp_path):
    """A second valid obligation in one family remains admitted by canonical DPM."""
    import hunter_ci_impact as impact

    seed = tmp_path / "seed"
    path = seed / "docs/DEFECT_REGISTRY.json"
    registry = json.loads(path.read_text())
    original = next(o for o in registry["preventive_obligations"] if o["id"] == "PO-794-REGISTRY-EXTENSION")
    new_selector = "tests/test_hunter_ci_impact.py::test_consumer_selectors_require_safe_committed_family_evidence"
    registry["preventive_obligations"].append({**original, "id": "PO-900-SHARED-FAMILY", "selectors": [new_selector]})
    pre = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=seed, text=True).strip()
    path.write_text(json.dumps(registry))
    _git(["add", "."], cwd=seed)
    _git(["commit", "-qm", "valid shared-family obligation extension"], cwd=seed)
    post = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=seed, text=True).strip()
    _git(["push", "origin", "main"], cwd=seed)
    obligations, error = impact.load_obligations(seed)
    assert not error and {original["id"], "PO-900-SHARED-FAMILY"} <= {o["id"] for o in obligations}
    selected = impact.registry_contract_obligations(seed, pre, post)
    assert new_selector in {s for o in selected for s in o["selectors"]}
    recorder = ReadOnlyRun()
    result = _read_plan(origin_repo, seed, 991, [_observation(991)], recorder)
    assert result["state"] == "PENDING_DELTA"
    _assert_reader_only(recorder)


@pytest.mark.parametrize("classification,expected", [("false-positive", "NO-OP"), ("confirmed", "PENDING_DELTA")])
def test_read_only_plan_without_writer_credentials(origin_repo, tmp_path, monkeypatch, classification, expected):
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.delenv("SSH_AUTH_SOCK", raising=False)
    recorder = ReadOnlyRun()
    result = candidate_pr.propose(
        pr=201,
        head=HEAD,
        base=BASE,
        observations=[_observation(201, classification=classification)],
        repo=str(origin_repo),
        repo_root=tmp_path / "seed",
        run=recorder,
        read_only=True,
    )
    plan = json.loads(result)
    assert plan["state"] == expected
    assert (plan["source_pr"], plan["head"], plan["base"]) == (201, HEAD, BASE)
    assert len(plan["observations_sha256"]) == len(plan["registry_sha256"]) == 64
    assert not any(
        "push" in c or "commit" in c and "git" in c or c[:3] == ["gh", "pr", "create"] for c in recorder.calls
    )


def test_read_only_plan_refuses_wrong_revision(origin_repo, tmp_path):
    with pytest.raises(candidate_pr.CanonicalizationCandidatePrError, match="exact"):
        candidate_pr.propose(
            pr=201,
            head="c" * 40,
            base=BASE,
            observations=[],
            repo=str(origin_repo),
            repo_root=tmp_path / "seed",
            run=ReadOnlyRun(),
            read_only=True,
        )


def test_unified_writer_refuses_mismatched_execution_receipt(tmp_path, monkeypatch):
    """Neither stale signed-unit evidence nor a canonical pre-push refusal can publish a Draft."""
    from contextlib import nullcontext
    from datetime import UTC, datetime

    import hunter_validation_receipt as receipts
    import hunter_validation_reuse as reuse

    moment = datetime.now(UTC)
    manifest = {
        "qualified": True,
        "definition": "d" * 64,
        "environment": "e" * 64,
        "inputs": [["tests/test_unit.py", "1" * 40]],
        "argv": ["tests/test_unit.py::test_case"],
        "collection": ["tests/test_unit.py::test_case"],
    }
    prior = {
        "result": "passed",
        "source_head": HEAD,
        "base": BASE,
        "source_created_at": moment.isoformat(),
        "manifest": manifest,
        "unit_digest": receipts.preventive_unit_digest(manifest),
        "cases": [["tests.test_unit", "test_case"]],
    }
    assert reuse.reusable_preventive_unit(manifest, prior, base=BASE, source_verified=True, now=moment)
    assert (
        reuse.reusable_preventive_unit(
            manifest, {**prior, "unit_digest": "0" * 64}, base=BASE, source_verified=True, now=moment
        )
        is None
    )
    plan = {"source_pr": 201, "branch": "fix/hunter-canonicalization-" + "d" * 16, "previous_sha": None}
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.setattr(candidate_pr, "_handoff_lock", lambda *a, **k: nullcontext(tmp_path))
    monkeypatch.setattr(candidate_pr, "_consume_locked", lambda *a, **k: {"action": "PREPARE_DELTA", "plan": plan})
    monkeypatch.setattr(candidate_pr, "_verify_signed_writer", lambda *a, **k: None)
    monkeypatch.setattr(candidate_pr, "_verify_live_writer_refs", lambda *a, **k: None)
    calls = []

    def run(command):
        calls.append(list(command))
        assert "hunter_push.py" in " ".join(command)
        raise subprocess.CalledProcessError(2, command, output="", stderr="preventive evidence identity refused")

    with pytest.raises(candidate_pr.CanonicalizationCandidatePrError, match="preventive evidence identity refused"):
        candidate_pr.complete_approved_handoff(8001, root=tmp_path, expected_head=HEAD, run=run)
    assert len(calls) == 1 and not any(c[:3] == ["gh", "pr", "create"] for c in calls)
