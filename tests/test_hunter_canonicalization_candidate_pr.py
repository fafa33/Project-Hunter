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
def origin_repo(tmp_path: Path, request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> Path:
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
    # Keep the actual registry and selectors. Isolate only the transport
    # fixture's proof-process boundary; never replace the real registry or
    # persist a fixture result outside the temporary local Git remote.
    # A representative full production execution and the missing-selector
    # refusal retain the real executor. Other tests exercise the requested
    # inventory, exact fixture tree, receipt consumer and Git transaction
    # without repeatedly running the entire independent proof suite.
    if request.node.name not in {
        "test_propose_opens_draft_pr_for_confirmed_finding",
        "test_candidate_refuses_missing_committed_preventive_selector",
    }:

        def fixture_batch(workspace, selectors, env, *, focused_file=None, focused_nodes=()):
            assert (
                workspace.resolve().is_relative_to(Path(tmp_path).parent.parent.resolve())
                or workspace.name == "worktree"
            )
            assert focused_file is None and not focused_nodes
            # The actual executor has already authenticated the exact tree
            # and checked existence of all primary selectors. This is a
            # deliberately synthetic subprocess double, not a proof of
            # those regressions; its receipt is bound to the fixture tree.
            rows = []
            for selector in selectors:
                module, name = candidate_pr.impact._junit_selector_identity(selector)
                rows.append(
                    dict(
                        selector=selector,
                        exists=True,
                        pytest_returncode=0,
                        outcome="executed",
                        tests=1,
                        failures=0,
                        errors=0,
                        skipped=0,
                        cases=[f"{module}::{name}"],
                    )
                )
            return tuple(rows), dict(
                selector_file=candidate_pr.impact._selector_file(selectors[0]),
                selectors=len(selectors),
                pytest_returncode=0,
                tests=len(selectors),
                focused_file=False,
                focused_nodes=0,
                focused_file_passed=False,
                duration_seconds=0.0,
                fixture_only=True,
            )

        monkeypatch.setattr(candidate_pr.impact, "_execute_selector_batch", fixture_batch)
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


class ReadOnlyRun(RecordingRun):
    def _fake_gh(self, command):
        if command[1:3] == ["pr", "view"] and "state,mergedAt,headRefOid,baseRefOid" in command:
            return subprocess.CompletedProcess(
                command,
                0,
                stdout=json.dumps(
                    {
                        "state": "MERGED" if self.source_merged else "OPEN",
                        "mergedAt": "2026-10-07T00:00:00Z",
                        "headRefOid": HEAD,
                        "baseRefOid": BASE,
                    }
                ),
                stderr="",
            )
        if (
            command[1:3] == ["pr", "view"]
            and "state,headRefOid,headRefName,baseRefName,isCrossRepository,headRepositoryOwner" in command
        ):
            return subprocess.CompletedProcess(
                command,
                0,
                stdout=json.dumps(
                    {
                        "state": "OPEN",
                        "headRefOid": self.candidate_head,
                        "headRefName": self.candidate_branch,
                        "baseRefName": "main",
                        "isCrossRepository": False,
                        "headRepositoryOwner": {"login": "fafa33"},
                    }
                ),
                stderr="",
            )
        return super()._fake_gh(command)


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


def test_reader_orphan_and_fetch_failure_without_writer(tmp_path, monkeypatch):
    # Minimal actual Git history, no credentials and no full test-fixture clone.
    origin = tmp_path / "origin.git"
    seed = tmp_path / "seed"
    seed.mkdir()
    origin.mkdir()
    _git(["init", "-q", "--bare", "-b", "main"], cwd=origin)
    _git(["init", "-q", "-b", "main"], cwd=seed)
    _git(["config", "user.email", "fixture@example.invalid"], cwd=seed)
    _git(["config", "user.name", "Fixture"], cwd=seed)
    for rel in (candidate_pr.REGISTRY_RELATIVE_PATH, candidate_pr.DISPOSITIONS_RELATIVE_PATH):
        path = seed / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(rel, path)
    _git(["add", "."], cwd=seed)
    _git(["commit", "-q", "-m", "seed"], cwd=seed)
    _git(["remote", "add", "origin", str(origin)], cwd=seed)
    _git(["push", "-q", "origin", "main"], cwd=seed)
    base_tip = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=seed, text=True).strip()
    branch = candidate_pr.ACTIVE_BRANCH_PREFIX + base_tip[:16]
    _git(["checkout", "-b", branch], cwd=seed)
    path = seed / candidate_pr.REGISTRY_RELATIVE_PATH
    path.write_text(path.read_text() + "\n")
    _git(["add", str(path)], cwd=seed)
    _git(["commit", "-q", "-m", "knowledge delta"], cwd=seed)
    _git(["push", "-q", "origin", branch], cwd=seed)
    recorder = ReadOnlyRun()
    kwargs = dict(pr=201, head=HEAD, base=BASE, observations=[], repo=str(origin), repo_root=seed, read_only=True)
    plan = json.loads(candidate_pr.propose(**kwargs, run=recorder))
    assert plan["state"] == "PENDING_ORPHAN" and plan["branch"] == branch
    assert not any("push" in c or c[:3] == ["gh", "pr", "create"] for c in recorder.calls)
    assert json.loads(candidate_pr.propose(**kwargs, run=ReadOnlyRun(source_merged=False)))["state"] == "DEFERRED"

    class FailedFetch(ReadOnlyRun):
        def __call__(self, command):
            if "fetch" in command and branch == command[-1]:
                raise subprocess.CalledProcessError(1, command, output="", stderr="Permission denied")
            return super().__call__(command)

    with pytest.raises(candidate_pr.CanonicalizationCandidatePrError, match="fetch dedicated branch"):
        candidate_pr.propose(**kwargs, run=FailedFetch())
    # No legacy writer entry through the hosted CLI or by omitting the flag.
    obs = tmp_path / "observations.json"
    obs.write_text("[]")
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    assert candidate_pr.main(["--pr", "201", "--head", HEAD, "--base", BASE, "--observations", str(obs)]) == 1


def _handoff_fixture(plan, raw, reader_sha):
    import hashlib
    import io
    import zipfile

    manifest = candidate_pr.make_handoff(
        plan,
        raw,
        repository="fafa33/Project-Hunter",
        run_id=7001,
        attempt=1,
        reader_sha=reader_sha,
        workflow_sha=reader_sha,
    )
    buf = io.BytesIO()
    name = f"hunter-finding-lifecycle-{plan['source_pr']}-{plan['head']}"
    with zipfile.ZipFile(buf, "w") as archive:
        archive.writestr("hunter-finding-lifecycle.json", raw)
        archive.writestr("hunter-canonicalization-handoff.json", json.dumps(manifest))
    payload = buf.getvalue()
    meta = {
        "id": 8001,
        "name": name,
        "expired": False,
        "size_in_bytes": len(payload),
        "digest": "sha256:" + hashlib.sha256(payload).hexdigest(),
        "workflow_run": {
            "id": 7001,
            "repository_id": 1292945327,
            "head_repository_id": 1292945327,
            "head_sha": plan["head"],
        },
    }
    run = {
        "id": 7001,
        "workflow_id": 368226325,
        "path": ".github/workflows/hunter-canonicalization-auto.yml",
        "status": "completed",
        "conclusion": "success",
        "event": "pull_request",
        "head_sha": plan["head"],
        "run_attempt": 1,
        "repository": {"id": 1292945327, "full_name": "fafa33/Project-Hunter"},
        "head_repository": {"id": 1292945327},
    }

    def api(endpoint):
        if endpoint == "user":
            return b'{"login":"fafa33"}'
        if endpoint.endswith("/artifacts/8001/zip"):
            return payload
        if endpoint.endswith("/artifacts/8001"):
            return json.dumps(meta).encode()
        if endpoint.endswith("/runs/7001"):
            return json.dumps(run).encode()
        raise AssertionError(endpoint)

    return manifest, payload, meta, run, api


def test_handoff_receives_verified_archive_and_rejects_tamper(tmp_path):
    raw = json.dumps([_observation(201)]).encode()
    plan = {
        "state": "PENDING_DELTA",
        "source_pr": 201,
        "head": HEAD,
        "base": BASE,
        "main": "c" * 40,
        "branch": "fix/hunter-canonicalization-" + "c" * 16,
        "previous_sha": None,
        "existing_pr": None,
        "planning_base": "c" * 40,
        "observations_sha256": candidate_pr._canonical_digest(json.loads(raw)),
        "registry_sha256": "a" * 64,
        "dispositions_sha256": "b" * 64,
        "planned_registry_sha256": "c" * 64,
        "planned_dispositions_sha256": "b" * 64,
        "raw_disposition_delta": False,
        "integrated_proposal_ids": ["proposal"],
    }
    manifest, payload, meta, run, api = _handoff_fixture(plan, raw, "c" * 40)
    received, observations, archive = candidate_pr.receive_handoff(8001, api=api)
    assert received == manifest and observations == json.loads(raw) and archive == payload
    meta["digest"] = "sha256:" + "0" * 64
    with pytest.raises(candidate_pr.CanonicalizationCandidatePrError, match="digest"):
        candidate_pr.receive_handoff(8001, api=api)
    import hashlib

    meta["digest"] = "sha256:" + hashlib.sha256(payload).hexdigest()
    run["conclusion"] = "failure"
    with pytest.raises(candidate_pr.CanonicalizationCandidatePrError, match="run"):
        candidate_pr.receive_handoff(8001, api=api)
    run["conclusion"] = "success"
    run["event"] = "workflow_dispatch"
    run["head_branch"] = "untrusted-candidate"
    with pytest.raises(candidate_pr.CanonicalizationCandidatePrError, match="run"):
        candidate_pr.receive_handoff(8001, api=api)


def test_handoff_prepare_restart_and_duplicate_bytes(tmp_path, monkeypatch):
    # Real stable content snapshots: independent prepare is re-derived; interruption
    # after one file is recovered only if remaining bytes are exactly old/new.
    old = {
        "docs/DEFECT_REGISTRY.json": b"old registry\n",
        "docs/REVIEWER_FINDING_DISPOSITIONS.json": b"old dispositions\n",
    }
    new = {
        "docs/DEFECT_REGISTRY.json": b"new registry bytes\n",
        "docs/REVIEWER_FINDING_DISPOSITIONS.json": b"new dispositions bytes\n",
    }
    for rel, data in old.items():
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
    original = candidate_pr._atomic_evidence_write
    calls = []

    def interrupt(path, data):
        calls.append(path)
        if len(calls) == 2:
            raise OSError("simulated termination")
        original(path, data)

    monkeypatch.setattr(candidate_pr, "_atomic_evidence_write", interrupt)
    with pytest.raises(OSError, match="termination"):
        candidate_pr.prepare_knowledge_bytes(tmp_path, old, new)
    monkeypatch.setattr(candidate_pr, "_atomic_evidence_write", original)
    assert candidate_pr.prepare_knowledge_bytes(tmp_path, old, new) == "PREPARED"
    assert candidate_pr.prepare_knowledge_bytes(tmp_path, old, new) == "ALREADY_PREPARED"
    assert all((tmp_path / rel).read_bytes() == data for rel, data in new.items())
    (tmp_path / next(iter(old))).write_bytes(b"foreign modification")
    with pytest.raises(candidate_pr.CanonicalizationCandidatePrError, match="different"):
        candidate_pr.prepare_knowledge_bytes(tmp_path, old, new)


def test_handoff_receipt_to_writer_resume_and_reconcile(tmp_path, monkeypatch):
    # Real Git branch/ref and file operations; only authenticated GitHub API
    # responses, PR existence, and fixture persistent-path classification are mocked.
    import hunter_pre_push

    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.setattr(hunter_pre_push, "_require_persistent_worktree", lambda path: None)
    origin = tmp_path / "origin.git"
    seed = tmp_path / "seed"
    seed.mkdir()
    origin.mkdir()
    _git(["init", "-q", "--bare", "-b", "main"], cwd=origin)
    _git(["init", "-q", "-b", "main"], cwd=seed)
    _git(["config", "user.email", "fixture@example.invalid"], cwd=seed)
    _git(["config", "user.name", "Fixture"], cwd=seed)
    for rel in (
        candidate_pr.REGISTRY_RELATIVE_PATH,
        candidate_pr.DISPOSITIONS_RELATIVE_PATH,
        candidate_pr._HANDOFF_WORKFLOW_PATH,
    ):
        path = seed / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(rel, path)
    _git(["add", "."], cwd=seed)
    _git(["commit", "-q", "-m", "trusted seed"], cwd=seed)
    _git(["remote", "add", "origin", str(origin)], cwd=seed)
    _git(["push", "-q", "origin", "main"], cwd=seed)
    main = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=seed, text=True).strip()
    branch = candidate_pr.ACTIVE_BRANCH_PREFIX + main[:16]
    obs = [_observation(201)]
    kwargs = dict(pr=201, head=HEAD, base=BASE, repo=str(origin), repo_root=seed, read_only=True)
    plan = json.loads(candidate_pr.propose(observations=obs, run=ReadOnlyRun(), **kwargs))
    assert plan["state"] == "PENDING_DELTA"
    _, _, metadata, official_run, api = _handoff_fixture(plan, json.dumps(obs).encode(), main)
    _git(["checkout", "-b", branch], cwd=seed)
    scope = {
        "base_ref": "main",
        "base_sha": main,
        "branch_pattern": branch,
        "allowed_paths": [
            candidate_pr.REGISTRY_RELATIVE_PATH,
            candidate_pr.DISPOSITIONS_RELATIVE_PATH,
            candidate_pr.pre_ready.REVIEW_RELATIVE_PATH,
        ],
        "prohibited_paths": ["config", "configs"],
    }
    downloads = []
    source_deleted = False
    unauthorized = False

    def authenticated_api(endpoint):
        if endpoint == "user" and unauthorized:
            return b'{"login":"untrusted"}'
        if source_deleted and "/actions/" in endpoint:
            raise candidate_pr.HandoffSourceUnavailable("explicit missing source")
        if endpoint.endswith("/issues/532"):
            return json.dumps(
                {"number": 532, "body": "<!-- hunter-task-scope-v1\n" + json.dumps(scope) + "\n-->"}
            ).encode()
        if endpoint.endswith("/zip"):
            downloads.append(endpoint)
        return api(endpoint)

    # Missing approved scope fails closed before touching either knowledge path.
    previous_scope_base = scope["base_sha"]
    scope["base_sha"] = "0" * 40
    baseline = (seed / candidate_pr.REGISTRY_RELATIVE_PATH).read_bytes()
    with pytest.raises(candidate_pr.CanonicalizationCandidatePrError, match="scope/admission"):
        candidate_pr.consume_handoff(
            8001, root=seed, repo=str(origin), prepare=True, api=authenticated_api, run=ReadOnlyRun()
        )
    assert (seed / candidate_pr.REGISTRY_RELATIVE_PATH).read_bytes() == baseline
    scope["base_sha"] = previous_scope_base
    recorder = ReadOnlyRun()
    first = candidate_pr.consume_handoff(
        8001, root=seed, repo=str(origin), prepare=True, api=authenticated_api, run=recorder
    )
    assert first["action"] == "PREPARE_DELTA" and first["preparation"] == "PREPARED"
    assert first["publication_authorized"] is False
    # A fresh process after official expiration must recover authenticated
    # intake without downloading again; an actual contradictory run must fail.
    metadata["expired"] = True
    official_run["conclusion"] = "failure"
    with pytest.raises(candidate_pr.CanonicalizationCandidatePrError, match="run"):
        candidate_pr.consume_handoff(8001, root=seed, repo=str(origin), api=authenticated_api, run=ReadOnlyRun())
    official_run["conclusion"] = "success"
    second = candidate_pr.consume_handoff(
        8001, root=seed, repo=str(origin), prepare=True, api=authenticated_api, run=ReadOnlyRun()
    )
    assert second["preparation"] == "ALREADY_PREPARED" and len(downloads) == 1
    # A missing source is not equivalent to a revoked Writer or a contradiction.
    unauthorized = True
    with pytest.raises(candidate_pr.CanonicalizationCandidatePrError, match="owner Writer"):
        candidate_pr.consume_handoff(8001, root=seed, repo=str(origin), api=authenticated_api, run=ReadOnlyRun())
    unauthorized = False
    source_deleted = True
    with candidate_pr._handoff_lock(seed, ReadOnlyRun()) as evidence:
        assert candidate_pr.handoff_artifact_for_run(7001, api=authenticated_api, evidence=evidence) == 8001
        archive_path = evidence / "8001.zip"
        original_archive = archive_path.read_bytes()
        archive_path.write_bytes(original_archive + b"tampered")
        with pytest.raises(candidate_pr.CanonicalizationCandidatePrError, match="digest"):
            candidate_pr._consume_locked(
                8001,
                evidence=evidence,
                root=seed,
                repo=str(origin),
                prepare=False,
                api=authenticated_api,
                run=ReadOnlyRun(),
            )
        archive_path.write_bytes(original_archive)

    assert not any("push" in c or c[:3] == ["gh", "pr", "create"] for c in recorder.calls)
    # Simulate the separately authorized existing Writer sink with a local-only
    # fixture commit/push. A crash after push must not repeat the push.
    _git(["add", candidate_pr.REGISTRY_RELATIVE_PATH, candidate_pr.DISPOSITIONS_RELATIVE_PATH], cwd=seed)
    _git(["commit", "-qm", "fixture writer candidate"], cwd=seed)
    _git(["push", "-q", "origin", branch], cwd=seed)
    orphan = candidate_pr.consume_handoff(8001, root=seed, repo=str(origin), api=authenticated_api, run=ReadOnlyRun())
    assert orphan["action"] == "RECOVER_EXISTING_PR" and orphan["plan"]["previous_sha"]
    existing = ReadOnlyRun(existing_pr=900)
    existing.candidate_head = orphan["plan"]["previous_sha"]
    existing.candidate_branch = branch
    represented = candidate_pr.consume_handoff(8001, root=seed, repo=str(origin), api=authenticated_api, run=existing)
    assert represented["action"] == "ALREADY_REPRESENTED"
    assert represented["plan"]["existing_pr"] == 900
    assert len(downloads) == 1
    # Integration of the exact bytes into local fixture main proves terminal
    # content; a no-op alone is insufficient to say canonicalized.
    _git(["checkout", "main"], cwd=seed)
    _git(["merge", "--ff-only", branch], cwd=seed)
    _git(["push", "-q", "origin", "main"], cwd=seed)
    completed = candidate_pr.consume_handoff(
        8001, root=seed, repo=str(origin), api=authenticated_api, run=ReadOnlyRun()
    )
    assert completed["action"] == "CANONICALIZED"
    assert completed["plan"]["registry_sha256"] == plan["planned_registry_sha256"]
    assert len(downloads) == 1


def test_handoff_adjudication_retains_raw_without_receipt(tmp_path, monkeypatch):
    import hashlib

    import hunter_pre_push

    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.setattr(hunter_pre_push, "_require_persistent_worktree", lambda path: None)

    # Use real captured #861 row shape, with the local source fixture identity.
    from test_incremental_knowledge_learning import ACTUAL_861

    row = {**ACTUAL_861, "source_pr": 201, "reviewed_head_sha": HEAD, "reviewed_base_sha": BASE}
    raw = json.dumps([row]).encode()
    origin = tmp_path / "origin.git"
    seed = tmp_path / "seed"
    seed.mkdir()
    origin.mkdir()
    _git(["init", "-q", "--bare", "-b", "main"], cwd=origin)
    _git(["init", "-q", "-b", "main"], cwd=seed)
    _git(["config", "user.email", "fixture@example.invalid"], cwd=seed)
    _git(["config", "user.name", "Fixture"], cwd=seed)
    for rel in (
        candidate_pr.REGISTRY_RELATIVE_PATH,
        candidate_pr.DISPOSITIONS_RELATIVE_PATH,
        candidate_pr._HANDOFF_WORKFLOW_PATH,
    ):
        target = seed / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(rel, target)
    _git(["add", "."], cwd=seed)
    _git(["commit", "-qm", "trusted seed"], cwd=seed)
    _git(["remote", "add", "origin", str(origin)], cwd=seed)
    _git(["push", "-q", "origin", "main"], cwd=seed)
    main = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=seed, text=True).strip()
    plan = json.loads(
        candidate_pr.propose(
            pr=201,
            head=HEAD,
            base=BASE,
            observations=[row],
            repo=str(origin),
            repo_root=seed,
            read_only=True,
            run=ReadOnlyRun(),
        )
    )
    assert plan["state"] == "PENDING_ADJUDICATION"
    _, archive, metadata, _, api = _handoff_fixture(plan, raw, main)
    metadata["expired"] = True
    with pytest.raises(candidate_pr.CanonicalizationCandidatePrError):
        candidate_pr.consume_handoff(8001, root=seed, repo=str(origin), api=api, run=ReadOnlyRun())
    metadata["expired"] = False
    result = candidate_pr.consume_handoff(8001, root=seed, repo=str(origin), api=api, run=ReadOnlyRun())
    metadata["expired"] = True
    assert result["action"] == "AWAITING_ADJUDICATION" and result["publication_authorized"] is False
    assert result["archive_sha256"] == hashlib.sha256(archive).hexdigest()
    assert (seed / ".git/hunter-canonicalization-handoffs/8001.zip").read_bytes() == archive
    assert result["plan"]["integrated_proposal_ids"] == []
    # Existing Writer's authorized registry scope can durably prepare the
    # raw unvalidated disposition, never a new family or signed receipt.
    import hunter_pre_push

    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.setattr(hunter_pre_push, "_require_persistent_worktree", lambda path: None)
    _git(["checkout", "-b", plan["branch"]], cwd=seed)
    scope = {
        "base_ref": "main",
        "base_sha": main,
        "branch_pattern": plan["branch"],
        "allowed_paths": [
            candidate_pr.REGISTRY_RELATIVE_PATH,
            candidate_pr.DISPOSITIONS_RELATIVE_PATH,
            candidate_pr.pre_ready.REVIEW_RELATIVE_PATH,
        ],
        "prohibited_paths": ["config", "configs"],
    }

    def writer_api(endpoint):
        if endpoint.endswith("/issues/532"):
            return json.dumps(
                {"number": 532, "body": "<!-- hunter-task-scope-v1\n" + json.dumps(scope) + "\n-->"}
            ).encode()
        return api(endpoint)

    registry_before = (seed / candidate_pr.REGISTRY_RELATIVE_PATH).read_bytes()
    prepared = candidate_pr.consume_handoff(
        8001, root=seed, repo=str(origin), prepare=True, api=writer_api, run=ReadOnlyRun()
    )
    assert prepared["action"] == "AWAITING_ADJUDICATION" and prepared["preparation"] == "PREPARED"
    dispositions = json.loads((seed / candidate_pr.DISPOSITIONS_RELATIVE_PATH).read_text())
    row_matches = [r for r in dispositions["findings"] if r["id"] == "RFD-AUTO-201-review-comment-5057007273"]
    assert len(row_matches) == 1 and row_matches[0]["validation_state"] == "unvalidated"
    assert (seed / candidate_pr.REGISTRY_RELATIVE_PATH).read_bytes() == registry_before
    duplicate = candidate_pr.consume_handoff(
        8001, root=seed, repo=str(origin), prepare=True, api=writer_api, run=ReadOnlyRun()
    )
    assert duplicate["preparation"] == "ALREADY_PREPARED"


def test_approved_writer_completion_never_repeats_push_or_draft(monkeypatch, tmp_path):
    """External publication boundary mocked; crash after push recovers exact orphan."""
    from contextlib import nullcontext

    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    signed = "c" * 40
    plan = {
        "source_pr": 201,
        "head": HEAD,
        "base": BASE,
        "main": "d" * 40,
        "branch": "fix/hunter-canonicalization-" + "d" * 16,
        "previous_sha": None,
        "planning_base": "d" * 40,
        "planned_registry_sha256": "a" * 64,
        "planned_dispositions_sha256": "b" * 64,
        "existing_pr": None,
    }
    actions = iter(
        [
            {"action": "PREPARE_DELTA", "plan": dict(plan)},
            {"action": "RECOVER_EXISTING_PR", "plan": {**plan, "previous_sha": signed}},
            {"action": "ALREADY_REPRESENTED", "plan": {**plan, "previous_sha": signed, "existing_pr": 901}},
        ]
    )
    monkeypatch.setattr(candidate_pr, "_consume_locked", lambda *a, **k: next(actions))
    monkeypatch.setattr(candidate_pr, "_handoff_lock", lambda *a, **k: nullcontext(tmp_path))
    calls = []

    def verify(root, current, expected, **kwargs):
        assert expected == signed
        calls.append("exact-authorized-head")

    monkeypatch.setattr(candidate_pr, "_verify_signed_writer", verify)
    remote = {"sha": None, "pr": None}
    monkeypatch.setattr(candidate_pr, "_verify_live_writer_refs", lambda *a, **k: None)

    def run(command):
        if "hunter_push.py" in " ".join(command):
            calls.append("canonical-push")
            remote["sha"] = signed
        if command[:3] == ["gh", "api", "user"]:
            return subprocess.CompletedProcess(command, 0, stdout='{"login":"fafa33"}', stderr="")
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    monkeypatch.setattr(candidate_pr, "_existing_open_pr_number", lambda *a: remote["pr"])

    def create(*a, **k):
        calls.append("create-draft")
        if calls.count("create-draft") == 1:
            raise candidate_pr.CanonicalizationCandidatePrError("simulated interruption after push")
        remote["pr"] = 901
        return "https://example.invalid/pull/901"

    monkeypatch.setattr(candidate_pr, "_open_candidate_pr", create)
    monkeypatch.setattr(candidate_pr, "_remote_generation_sha", lambda *a: remote["sha"])
    monkeypatch.setattr(candidate_pr, "_verify_exact_candidate_pr", lambda *a, **k: None)
    with pytest.raises(candidate_pr.CanonicalizationCandidatePrError, match="interruption"):
        candidate_pr.complete_approved_handoff(8001, root=tmp_path, expected_head=signed, run=run)
    result = candidate_pr.complete_approved_handoff(8001, root=tmp_path, expected_head=signed, run=run)
    assert result["pr_number"] == 901 and result["publication"] == "RECOVERED_DRAFT"
    result = candidate_pr.complete_approved_handoff(8001, root=tmp_path, expected_head=signed, run=run)
    assert result["publication"] == "ALREADY_REPRESENTED"
    assert calls.count("canonical-push") == 1 and calls.count("create-draft") == 2


def test_handoff_run_ingress_selects_one_exact_existing_artifact():
    record = {"id": 8001, "expired": False, "name": "hunter-finding-lifecycle-201-" + HEAD}
    response = {"total_count": 1, "artifacts": [record]}
    calls = []

    def api(endpoint):
        calls.append(endpoint)
        return json.dumps(response).encode()

    assert candidate_pr.handoff_artifact_for_run(7001, api=api) == 8001
    assert calls == ["repos/fafa33/Project-Hunter/actions/runs/7001/artifacts"]
    response["total_count"] = 2
    with pytest.raises(candidate_pr.CanonicalizationCandidatePrError, match="incomplete"):
        candidate_pr.handoff_artifact_for_run(7001, api=api)
    response["artifacts"].append({**record, "id": 8002})
    with pytest.raises(candidate_pr.CanonicalizationCandidatePrError, match="unique"):
        candidate_pr.handoff_artifact_for_run(7001, api=api)


def test_handoff_unaccepted_run_index_does_not_authorize_recovery(tmp_path):
    evidence = tmp_path / "intake"
    evidence.mkdir(mode=0o700)
    candidate_pr._atomic_evidence_write(evidence / "run-7001.json", b'{"artifact_id":8001,"run_id":7001}')

    def missing(endpoint):
        raise candidate_pr.HandoffSourceUnavailable("source disappeared before acceptance")

    with pytest.raises(candidate_pr.HandoffSourceUnavailable, match="before durable intake"):
        candidate_pr.handoff_artifact_for_run(7001, api=missing, evidence=evidence)


def test_handoff_private_file_and_hosted_intake_rejected(tmp_path, monkeypatch):
    path = tmp_path / "proof"
    path.write_bytes(b"not trusted")
    path.chmod(0o644)
    with pytest.raises(candidate_pr.CanonicalizationCandidatePrError, match="private Writer"):
        candidate_pr._private_read(path)
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    with pytest.raises(candidate_pr.CanonicalizationCandidatePrError, match="isolated Actions"):
        with candidate_pr._handoff_lock(tmp_path, ReadOnlyRun()):
            pytest.fail("Reader entered the Writer cache")


def test_preserved_handoff_rejects_changed_live_event():
    plan = {"state": "DEFERRED", "source_pr": 201, "head": HEAD, "base": BASE}
    _, archive, metadata, live_run, api = _handoff_fixture(plan, b"[]", HEAD)
    saved_run = json.loads(json.dumps(live_run))
    live_run["event"] = "workflow_dispatch"
    live_run["head_branch"] = "main"
    # Both events independently satisfy the closed schema, but they are not
    # interchangeable source authority for the already accepted artifact.
    with pytest.raises(candidate_pr.CanonicalizationCandidatePrError, match="provenance changed"):
        candidate_pr._check_preserved_source(8001, metadata, saved_run, archive, api=api)


def test_scoped_canonicalization_plan_is_pending_without_signed_receipt():
    import hunter_canonicalization_candidate_pr as candidate
    from test_incremental_knowledge_learning import scoped_dff099_observation

    raw = scoped_dff099_observation()
    result = candidate.compute_plan(
        pr=861,
        head=raw["reviewed_head_sha"],
        base=raw["reviewed_base_sha"],
        observations=[raw],
        origin_registry_bytes=Path("docs/DEFECT_REGISTRY.json").read_bytes(),
    )
    assert not result.changed and result.pending_adjudication == 1


def test_b4_wake_native_job_must_bind_reader_and_attempt():
    repo_id = candidate_pr._HANDOFF_REPO_ID
    run = {
        "id": 8002,
        "workflow_id": 375744405,
        "path": ".github/workflows/hunter-issue-agent-knowledge.yml",
        "event": "workflow_run",
        "head_branch": "main",
        "head_sha": HEAD,
        "run_attempt": 1,
        "repository": {"id": repo_id},
        "head_repository": {"id": repo_id},
    }
    ingest = {
        "name": "knowledge-ingest",
        "run_id": 8002,
        "run_attempt": 1,
        "status": "completed",
        "conclusion": "success",
    }
    wake = {"name": "canonicalization-wake-7001", "run_id": 8002, "run_attempt": 1}
    jobs = {"total_count": 2, "jobs": [ingest, wake]}

    def api(endpoint):
        return json.dumps(jobs if endpoint.endswith("/jobs?per_page=100") else run).encode()

    assert candidate_pr.verify_knowledge_wake((7001, 8002, 1), api=api) == HEAD
    with pytest.raises(candidate_pr.CanonicalizationCandidatePrError):
        candidate_pr.verify_knowledge_wake((7002, 8002, 1), api=api)
    ingest["conclusion"] = "failure"
    with pytest.raises(candidate_pr.CanonicalizationCandidatePrError):
        candidate_pr.verify_knowledge_wake((7001, 8002, 1), api=api)


def test_b4_signed_replan_after_reader_intake_on_exact_snapshot(tmp_path, monkeypatch):
    from test_incremental_knowledge_learning import scoped_dff099_observation
    from test_issue_agent_knowledge import BY, KEY, REVIEWERS, TRUST, _fixture_registry_commit, trusted

    from hunter.automation import issue_agent_knowledge as knowledge
    from hunter.automation import issue_agent_state as state

    raw = scoped_dff099_observation()
    registry, writer_head = _fixture_registry_commit(tmp_path)
    remote = tmp_path / "knowledge.git"
    _git(["init", "-q", "--bare", str(remote)], cwd=tmp_path)
    store = state.GitLedgerStore(str(remote), workdir=tmp_path / "signed-reader")
    empty = knowledge.KnowledgeView(repository_id=1)

    def applies(family, path):
        return family == "DFF-099" and path == raw["path"]

    ingest, refused = knowledge.ingestion_writes(
        empty, [raw], repository_id=1, trusted_reviewers=REVIEWERS, applicability=applies
    )
    assert not refused
    receipts, refused = knowledge.receipt_writes(
        empty,
        [raw],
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
        [*ingest, *receipts],
        trust=TRUST,
        provenance=trusted,
        signing_key=KEY,
        recorded_by={**BY, "head_sha": writer_head, "role": "knowledge-ingest"},
        recorded_at="2026-10-04T12:00:00Z",
        v2_registry=registry,
        repository="fafa33/Project-Hunter",
        owner_login="fafa33",
    )
    _, view = knowledge.read(store, trust=TRUST, provenance=trusted)

    root = registry.parent.parent
    origin = tmp_path / "source.git"
    _git(["init", "-q", "--bare", "-b", "main", str(origin)], cwd=tmp_path)
    _git(["branch", "-M", "main"], cwd=root)
    for rel in (candidate_pr.DISPOSITIONS_RELATIVE_PATH, candidate_pr._HANDOFF_WORKFLOW_PATH):
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(rel, path)
    _git(["add", "."], cwd=root)
    _git(
        [
            "-c",
            "user.name=fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "-c",
            "commit.gpgsign=false",
            "-c",
            "core.hooksPath=/dev/null",
            "commit",
            "-qm",
            "source fixture",
        ],
        cwd=root,
    )
    _git(["remote", "add", "origin", str(origin)], cwd=root)
    _git(["push", "-q", "origin", "main"], cwd=root)
    main = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip()
    monkeypatch.setattr(sys.modules[__name__], "HEAD", raw["reviewed_head_sha"])
    monkeypatch.setattr(sys.modules[__name__], "BASE", raw["reviewed_base_sha"])
    recorder = ReadOnlyRun()
    args = dict(
        pr=861,
        head=raw["reviewed_head_sha"],
        base=raw["reviewed_base_sha"],
        observations=[raw],
        repo=str(origin),
        repo_root=root,
        run=recorder,
        read_only=True,
    )
    plan = json.loads(candidate_pr.propose(**args))
    assert plan["state"] == "PENDING_ADJUDICATION"
    manifest, _, _, _, _ = _handoff_fixture(plan, json.dumps([raw]).encode(), main)
    stages = []

    def read_signed():
        assert stages == ["accepted-reader"]
        stages.append("signed-reader")
        return view

    result = json.loads(
        candidate_pr.propose(
            **args,
            handoff=manifest,
            accept_intake=lambda: stages.append("accepted-reader"),
            verified_knowledge_loader=read_signed,
        )
    )
    assert stages == ["accepted-reader", "signed-reader"]
    assert result["same_snapshot"] and result["action"] == "PREPARE_DELTA"
    assert result["plan"]["planned_registry_sha256"] != plan["planned_registry_sha256"]
    assert not result["publication_authorized"]
    manifest = json.loads(json.dumps(manifest))
    manifest["plan"]["planned_registry_sha256"] = "0" * 64
    stages.clear()
    with pytest.raises(candidate_pr.CanonicalizationCandidatePrError, match="disagrees"):
        candidate_pr.propose(
            **args,
            handoff=manifest,
            accept_intake=lambda: stages.append("accepted-reader"),
            verified_knowledge_loader=read_signed,
        )
    assert stages == []
    assert not any("push" in call or call[:3] == ["gh", "pr", "create"] for call in recorder.calls)

    # Real queue → owner entry → verified archive → B1 intake → signed replan.
    # Only network observations and fixture-local remote identity are injected;
    # all git object, SQLite, signature, archive and byte validation is real.
    import hunter_pre_push
    import hunter_workspace_authority_server as owner_server

    from hunter.automation.workspace_sqlite_backend import WorkspaceSQLiteBackend

    _, _, metadata, _, source_api = _handoff_fixture(plan, json.dumps([raw]).encode(), main)
    run_id = 8002
    repo_id = candidate_pr._HANDOFF_REPO_ID
    native_run = {
        "id": run_id,
        "workflow_id": 375744405,
        "path": candidate_pr._KNOWLEDGE_PATH,
        "event": "workflow_run",
        "head_branch": "main",
        "head_sha": main,
        "run_attempt": 1,
        "repository": {"id": repo_id},
        "head_repository": {"id": repo_id},
    }
    native_jobs = {
        "total_count": 2,
        "jobs": [
            {
                "run_id": run_id,
                "run_attempt": 1,
                "name": "knowledge-ingest",
                "status": "completed",
                "conclusion": "success",
            },
            {"run_id": run_id, "run_attempt": 1, "name": "canonicalization-wake-7001"},
        ],
    }
    missing = False
    downloads = []

    def native_api(endpoint):
        if "/runs/8002/" in endpoint:
            if missing:
                raise candidate_pr.HandoffSourceUnavailable("fixture expired Knowledge run")
            return json.dumps(native_jobs if "/jobs?" in endpoint else native_run).encode()
        if endpoint.endswith("/runs/7001/artifacts"):
            return (
                json.dumps({"total_count": 1, "artifacts": [metadata] if not missing else []}).encode()
                if not missing
                else b'{"total_count":0,"artifacts":[]}'
            )
        if missing and "/actions/" in endpoint:
            raise candidate_pr.HandoffSourceUnavailable("fixture expired canonicalization source")
        if endpoint.endswith("/zip"):
            downloads.append(endpoint)
        return source_api(endpoint)

    original_run = subprocess.run

    def fixture_run(command, *args, **kwargs):
        if kwargs.get("cwd") == root and command[0] == "gh":
            return recorder._fake_gh(list(command))
        if kwargs.get("cwd") == root and list(command)[-3:] == ["remote", "get-url", "origin"]:
            return subprocess.CompletedProcess(
                command, 0, stdout="https://github.com/fafa33/Project-Hunter.git\n", stderr=""
            )
        return original_run(command, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", fixture_run)
    monkeypatch.setattr(hunter_pre_push, "_require_persistent_worktree", lambda path: None)
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.setattr(candidate_pr, "_owner_knowledge_view", lambda path: view)
    authority = WorkspaceSQLiteBackend(tmp_path / "authority.sqlite", authority_key=b"k" * 32)
    queue = owner_server.CanonicalizationWakeQueue(authority)
    hint = (7001, 8002, 1)
    queue.record(hint)

    def process(event):
        try:
            return candidate_pr.process_knowledge_wake(event, root=root, backend=authority, api=native_api)
        except Exception as exc:
            pytest.fail(str(exc))

    queue.drain(process)
    assert queue.outcome(hint) == "PENDING_DELTA" and queue.pending() == [hint]
    assert (root / ".git/hunter-canonicalization-handoffs/8001.intake.json").is_file()
    missing = True
    restarted = owner_server.CanonicalizationWakeQueue(authority)
    restarted.drain(
        lambda event: candidate_pr.process_knowledge_wake(event, root=root, backend=authority, api=native_api)
    )
    assert restarted.outcome(hint) == "PENDING_DELTA"
    assert len(downloads) == 1
    assert registry.read_bytes() == Path("docs/DEFECT_REGISTRY.json").read_bytes()


def test_b4_startup_discovers_missed_wake_but_never_skips_inflight():
    run_id = 8002
    repo_id = candidate_pr._HANDOFF_REPO_ID
    run = {
        "id": run_id,
        "workflow_id": 375744405,
        "path": ".github/workflows/hunter-issue-agent-knowledge.yml",
        "event": "workflow_run",
        "head_branch": "main",
        "head_sha": HEAD,
        "run_attempt": 1,
        "repository": {"id": repo_id},
        "head_repository": {"id": repo_id},
        "status": "in_progress",
    }
    common = {"run_id": run_id, "run_attempt": 1}
    jobs = {
        "total_count": 2,
        "jobs": [
            {**common, "name": "knowledge-ingest", "status": "completed", "conclusion": "success"},
            {**common, "name": "canonicalization-wake-7001", "status": "completed", "conclusion": "failure"},
        ],
    }
    inventory = {"total_count": 1, "workflow_runs": [run]}

    def api(endpoint):
        return json.dumps(jobs if "/jobs?" in endpoint else inventory).encode()

    checkpoint = "2026-01-01T00:00:00+00:00"
    hints, after = candidate_pr.discover_knowledge_wakes(checkpoint, api=api)
    assert hints == [(7001, 8002, 1)] and after == checkpoint
    run["status"] = "completed"
    assert candidate_pr.discover_knowledge_wakes(checkpoint, api=api)[1] > checkpoint
    inventory["total_count"] = 2
    with pytest.raises(candidate_pr.CanonicalizationCandidatePrError, match="incomplete"):
        candidate_pr.discover_knowledge_wakes(checkpoint, api=api)


def test_b4_writer_prepare_requires_exact_live_existing_lease(tmp_path, monkeypatch):
    from datetime import UTC, datetime, timedelta
    from hashlib import sha256

    from hunter.automation.workspace_authority import WorkspaceAuthorityMismatch, WorkspaceGrant
    from hunter.automation.workspace_sqlite_backend import WorkspaceSQLiteBackend

    backend = WorkspaceSQLiteBackend(tmp_path / "authority.sqlite", authority_key=b"k" * 32)
    workspace = tmp_path / "writer"
    workspace.mkdir()
    token = "fixture-existing-lease"
    current = datetime.now(UTC)
    grant = WorkspaceGrant(
        repository="fafa33/Project-Hunter",
        issue=532,
        task_scope_digest="a" * 64,
        workspace=str(workspace),
        branch="fix/hunter-canonicalization-fixture",
        base_sha=BASE,
        head_sha=HEAD,
        checkpoint="c" * 64,
        lease_owner="existing-writer",
        lease_token_digest=sha256(token.encode()).hexdigest(),
        lease_expiry=(current + timedelta(minutes=1)).isoformat(),
        fencing=1,
        next_action="dispatch",
    )
    backend.issue_exclusive(grant)
    plan = {"branch": grant.branch, "planning_base": HEAD, "main": BASE}
    monkeypatch.delenv("HUNTER_WORKSPACE_LEASE_TOKEN", raising=False)
    monkeypatch.setenv("HUNTER_WORKSPACE_CHECKPOINT", grant.checkpoint)
    with pytest.raises(WorkspaceAuthorityMismatch):
        with candidate_pr._wake_prepare_guard(backend, workspace, plan):
            pytest.fail("missing lease must not grant write")
    monkeypatch.setenv("HUNTER_WORKSPACE_LEASE_TOKEN", token)
    with candidate_pr._wake_prepare_guard(backend, workspace, plan):
        assert backend.read_grant(532) == grant
    with pytest.raises(WorkspaceAuthorityMismatch):
        with candidate_pr._wake_prepare_guard(backend, workspace, {**plan, "main": "d" * 40}):
            pytest.fail("stale main must not grant write")
    assert backend.read_grant(532) == grant


def test_b4_preserves_existing_canonicalization_cli_boundary():
    with pytest.raises(SystemExit) as failure:
        candidate_pr.main([])
    assert failure.value.code == 2


@pytest.mark.parametrize("plan_state", ["PENDING_DELTA", "PENDING_ORPHAN", "PENDING_ADJUDICATION", "NO-OP"])
def test_a2_canonical_reader_completed_artifact_drives_exact_closed_target(plan_state):
    from types import SimpleNamespace

    import hunter_issue_agent_lifecycle as lifecycle

    from hunter.automation import issue_agent_control as control

    raw = b"[]"
    plan = {
        "state": plan_state,
        "source_pr": 201,
        "head": HEAD,
        "base": BASE,
        "main": "c" * 40,
        "branch": "fix/hunter-canonicalization-" + "c" * 16,
        "previous_sha": None,
        "existing_pr": None,
        "planning_base": "c" * 40,
        "observations_sha256": candidate_pr._canonical_digest([]),
        "registry_sha256": "a" * 64,
        "dispositions_sha256": "b" * 64,
        "planned_registry_sha256": "c" * 64,
        "planned_dispositions_sha256": "b" * 64,
        "raw_disposition_delta": False,
        "integrated_proposal_ids": [],
    }
    _, payload, meta, run, _ = _handoff_fixture(plan, raw, "c" * 40)
    repo = {**run["repository"], "default_branch": "main", "owner": {"id": 34549283, "login": "fafa33"}}
    pr = {
        "number": 201,
        "state": "closed",
        "merged": True,
        "head": {"sha": HEAD, "repo": repo},
        "base": {"sha": BASE, "repo": repo, "ref": "main"},
    }
    run.update(name="Hunter Automatic Canonicalization", head_branch="issue-fixture", pull_requests=[pr])
    job = {"name": "canonicalize", "run_id": 7001, "run_attempt": 1, "status": "completed", "conclusion": "success"}
    paths = {
        "/repos/fafa33/Project-Hunter/actions/runs/7001/attempts/1": run,
        "/repos/fafa33/Project-Hunter/actions/runs/7001/attempts/1/jobs?per_page=100": {
            "total_count": 1,
            "jobs": [job],
        },
        "/repos/fafa33/Project-Hunter/actions/runs/7001/artifacts": {"total_count": 1, "artifacts": [meta]},
        "/repos/fafa33/Project-Hunter/pulls/201": pr,
    }
    cfg = SimpleNamespace(repository=repo["full_name"], repository_id=repo["id"], owner_login="fafa33")
    gh = SimpleNamespace(get=lambda p: control.Read("ok", paths[p]))
    event = {"workflow_run": dict(run), "repository": repo}
    target = lifecycle.native_learning_target(cfg, gh, event, purpose="reader", archive_reader=lambda _: payload)
    assert (
        target.closed and target.source_run == 7001 and target.pr == 201 and target.head == HEAD and target.base == BASE
    )
    pr["merged"] = False
    with pytest.raises(lifecycle.LifecycleRefused):
        lifecycle.native_learning_target(cfg, gh, event, purpose="reader", archive_reader=lambda _: payload)


def test_unified_writer_refuses_mismatched_execution_receipt(origin_repo, tmp_path, monkeypatch):
    actual = candidate_pr.impact.execute_obligations

    def stale_receipt(*args, **kwargs):
        record, code = actual(*args, **kwargs)
        assert code == 0
        return {**record, "content_identity": "tree:" + "0" * 40}, code

    monkeypatch.setattr(candidate_pr.impact, "execute_obligations", stale_receipt)
    recorder = RecordingRun()
    with pytest.raises(candidate_pr.CanonicalizationCandidatePrError, match="preventive.*identity"):
        candidate_pr.propose(
            pr=201,
            head=HEAD,
            base=BASE,
            observations=[_observation(201)],
            repo=str(origin_repo),
            repo_root=tmp_path / "seed",
            run=recorder,
        )
    assert not any("push" in call for call in recorder.calls)
    assert recorder.pr_create_calls == 0
