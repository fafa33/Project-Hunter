from __future__ import annotations

import importlib.util
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

_SCRIPT = Path("scripts/hunter_canonicalization_candidate_pr.py")
_MODULE_NAME = "hunter_canonicalization_candidate_pr"
_spec = importlib.util.spec_from_file_location(_MODULE_NAME, _SCRIPT)
assert _spec and _spec.loader
candidate_pr = importlib.util.module_from_spec(_spec)
# Registering in sys.modules before exec_module matters here (unlike the
# simpler existing hunter_canonicalize_learning_cli test module): this
# script's frozen dataclass, combined with `from __future__ import
# annotations`, needs `sys.modules[cls.__module__]` resolvable while the
# class body executes.
sys.modules[_MODULE_NAME] = candidate_pr
_spec.loader.exec_module(candidate_pr)

REGISTRY = Path("docs/DEFECT_REGISTRY.json")
HEAD = "a" * 40
BASE = "b" * 40


def _observation(
    pr: int,
    classification: str = "confirmed",
    regression_test: str = "test_compute_plan_is_pure_and_deterministic",
) -> dict[str, object]:
    if classification == "false_positive":
        classification = "false-positive"
    family = next(f for f in json.loads(REGISTRY.read_text())["families"] if f["id"] == "DFF-008")
    return {
        "source": "sonar",
        "provider": "sonar",
        "event_id": f"issue-{pr}",
        "source_pr": pr,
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
        "fix_reference": f"PR #{pr} focused remediation" if classification == "confirmed" else "",
        "regression_evidence": (
            # Must resolve to a real pytest target (AST-checked by
            # CanonicalIntegrationAuthority); reuse a real test in this file,
            # matching the same self-referential pattern
            # tests/test_canonicalize_learning_cli.py already uses.
            [f"tests/test_hunter_canonicalization_candidate_pr.py::{regression_test}"]
            if classification == "confirmed"
            else []
        ),
        "claimed_family_id": "DFF-008" if classification == "confirmed" else None,
    }


def _git(args: list[str], cwd: Path) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)


@pytest.fixture
def origin_repo(tmp_path: Path) -> Path:
    """A bare local repo seeded with the real registry, used as the git remote."""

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


class RecordingRun:
    """Passes real `git` commands through; fakes `gh` so tests need no network/auth."""

    def __init__(
        self, *, existing_pr: int | None = None, fail_pr_create: bool = False, source_merged: bool = True
    ) -> None:
        self.calls: list[list[str]] = []
        self.existing_pr = existing_pr
        self.fail_pr_create = fail_pr_create
        self.pr_create_calls = 0
        self.source_merged = source_merged

    def __call__(self, command: list[str]) -> subprocess.CompletedProcess[str]:
        self.calls.append(list(command))
        if command[0] == "gh":
            return self._fake_gh(command)
        return subprocess.run(list(command), check=True, capture_output=True, text=True)

    def _fake_gh(self, command: list[str]) -> subprocess.CompletedProcess[str]:
        if command[1:3] == ["issue", "view"]:
            return subprocess.CompletedProcess(
                command,
                0,
                stdout=(
                    "## Acceptance Criteria\n- Automatic finding-to-canonical-knowledge lifecycle: "
                    "a resolved finding is turned into a canonicalization candidate branch and Draft PR.\n"
                ),
                stderr="",
            )
        if command[1:3] == ["pr", "view"]:
            stdout = "MERGED 2026-10-07T00:00:00Z" if self.source_merged else "OPEN "
            return subprocess.CompletedProcess(command, 0, stdout=stdout, stderr="")
        if command[1:3] == ["pr", "list"]:
            if "headRefName" in command:
                stdout = getattr(self, "active_branch", "")
            else:
                stdout = str(self.existing_pr) if self.existing_pr is not None else ""
            return subprocess.CompletedProcess(command, 0, stdout=stdout, stderr="")
        if command[1:3] == ["pr", "create"]:
            if self.fail_pr_create:
                raise subprocess.CalledProcessError(1, command, output="", stderr="simulated transient gh failure")
            self.pr_create_calls += 1
            return subprocess.CompletedProcess(command, 0, stdout="https://example.invalid/pull/1\n", stderr="")
        raise AssertionError(f"unexpected gh command: {command}")


def _generation(origin_repo: Path) -> str:
    import subprocess

    sha = subprocess.run(
        ["git", "rev-parse", "main"], cwd=origin_repo, check=True, capture_output=True, text=True
    ).stdout.strip()
    return candidate_pr.ACTIVE_BRANCH_PREFIX + sha[:16]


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
    recorder = RecordingRun()
    observations = [_observation(201, classification="false_positive")]

    message = candidate_pr.propose(
        pr=201,
        head=HEAD,
        base=BASE,
        observations=observations,
        repo=str(origin_repo),
        repo_root=tmp_path / "seed",
        run=recorder,
    )

    assert "NO-OP" in message
    assert not any("push" in call for call in recorder.calls)
    assert not any(call[0] == "gh" and call[1:3] == ["pr", "create"] for call in recorder.calls)


def test_open_source_pr_defers_without_any_git_or_pr_write(origin_repo: Path, tmp_path: Path) -> None:
    recorder = RecordingRun(source_merged=False)
    message = candidate_pr.propose(
        pr=568,
        head=HEAD,
        base=BASE,
        observations=[_observation(568)],
        repo=str(origin_repo),
        repo_root=tmp_path / "seed",
        run=recorder,
    )
    assert "DEFERRED" in message
    assert recorder.pr_create_calls == 0
    assert not any("push" in call for call in recorder.calls)
    assert not any(call[:2] == ["git", "-C"] and "commit" in call for call in recorder.calls)


def test_propose_opens_draft_pr_for_confirmed_finding(origin_repo: Path, tmp_path: Path) -> None:
    recorder = RecordingRun(existing_pr=None)
    observations = [_observation(301)]

    message = candidate_pr.propose(
        pr=301,
        head=HEAD,
        base=BASE,
        observations=observations,
        repo=str(origin_repo),
        repo_root=tmp_path / "seed",
        run=recorder,
    )

    assert "OPENED" in message
    assert recorder.pr_create_calls == 1

    push_calls = [call for call in recorder.calls if call[:1] == ["git"] and "push" in call]
    assert len(push_calls) == 1
    assert push_calls[0][-1] == f"HEAD:refs/heads/{_generation(origin_repo)}"

    create_calls = [call for call in recorder.calls if call[:1] == ["gh"] and call[1:3] == ["pr", "create"]]
    assert create_calls[0][create_calls[0].index("--head") + 1] == _generation(origin_repo)
    assert create_calls[0][create_calls[0].index("--base") + 1] == "main"
    assert "--draft" in create_calls[0]


def test_propose_never_targets_main_for_write_operations(origin_repo: Path, tmp_path: Path) -> None:
    recorder = RecordingRun()
    observations = [_observation(401)]

    candidate_pr.propose(
        pr=401,
        head=HEAD,
        base=BASE,
        observations=observations,
        repo=str(origin_repo),
        repo_root=tmp_path / "seed",
        run=recorder,
    )

    for call in recorder.calls:
        # Check for an actual merge *command token*, not the word "merge"
        # appearing inside free-text PR-body prose (which legitimately
        # explains that this script never self-merges).
        assert "merge" not in (token.lower() for token in call)
        if "checkout" in call and "-B" in call:
            assert "main" not in call
        if "push" in call:
            assert "refs/heads/main" not in " ".join(call)


def test_propose_second_run_with_identical_observations_is_idempotent_noop(origin_repo: Path, tmp_path: Path) -> None:
    observations = [_observation(501)]

    first = candidate_pr.propose(
        pr=501,
        head=HEAD,
        base=BASE,
        observations=observations,
        repo=str(origin_repo),
        repo_root=tmp_path / "seed",
        run=RecordingRun(),
    )
    assert "OPENED" in first

    second_recorder = RecordingRun(existing_pr=1)
    second = candidate_pr.propose(
        pr=501,
        head=HEAD,
        base=BASE,
        observations=observations,
        repo=str(origin_repo),
        repo_root=tmp_path / "seed",
        run=second_recorder,
    )

    assert "NO-OP" in second
    assert not any("push" in call for call in second_recorder.calls)
    assert second_recorder.pr_create_calls == 0


def test_propose_updates_existing_pr_without_creating_duplicate(origin_repo: Path, tmp_path: Path) -> None:
    recorder = RecordingRun(existing_pr=42)
    observations = [_observation(601)]

    message = candidate_pr.propose(
        pr=601,
        head=HEAD,
        base=BASE,
        observations=observations,
        repo=str(origin_repo),
        repo_root=tmp_path / "seed",
        run=recorder,
    )

    assert "UPDATED" in message
    assert "#42" in message
    assert recorder.pr_create_calls == 0
    assert any("push" in call for call in recorder.calls)


def test_propose_accumulates_a_second_finding_onto_an_unmerged_first_candidate(
    origin_repo: Path, tmp_path: Path
) -> None:
    """Regression for a real defect found in adversarial self-review.

    Basing every run on a fresh `main` checkout unconditionally would let a
    second finding's push silently replace a first, still-unmerged finding's
    proposal on the same dedicated branch/PR -- losing the first finding's
    canonicalization work. This proves two findings processed back-to-back,
    before either PR merges, both end up present on the branch.
    """

    first = candidate_pr.propose(
        pr=701,
        head=HEAD,
        base=BASE,
        observations=[_observation(701, regression_test="test_compute_plan_is_pure_and_deterministic")],
        repo=str(origin_repo),
        repo_root=tmp_path / "seed",
        run=RecordingRun(existing_pr=None),
    )
    assert "OPENED" in first

    second = candidate_pr.propose(
        pr=702,
        head=HEAD,
        base=BASE,
        observations=[_observation(702, regression_test="test_compute_plan_noop_for_non_confirmed_observation")],
        repo=str(origin_repo),
        repo_root=tmp_path / "seed",
        run=RecordingRun(existing_pr=99),
    )
    assert "UPDATED" in second
    assert "#99" in second

    branch_registry = subprocess.run(
        ["git", "show", f"{_generation(origin_repo)}:docs/DEFECT_REGISTRY.json"],
        cwd=origin_repo,
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    assert "test_compute_plan_is_pure_and_deterministic" in branch_registry
    assert "test_compute_plan_noop_for_non_confirmed_observation" in branch_registry


def test_propose_rebuilds_fresh_once_dedicated_branch_is_stale(origin_repo: Path, tmp_path: Path) -> None:
    """A dedicated branch already merged into main (an ancestor of it) must not
    be treated as unmerged accumulation state -- it should be discarded and
    rebuilt from current main instead of being built on top of forever."""

    first = candidate_pr.propose(
        pr=801,
        head=HEAD,
        base=BASE,
        observations=[_observation(801)],
        repo=str(origin_repo),
        repo_root=tmp_path / "seed",
        run=RecordingRun(existing_pr=None),
    )
    assert "OPENED" in first

    # Simulate the first candidate PR having been merged into main.
    _git(["fetch", "-q", str(origin_repo), _generation(origin_repo)], cwd=tmp_path / "seed")
    _git(["checkout", "-q", "main"], cwd=tmp_path / "seed")
    _git(["merge", "-q", "--no-edit", "FETCH_HEAD"], cwd=tmp_path / "seed")
    _git(["push", "-q", "origin", "main"], cwd=tmp_path / "seed")

    second_recorder = RecordingRun(existing_pr=None)
    second = candidate_pr.propose(
        pr=802,
        head=HEAD,
        base=BASE,
        observations=[_observation(802, regression_test="test_compute_plan_noop_for_non_confirmed_observation")],
        repo=str(origin_repo),
        repo_root=tmp_path / "seed",
        run=second_recorder,
    )

    assert "OPENED" in second
    assert second_recorder.pr_create_calls == 1


def test_propose_records_canonicalized_commits_under_the_bound_writer_identity(
    origin_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Canonicalization commits must carry the authorization-bound writer
    identity from `docs/CODE_WRITE_POLICY.json`, never the runner's ambient
    git identity. The canonical pre-push hook refuses unbound identities
    (exactly what happened when a runner's environment resolved
    `user.email` to a personal address), so the recording step must pin the
    bound identity itself and fail closed if it is not declared. Git reads
    `GIT_AUTHOR_NAME`, `GIT_AUTHOR_EMAIL`, `GIT_COMMITTER_NAME` and
    `GIT_COMMITTER_EMAIL` from the environment before any `-c user.*`
    override, so even a hostile inherited environment must be sanitized or
    the recorded author and committer end up unbound."""

    # Ambient runner config matches the broken local_git_push environment:
    # a plausible name paired with an unbound personal email.
    _git(["config", "user.name", "Farhad5778"], cwd=tmp_path / "seed")
    _git(["config", "user.email", "farhadafshari33@yahoo.com"], cwd=tmp_path / "seed")
    _git(["config", "commit.gpgsign", "false"], cwd=tmp_path / "seed")

    # Hostile inherited identity environment: git would otherwise prefer
    # these over both `-c user.name` and `-c user.email`.
    for name, value in {
        "GIT_AUTHOR_NAME": "GIT Hostile Author",
        "GIT_AUTHOR_EMAIL": "git-hostile-author@example.invalid",
        "GIT_COMMITTER_NAME": "GIT Hostile Committer",
        "GIT_COMMITTER_EMAIL": "git-hostile-committer@example.invalid",
        "EMAIL": "hostile-email@example.invalid",
    }.items():
        monkeypatch.setenv(name, value)

    recorder = RecordingRun()
    message = candidate_pr.propose(
        pr=811,
        head=HEAD,
        base=BASE,
        observations=[_observation(811)],
        repo=str(origin_repo),
        repo_root=tmp_path / "seed",
        run=recorder,
    )
    assert "OPENED" in message

    commit_calls = [call for call in recorder.calls if call[0] == "env" and "git" in call and "commit" in call]
    assert commit_calls, "the recording commit must run under the `env` identity sanitizer"
    pinned = next(
        call
        for call in commit_calls
        if "user.name=Farhad5778" in call and "user.email=34549283+fafa33@users.noreply.github.com" in call
    )
    sanitized = " ".join(pinned)
    for variable in ("GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL", "EMAIL"):
        assert f"-u {variable}" in sanitized, f"the recording commit must unset {variable}"

    head_sha = subprocess.run(
        ["git", "rev-parse", _generation(origin_repo)],
        cwd=origin_repo,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    identity = (
        subprocess.run(
            ["git", "show", "-s", "--format=%an%x00%ae%x00%cn%x00%ce", head_sha],
            cwd=origin_repo,
            check=True,
            capture_output=True,
            text=True,
        )
        .stdout.strip()
        .split("\x00")
    )
    assert identity == ["Farhad5778", "34549283+fafa33@users.noreply.github.com"] * 2
    assert "farhadafshari33@yahoo.com" not in identity
    assert "fixture@example.invalid" not in identity
    assert "git-hostile-author@example.invalid" not in identity
    assert "git-hostile-committer@example.invalid" not in identity
    assert "GIT Hostile Author" not in identity
    assert "GIT Hostile Committer" not in identity


def test_candidate_preventive_failure_diagnostic_is_bounded_and_attributed() -> None:
    record = {
        "error": "raw detail must not be copied",
        "test_inputs": [
            {
                "outcome": "failed",
                "selector": "tests/test_contract.py::test_real",
                "failure_line": 51,
                "pytest_returncode": 1,
                "error": "untrusted exception text",
            },
            {"outcome": "failed", "selector": "tests/../../foreign.py::test_bad", "failure_line": -1},
        ],
        "selectors": ["irrelevant"] * 10000,
    }

    result = candidate_pr._preventive_failure_detail(record)

    assert len(result) < 400
    assert "tests/test_contract.py::test_real" in result
    assert "line 51" in result and "pytest exit 1" in result
    assert all(value not in result for value in ("raw detail", "untrusted", "irrelevant", "foreign.py"))
    assert "2" in result
    assert "no attributable selector" in candidate_pr._preventive_failure_detail({"test_inputs": []})


def test_propose_reconciles_an_orphaned_branch_left_by_a_failed_pr_create(origin_repo: Path, tmp_path: Path) -> None:
    """Regression for Codex P1 (PR #530 review): if a prior run's push
    succeeded but its own `gh pr create` call then failed (a transient
    network blip, a crash), the dedicated branch is left with real,
    unmerged content and no PR representing it. Every later run computing
    the identical, already-applied observations must not just report NO-OP
    forever -- it must notice the branch is real, unmerged and PR-less, and
    open the missing PR without needing a new commit."""

    failing_recorder = RecordingRun(existing_pr=None, fail_pr_create=True)
    observations = [_observation(901)]

    with pytest.raises(candidate_pr.CanonicalizationCandidatePrError, match="simulated transient gh failure"):
        candidate_pr.propose(
            pr=901,
            head=HEAD,
            base=BASE,
            observations=observations,
            repo=str(origin_repo),
            repo_root=tmp_path / "seed",
            run=failing_recorder,
        )

    # The push itself must have succeeded before the simulated gh failure:
    assert any("push" in call for call in failing_recorder.calls)
    assert failing_recorder.pr_create_calls == 0

    recovery_recorder = RecordingRun(existing_pr=None)
    message = candidate_pr.propose(
        pr=901,
        head=HEAD,
        base=BASE,
        observations=observations,
        repo=str(origin_repo),
        repo_root=tmp_path / "seed",
        run=recovery_recorder,
    )

    assert "RECONCILED" in message
    assert recovery_recorder.pr_create_calls == 1
    assert not any("push" in call for call in recovery_recorder.calls), "reconciliation must not need a new push"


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
        run=RecordingRun(existing_pr=None),
    )
    assert "NO-OP" in message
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
        run=RecordingRun(),
    )
    assert "NO-OP" in first
    second = candidate_pr.propose(
        pr=530,
        head=HEAD,
        base=BASE,
        observations=[observation],
        repo=str(origin_repo),
        repo_root=tmp_path / "seed",
        run=RecordingRun(existing_pr=1),
    )
    assert "NO-OP" in second


DISPOSITIONS = Path("docs/REVIEWER_FINDING_DISPOSITIONS.json")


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


def test_canonicalization_provisions_github_ssh_host_key_before_push() -> None:
    """The push step authenticates over SSH; a fresh runner account must not fail closed forever.

    Hosted evidence (12 consecutive canonicalization runs, PRs #691-#729) showed
    `[Hunter Canonicalization Candidate PR] FAIL: fetch base branch failed: Host key
    verification failed.` -- the self-hosted fleet schedules this job across more than
    one macOS runner account, and a dedicated non-interactive service account had never
    made an interactive SSH connection, so `github.com` was absent from its own
    `known_hosts`. This asserts the dedicated provisioning step's real text: it skips
    work when `github.com` is already known, otherwise fetches GitHub's own published
    host keys over HTTPS (never a blind `ssh-keyscan`/TOFU accept) and fails closed,
    classifiable, on any step of that provisioning -- and never relaxes host-key
    verification itself.
    """
    import yaml

    root = Path(__file__).resolve().parents[1]
    path = root / ".github" / "workflows" / "hunter-canonicalization-auto.yml"
    workflow = yaml.safe_load(path.read_text())
    steps = [step for job in workflow["jobs"].values() for step in job.get("steps", [])]
    (provision,) = (s for s in steps if s.get("name") == "Provision GitHub SSH host key for canonicalization push")
    script = provision["run"]

    # Runs before the step that actually pushes over SSH.
    names = [s.get("name") for s in steps]
    assert names.index("Provision GitHub SSH host key for canonicalization push") < names.index(
        "Propose canonical knowledge when replayable evidence exists"
    )

    assert "ssh-keygen -F github.com" in script
    assert "already present in known_hosts" in script
    assert "https://api.github.com/meta" in script
    assert "ssh_keys" in script

    # SonarCloud (PR #731): `curl -L` without pinning the protocol lets a compromised or
    # misconfigured endpoint redirect the fetch to a cleartext http:// URL. Restrict both
    # the initial connection and any redirect target to https explicitly.
    assert "--proto '=https'" in script
    assert "--proto-redir '=https'" in script

    assert script.count("INFRA_PROVISIONING_FAILURE") >= 1
    lines = script.splitlines()
    for index, line in enumerate(lines):
        if "INFRA_PROVISIONING_FAILURE" in line:
            following = "\n".join(lines[index : index + 3])
            assert "exit 86" in following, following

    # Never a blind TOFU accept, and never a weakened/disabled host-key check.
    assert "ssh-keyscan" not in script
    assert "StrictHostKeyChecking=no" not in script
    assert "StrictHostKeyChecking=accept-new" not in script
    assert "UserKnownHostsFile=/dev/null" not in script


def test_canonicalization_binds_the_push_to_the_exact_known_hosts_file_it_just_verified() -> None:
    """Regression: `ssh`'s own tilde expansion ignored this job's `$HOME` on the fallback runner.

    Hosted evidence (12 real runs across PRs #592-#723) showed the provisioning step reporting
    `github.com` present, immediately followed by the push step's `git fetch` still failing
    `Host key verification failed`. Reproduced the exact mechanism directly (not assumed): macOS's
    OpenSSH resolves the default `UserKnownHostsFile ~/.ssh/known_hosts` directive's `~` from the
    invoking account's password-database home, not from the `$HOME` environment variable --
    confirmed live with `dscl . -read ... NFSHomeDirectory` and `ssh -G github.com` disagreeing with
    an overridden `$HOME`. The self-hosted fleet's fallback runner account has its `$HOME`
    overridden by its own launchd service definition, so this divergence is exactly its situation.
    The fix: pass the exact file this step just verified as an explicit `-o UserKnownHostsFile=`
    value (never subject to `~` resolution) rather than letting the next step's `ssh` invocation
    fall back to its own default, ambient lookup.
    """
    import yaml

    root = Path(__file__).resolve().parents[1]
    path = root / ".github" / "workflows" / "hunter-canonicalization-auto.yml"
    workflow = yaml.safe_load(path.read_text())
    steps = [step for job in workflow["jobs"].values() for step in job.get("steps", [])]
    (provision,) = (s for s in steps if s.get("name") == "Provision GitHub SSH host key for canonicalization push")
    script = provision["run"]

    assert 'core.sshCommand "ssh -o UserKnownHostsFile=$HOME/.ssh/known_hosts' in script
    assert "StrictHostKeyChecking=yes" in script

    # Applies to both the already-provisioned and the freshly-provisioned path: the fetch in the
    # next step runs unconditionally either way, so this binding must not live inside the `if`/`else`.
    lines = script.splitlines()
    binding_index = next(i for i, line in enumerate(lines) if line.lstrip().startswith("git config core.sshCommand"))
    assert not lines[binding_index].startswith(" "), "the binding must run unconditionally, not inside if/else"


def test_canonicalization_binds_identity_files_under_home_without_removing_defaults() -> None:
    """Regression: the same `~`-expansion defect also governs ssh's default `IdentityFile` lookup.

    Real evidence (PRs #592, #553, #622, #693, #719, #722) showed that once the known_hosts binding
    let the fallback-runner fetch past host-key verification, it failed closed one layer deeper with
    `Permission denied (publickey)`. Confirmed directly: ssh's default `IdentityFile ~/.ssh/id_*`
    entries are `~`-expanded through the same password-database home as `UserKnownHostsFile`, not
    `$HOME` -- so a key provisioned at this job's `$HOME`-relative path (matching every other path
    this job already uses) would be invisible to ssh's own default identity search for the identical
    reason. This asserts the explicit, additive (never `IdentitiesOnly=yes`) binding is present, and
    that the diagnostic listing of `$HOME/.ssh` never reads or prints file contents.
    """
    import yaml

    root = Path(__file__).resolve().parents[1]
    path = root / ".github" / "workflows" / "hunter-canonicalization-auto.yml"
    workflow = yaml.safe_load(path.read_text())
    steps = [step for job in workflow["jobs"].values() for step in job.get("steps", [])]
    (provision,) = (s for s in steps if s.get("name") == "Provision GitHub SSH host key for canonicalization push")
    script = provision["run"]

    for name in ("id_ed25519", "id_rsa", "id_ecdsa"):
        assert f"-o IdentityFile=$HOME/.ssh/{name}" in script

    # Additive, not exclusive: never remove ssh's own other default identities (an agent, say).
    assert "-o IdentitiesOnly" not in script

    # The diagnostic lists the directory (filenames/permissions) -- it must never cat/read a file.
    assert 'ls -la "$HOME/.ssh"' in script
    for forbidden in ("cat ", "BEGIN", "PRIVATE KEY"):
        assert forbidden not in script


def test_governed_review_request_rejects_missing_issue_criteria(tmp_path: Path) -> None:
    """Never reuse inherited review claims when trusted Issue evidence is empty."""

    class MissingCriteriaRun:
        def __call__(self, command: list[str]) -> subprocess.CompletedProcess[str]:
            assert command[:3] == ["gh", "issue", "view"]
            return subprocess.CompletedProcess(command, 0, stdout="## Acceptance Criteria\n", stderr="")

    with pytest.raises(candidate_pr.CanonicalizationCandidatePrError, match="no verifiable acceptance criteria"):
        candidate_pr._write_governed_review_request(MissingCriteriaRun(), tmp_path, BASE)


def test_candidate_review_request_binds_real_issue_and_never_reuses_603(origin_repo: Path, tmp_path: Path) -> None:
    recorder = RecordingRun()
    candidate_pr.propose(
        pr=301,
        head=HEAD,
        base=BASE,
        observations=[_observation(301)],
        repo=str(origin_repo),
        repo_root=tmp_path / "seed",
        run=recorder,
    )
    raw = subprocess.run(
        ["git", "show", f"{_generation(origin_repo)}:.hunter/pre-ready-hostile-review.json"],
        cwd=origin_repo,
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    document = json.loads(raw)
    assert document["claims"]["issue"] == candidate_pr.GOVERNING_ISSUE == "532"
    assert document["claims"]["acceptance_criteria"]
    assert document["review_request"]["claims_id"] == document["review_id"]


def test_squash_merged_branch_cannot_be_reopened_as_orphan(origin_repo: Path, tmp_path: Path) -> None:
    """Squash merge breaks ancestry; identical knowledge content is not a new PR."""
    recorder = RecordingRun(existing_pr=None)
    candidate_pr.propose(
        pr=901,
        head=HEAD,
        base=BASE,
        observations=[_observation(901)],
        repo=str(origin_repo),
        repo_root=tmp_path / "seed",
        run=recorder,
    )
    # Reproduce a squash merge: copy only governed knowledge content onto main.
    seed = tmp_path / "seed"
    subprocess.run(
        ["git", "fetch", str(origin_repo), _generation(origin_repo)], cwd=seed, check=True, capture_output=True
    )
    subprocess.run(
        [
            "git",
            "checkout",
            "FETCH_HEAD",
            "--",
            candidate_pr.REGISTRY_RELATIVE_PATH,
            candidate_pr.DISPOSITIONS_RELATIVE_PATH,
        ],
        cwd=seed,
        check=True,
        capture_output=True,
    )
    subprocess.run(["git", "commit", "-m", "squash knowledge candidate"], cwd=seed, check=True, capture_output=True)
    subprocess.run(["git", "push", "origin", "main"], cwd=seed, check=True, capture_output=True)
    recovery = RecordingRun(existing_pr=None)
    result = candidate_pr.propose(
        pr=901,
        head=HEAD,
        base=BASE,
        observations=[_observation(901)],
        repo=str(origin_repo),
        repo_root=seed,
        run=recovery,
    )
    assert "NO-OP" in result
    assert recovery.pr_create_calls == 0


def test_recovery_ignores_main_only_nonknowledge_changes(origin_repo: Path, tmp_path: Path) -> None:
    """Codex PR #611: new main code changes must not poison orphan recovery."""
    seed = tmp_path / "seed"
    recorder = RecordingRun(existing_pr=None)
    candidate_pr.propose(
        pr=901,
        head=HEAD,
        base=BASE,
        observations=[_observation(901)],
        repo=str(origin_repo),
        repo_root=seed,
        run=recorder,
    )
    (seed / "unrelated-main-change.txt").write_text("unrelated merged change\n")
    subprocess.run(["git", "add", "unrelated-main-change.txt"], cwd=seed, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "unrelated main change"], cwd=seed, check=True, capture_output=True)
    subprocess.run(["git", "push", "origin", "main"], cwd=seed, check=True, capture_output=True)
    recovery = RecordingRun(existing_pr=None)
    result = candidate_pr.propose(
        pr=901,
        head=HEAD,
        base=BASE,
        observations=[_observation(901)],
        repo=str(origin_repo),
        repo_root=seed,
        run=recovery,
    )
    assert "NO-OP" not in result
    assert recovery.pr_create_calls == 1


def test_automatic_canonicalization_proposal_has_read_only_graphql_auth() -> None:
    """The trusted proposal step must authenticate gh GraphQL without granting write scope."""
    import yaml

    path = Path(__file__).resolve().parents[1] / ".github/workflows/hunter-canonicalization-auto.yml"
    workflow = yaml.safe_load(path.read_text())
    job = workflow["jobs"]["canonicalize"]
    assert workflow["permissions"] == {"contents": "read", "pull-requests": "read"}
    assert "permissions" not in job
    steps = {step["name"]: step for step in job["steps"]}
    proposal = steps["Propose canonical knowledge when replayable evidence exists"]
    assert proposal["env"]["GH_TOKEN"] == "${{ github.token }}"
    assert "GITHUB_TOKEN" not in proposal["env"]
    assert "hunter_canonicalization_candidate_pr.py" in proposal["run"]
    assert "git@github.com:${REPOSITORY}.git" in proposal["run"]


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
    recorder = RecordingRun(existing_pr=None)
    result = candidate_pr.propose(
        pr=901,
        head=HEAD,
        base=BASE,
        observations=[_observation(901)],
        repo=str(origin_repo),
        repo_root=tmp_path / "seed",
        run=recorder,
    )
    assert "OPENED" in result
    pushes = [call for call in recorder.calls if call[:1] == ["git"] and "push" in call]
    assert len(pushes) == 1
    assert all(not arg.startswith("--force") for arg in pushes[0])
    assert pushes[0][-1].startswith("HEAD:refs/heads/fix/hunter-canonicalization-")


def test_candidate_reuses_existing_active_generation(origin_repo: Path, tmp_path: Path) -> None:
    first = RecordingRun()
    candidate_pr.propose(
        pr=901,
        head=HEAD,
        base=BASE,
        observations=[_observation(901)],
        repo=str(origin_repo),
        repo_root=tmp_path / "seed",
        run=first,
    )
    second = RecordingRun(existing_pr=42)
    second.active_branch = _generation(origin_repo)
    result = candidate_pr.propose(
        pr=902,
        head=HEAD,
        base=BASE,
        observations=[_observation(902, regression_test="test_compute_plan_noop_for_non_confirmed_observation")],
        repo=str(origin_repo),
        repo_root=tmp_path / "seed",
        run=second,
    )
    assert "UPDATED" in result
    assert "#42" in result
    assert second.pr_create_calls == 0


def test_generation_discovery_recovers_orphan_after_main_moves(origin_repo: Path, tmp_path: Path) -> None:
    first = RecordingRun()
    first.fail_pr_create = True
    with pytest.raises(candidate_pr.CanonicalizationCandidatePrError):
        candidate_pr.propose(
            pr=941,
            head=HEAD,
            base=BASE,
            observations=[_observation(941)],
            repo=str(origin_repo),
            repo_root=tmp_path / "seed",
            run=first,
        )
    old_branch = _generation(origin_repo)
    _git(["checkout", "-q", "main"], cwd=tmp_path / "seed")
    _git(["commit", "--allow-empty", "-m", "main moved"], cwd=tmp_path / "seed")
    _git(["push", "-q", "origin", "main"], cwd=tmp_path / "seed")
    second = RecordingRun()
    result = candidate_pr.propose(
        pr=942,
        head=HEAD,
        base=BASE,
        observations=[_observation(942)],
        repo=str(origin_repo),
        repo_root=tmp_path / "seed",
        run=second,
    )
    assert "OPENED" in result
    pushes = [call for call in second.calls if call[:1] == ["git"] and "push" in call]
    assert pushes[0][-1] == "HEAD:refs/heads/" + old_branch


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
    """A selector name in registry data is not executable evidence."""
    seed = tmp_path / "seed"
    _git(["rm", "tests/test_issue_575_preventive_obligations.py"], cwd=seed)
    _git(["commit", "-qm", "remove mandatory committed selector"], cwd=seed)
    _git(["push", "-q", "origin", "main"], cwd=seed)
    recorder = RecordingRun()
    with pytest.raises(candidate_pr.CanonicalizationCandidatePrError, match="preventive.*(missing|failed|blocked)"):
        candidate_pr.propose(
            pr=990,
            head=HEAD,
            base=BASE,
            observations=[_observation(990)],
            repo=str(origin_repo),
            repo_root=tmp_path / "seed",
            run=recorder,
        )
    assert not any("push" in call for call in recorder.calls)
    assert recorder.pr_create_calls == 0


def test_propose_accepts_registry_extension_sharing_preventive_family(origin_repo, tmp_path):
    """A second valid obligation in one family must not break candidate production."""
    seed = tmp_path / "seed"
    path = seed / "docs/DEFECT_REGISTRY.json"
    registry = json.loads(path.read_text())
    original = next(o for o in registry["preventive_obligations"] if o["id"] == "PO-794-REGISTRY-EXTENSION")
    registry["preventive_obligations"].append(
        {
            **original,
            "id": "PO-900-SHARED-FAMILY",
            "selectors": [
                "tests/test_hunter_ci_impact.py::test_consumer_selectors_require_safe_committed_family_evidence"
            ],
        }
    )
    path.write_text(json.dumps(registry))
    _git(["add", "."], cwd=seed)
    _git(["commit", "-qm", "valid shared-family obligation extension"], cwd=seed)
    _git(["push", "-q", "origin", "main"], cwd=seed)
    recorder = RecordingRun()
    result = candidate_pr.propose(
        pr=991,
        head=HEAD,
        base=BASE,
        observations=[_observation(991)],
        repo=str(origin_repo),
        repo_root=seed,
        run=recorder,
    )
    assert "OPENED" in result
    assert recorder.pr_create_calls == 1
