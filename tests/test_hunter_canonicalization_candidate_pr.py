from __future__ import annotations

import json
import subprocess
from pathlib import Path

import hunter_canonicalization_reader as candidate_pr
import pytest
from canonicalization_test_support import (
    BASE,
    DISPOSITIONS,
    HEAD,
    REGISTRY,
    ReadOnlyRun,
    _assert_reader_only,
    _git,
    _observation,
    _read_plan,
    _seed_origin,
)


def test_reader_observations_are_contained_in_current_directory(tmp_path, monkeypatch) -> None:
    from hunter_canonicalization_candidate_pr import _read_reader_observations

    monkeypatch.chdir(tmp_path)
    artifact = tmp_path / "hunter-finding-lifecycle.json"
    artifact.write_bytes(b"[]")
    assert _read_reader_observations(Path(artifact.name)) == b"[]"
    for foreign in (artifact, Path("../outside.json"), Path("nested/outside.json")):
        with pytest.raises(ValueError, match="working directory"):
            _read_reader_observations(foreign)
    alias = tmp_path / "alias.json"
    alias.symlink_to(artifact)
    with pytest.raises(OSError):
        _read_reader_observations(Path(alias.name))
    directory = tmp_path / "folder"
    directory.mkdir()
    with pytest.raises(ValueError, match="regular file"):
        _read_reader_observations(Path(directory.name))


@pytest.fixture
def origin_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    return _seed_origin(
        tmp_path,
        monkeypatch,
        (candidate_pr.REGISTRY_RELATIVE_PATH, candidate_pr.DISPOSITIONS_RELATIVE_PATH, "docs/CODE_WRITE_POLICY.json"),
    )


def _generation(origin_repo: Path) -> str:
    import subprocess

    sha = subprocess.run(
        ["git", "rev-parse", "main"], cwd=origin_repo, check=True, capture_output=True, text=True
    ).stdout.strip()
    return candidate_pr.ACTIVE_BRANCH_PREFIX + sha[:16]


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


def test_compute_plan_is_pure_and_deterministic(monkeypatch: pytest.MonkeyPatch) -> None:
    def forbid_global_materialization(**kwargs):
        raise AssertionError("Reader must not mutate canonical paths or use the global Writer materializer")

    monkeypatch.setattr(candidate_pr.learning, "materialize_learning_ledger", forbid_global_materialization)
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
    assert not any("worktree" in call for call in recorder.calls), "Reader must bind committed blobs without checkout"
    names = subprocess.check_output(["git", "-C", str(tmp_path / "seed"), "ls-files"], text=True).splitlines()
    assert set(names) == {
        candidate_pr.REGISTRY_RELATIVE_PATH,
        candidate_pr.DISPOSITIONS_RELATIVE_PATH,
        "docs/CODE_WRITE_POLICY.json",
    }
    # A symlink at the exact committed target must be refused, even if its
    # destination contains a valid registry. No filesystem traversal.
    seed = tmp_path / "seed"
    registry = seed / candidate_pr.REGISTRY_RELATIVE_PATH
    registry.unlink()
    registry.symlink_to(candidate_pr.DISPOSITIONS_RELATIVE_PATH.split("/")[-1])
    _git(["add", candidate_pr.REGISTRY_RELATIVE_PATH], cwd=seed)
    _git(["commit", "-qm", "hostile symlink planning input"], cwd=seed)
    _git(["push", "origin", "main"], cwd=seed)
    with pytest.raises(candidate_pr.CanonicalizationCandidatePrError, match="regular Git blob"):
        _read_plan(origin_repo, seed, 201, [_observation(201, classification="false_positive")], ReadOnlyRun())


def test_open_source_pr_defers_without_any_git_or_pr_write(origin_repo: Path, tmp_path: Path) -> None:
    recorder = ReadOnlyRun(source_merged=False)
    plan = _read_plan(origin_repo, tmp_path / "seed", 568, [_observation(568)], recorder)
    assert plan["state"] == "DEFERRED"
    _assert_reader_only(recorder)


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
