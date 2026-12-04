"""Historical replay of the escaped PR #788 defects against their committed guards.

A synthetic fixture can only prove that a guard exists; it cannot prove that the
guard would have detected the defect that actually escaped. Every case here is
built from real repository history instead:

* the *corrected* tree is ``git archive`` of the exact commit that introduced the
  guard, so the guard test and the product code are the same immutable content;
* the *defect* tree is that same tree with the historical pre-correction state
  restored -- either every product file the correction touched is replaced by its
  parent blob, or the guarded function body alone is spliced back when the same
  correction also introduced helpers the guard test imports;
* the guard selector is the node id committed by that very correction.

Consequently the defect tree fails behaviourally (a real assertion, not a
collection error) and the corrected tree passes. No hand-written defect, no
pull-request metadata and no synthetic product substitute takes part.

One further case covers a defect that was still present at the pre-correction
head of this branch (``PRE_CORRECTION_HEAD``): the current guard test is copied
into that real committed tree, fails there, and passes in the working tree.

Fail closed: a missing commit, a missing selector or a replay that fails to
change any content is a test failure, never a skip.
"""

from __future__ import annotations

import ast
import os
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

import hunter_ci_impact as ci
import pytest
from test_prevention_replay_benchmark import selector_is_defined

ROOT = Path(__file__).resolve().parents[1]

#: The exact committed head against which the incomplete-persisted-evidence
#: defect still reproduced: it persisted an unverifiable row as completed, so a
#: later acquisition could never replace it with a corroborated proof.
PRE_CORRECTION_HEAD = "5ec7035ff6ab76267a651806badd24114f04ef3a"

#: The replay is a proof, not a suite: the pre-publication lane must stay
#: bounded, so one case and the whole set have explicit time ceilings.
CASE_SECONDS_BOUND = 120.0
TOTAL_SECONDS_BOUND = 600.0


@dataclass(frozen=True)
class Replay:
    """One real PR #788 correction and the guard that must detect its defect."""

    families: tuple[str, ...]
    correction: str
    selectors: tuple[str, ...]
    #: When set, only these guarded functions are spliced back from the parent
    #: commit instead of replacing whole files; needed when the correction also
    #: added helpers the committed guard test imports.
    splice: tuple[tuple[str, str], ...] = ()


#: Every entry binds a registry family to the commit that committed its guard.
#: The correction tree is corrected content; its parent state is the defect.
REPLAYS: tuple[Replay, ...] = (
    Replay(
        families=("DFF-108",),
        correction="38681a0435b69e97495f96f64af1379d9ef1443a",
        selectors=(
            "tests/test_onchain_capital_flow_acquisition.py::test_sync_keeps_each_chain_on_its_own_finalized_height",
        ),
        splice=(("src/hunter/onchain/engine.py", "CapitalFlowEngine::sync"),),
    ),
    Replay(
        families=("DFF-095",),
        correction="538dc3dcca28f9b3848b920744c78b4617c6bcde",
        selectors=(
            "tests/test_global_discovery_candidate_registry.py::test_dexscreener_profile_canonicalizes_chain_aliases",
            "tests/test_global_discovery_candidate_registry.py::test_dex_enrichment_legacy_alias_cursor_resumes_at_canonical_identifier",
        ),
    ),
    Replay(
        families=("DFF-096",),
        correction="538dc3dcca28f9b3848b920744c78b4617c6bcde",
        selectors=(
            "tests/test_onchain_swap_wallet_evidence.py::test_swap_wallet_context_does_not_substitute_target_notional_for_consideration",
        ),
    ),
    Replay(
        families=("DFF-099",),
        correction="50139be11f1cf0f1cc38c96b2474da47d6d6559c",
        selectors=(
            "tests/test_onchain_capital_flow_acquisition.py::test_repeated_sync_preserves_immutable_signed_pair_with_advancing_clock",
            "tests/test_onchain_capital_flow_acquisition.py::test_signed_transfer_reacquisition_preserves_original_endpoint_provenance",
        ),
    ),
    Replay(
        families=("DFF-099",),
        correction="bdf97df4e1b169a15edd9eeec894f5d1f7ace5f4",
        selectors=(
            "tests/test_onchain_swap_wallet_evidence.py::test_contradictory_corroborating_receipt_senders_fail_attribution",
        ),
    ),
    Replay(
        families=("DFF-106",),
        correction="fa62d2ff12b894f849bb0058a9ee55dbddcc922f",
        selectors=(
            "tests/test_onchain_capital_flow_acquisition.py::test_verified_transfer_context_serializes_for_persistence",
        ),
    ),
    Replay(
        families=("DFF-107",),
        correction="fa62d2ff12b894f849bb0058a9ee55dbddcc922f",
        selectors=(
            "tests/test_discovery_identity_handoff.py::test_handoff_rejects_new_deferred_screening_before_queue_refresh",
        ),
    ),
    Replay(
        families=("DFF-096",),
        correction="fa62d2ff12b894f849bb0058a9ee55dbddcc922f",
        selectors=("tests/test_onchain_swap_wallet_evidence.py::test_swap_wallet_context_rejects_post_cutoff_prices",),
    ),
    Replay(
        families=("DFF-046",),
        correction="5ec7035ff6ab76267a651806badd24114f04ef3a",
        selectors=("tests/test_codeql_bridge_resilience.py::test_bridge_bounded_wait_converges_without_false_failure",),
    ),
)


def _git(*args: str) -> str:
    completed = subprocess.run(
        ("git", *args),
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    )
    return completed.stdout


def _commit(sha: str) -> str:
    try:
        return _git("rev-parse", "--verify", f"{sha}^{{commit}}").strip()
    except subprocess.CalledProcessError as exc:
        raise AssertionError(f"historical commit {sha} is unavailable in this clone: {exc.stderr.strip()}") from exc


def _extract(commit: str, target: Path) -> Path:
    target.mkdir(parents=True, exist_ok=True)
    archive = subprocess.run(("git", "archive", commit), cwd=ROOT, check=True, stdout=subprocess.PIPE).stdout
    subprocess.run(("tar", "-x", "-C", str(target)), input=archive, check=True)
    return target


def _changed_product_files(commit: str) -> tuple[str, ...]:
    """Product files the correction touched and that exist in its parent."""
    selected = []
    for path in _git("diff", "--name-only", f"{commit}^", commit).splitlines():
        if not (path.startswith(("src/", "scripts/")) or path.startswith(".github/workflows/")):
            continue
        exists = subprocess.run(
            ("git", "cat-file", "-e", f"{commit}^:{path}"), cwd=ROOT, stderr=subprocess.DEVNULL, check=False
        )
        if exists.returncode == 0:
            selected.append(path)
    return tuple(sorted(selected))


def _span(source: str, qualname: str) -> tuple[int, int]:
    """Zero-based line span of a module-level or class-level definition."""
    node = ast.parse(source)
    body: list[ast.stmt] = node.body
    target: ast.AST | None = None
    for part in qualname.split("::"):
        target = next(
            (
                item
                for item in body
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and item.name == part
            ),
            None,
        )
        if target is None:
            raise AssertionError(f"{qualname} is not defined in the historical content")
        body = getattr(target, "body", [])
    assert target is not None
    assert isinstance(target, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
    start = min([target.lineno, *[item.lineno for item in target.decorator_list]]) - 1
    return start, int(target.end_lineno)


def _splice_root(root: Path, commit: str, path: str, qualname: str) -> None:
    """Restore only the guarded definition from the correction's parent."""
    fixed_source = _git("show", f"{commit}:{path}")
    defect_source = _git("show", f"{commit}^:{path}")
    fixed_lines = fixed_source.splitlines(keepends=True)
    defect_lines = defect_source.splitlines(keepends=True)
    fixed_start, fixed_end = _span(fixed_source, qualname)
    defect_start, defect_end = _span(defect_source, qualname)
    if fixed_lines[fixed_start:fixed_end] == defect_lines[defect_start:defect_end]:
        raise AssertionError(f"{path}::{qualname} did not change at {commit}; the replay would be empty")
    spliced = fixed_lines[:fixed_start] + defect_lines[defect_start:defect_end] + fixed_lines[fixed_end:]
    (root / path).write_text("".join(spliced), encoding="utf-8")


class Workspace:
    """Module-scoped extraction cache for corrected and defect trees."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self._trees: dict[tuple[str, str], Path] = {}

    def corrected(self, commit: str) -> Path:
        key = (commit, "corrected")
        if key not in self._trees:
            self._trees[key] = _extract(commit, self.root / f"{commit}-corrected")
        return self._trees[key]

    def defect(self, replay: Replay) -> Path:
        key = (replay.correction, "defect")
        if key in self._trees:
            return self._trees[key]
        target = _extract(replay.correction, self.root / f"{replay.correction}-defect")
        if replay.splice:
            for path, qualname in replay.splice:
                _splice_root(target, replay.correction, path, qualname)
        else:
            reverted = _changed_product_files(replay.correction)
            if not reverted:
                raise AssertionError(f"{replay.correction} changed no product file; the replay would be empty")
            for path in reverted:
                blob = subprocess.run(
                    ("git", "show", f"{replay.correction}^:{path}"),
                    cwd=ROOT,
                    check=True,
                    stdout=subprocess.PIPE,
                ).stdout
                (target / path).write_bytes(blob)
        self._trees[key] = target
        return target


def _environment() -> dict[str, str]:
    env = {
        key: value
        for key, value in os.environ.items()
        if key not in {"PYTEST_ADDOPTS", "PYTHONPATH", "PYTHONHOME", "HUNTER_575_PRODUCT_OVERLAY"}
    }
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def _run(tree: Path, selectors: tuple[str, ...]) -> tuple[int, float, str]:
    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="hunter-replay-junit-") as directory:
        report = Path(directory) / "report.xml"
        completed = subprocess.run(
            (sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", f"--junitxml={report}", *selectors),
            cwd=tree,
            env=_environment(),
            check=False,
            timeout=CASE_SECONDS_BOUND,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        counts = ci._junit_counts(report)
        if completed.returncode == 1:
            _require_attributed_red(counts, selectors)
        else:
            valid, reason = ci.junit_success(counts, selectors=selectors, returncode=completed.returncode)
            assert valid, reason
    return completed.returncode, time.monotonic() - started, completed.stdout


def _require_attributed_red(counts: dict, selectors: tuple[str, ...]) -> None:
    assert counts["tests"] == len(counts["outcomes"]) > 0
    assert counts["errors"] == counts["skipped"] == 0
    assert counts["failures"] > 0
    matched = []
    for selector in selectors:
        cases = ci._selector_case_outcomes(selector, counts["outcomes"])
        assert cases, f"missing replay selector: {selector}"
        assert all(case["status"] in {"passed", "failed"} for case in cases)
        matched.extend(cases)
    assert len(matched) == counts["tests"]
    assert sum(case["status"] == "failed" for case in matched) == counts["failures"]


@pytest.mark.parametrize("attack", ["foreign", "error", "skip", "missing"])
def test_red_attribution_rejects_invalid_report(attack: str) -> None:
    case = {"module": "tests.test_guard", "name": "test_guard", "status": "failed"}
    counts = {"tests": 1, "errors": 0, "skipped": 0, "failures": 1, "outcomes": [case]}
    selector = ("tests/test_guard.py::test_guard",)
    _require_attributed_red(counts, selector)
    if attack == "foreign":
        case["name"] = "test_other"
    elif attack == "error":
        counts["errors"] = 1
    elif attack == "skip":
        counts["skipped"] = 1
    else:
        counts["outcomes"] = []
    with pytest.raises(AssertionError):
        _require_attributed_red(counts, selector)


@dataclass(frozen=True)
class Outcome:
    replay: Replay
    defect_code: int
    defect_seconds: float
    defect_output: str
    corrected_code: int
    corrected_seconds: float
    corrected_output: str


@pytest.fixture(scope="module")
def outcomes(tmp_path_factory: pytest.TempPathFactory) -> tuple[Outcome, ...]:
    """Execute every replay once against real history; fail closed and bounded."""
    workspace = Workspace(tmp_path_factory.mktemp("historical-replay"))
    started = time.monotonic()
    recorded = []
    for replay in REPLAYS:
        commit = _commit(replay.correction)
        for selector in replay.selectors:
            path, *parts = selector.split("::")
            source = _git("show", f"{commit}:{path}")
            if not selector_is_defined(source, "::".join(parts)):
                raise AssertionError(f"{selector} is not committed at {commit}")
        defect_code, defect_seconds, defect_output = _run(workspace.defect(replay), replay.selectors)
        corrected_code, corrected_seconds, corrected_output = _run(
            workspace.corrected(replay.correction), replay.selectors
        )
        recorded.append(
            Outcome(
                replay=replay,
                defect_code=defect_code,
                defect_seconds=defect_seconds,
                defect_output=defect_output,
                corrected_code=corrected_code,
                corrected_seconds=corrected_seconds,
                corrected_output=corrected_output,
            )
        )
    elapsed = time.monotonic() - started
    assert elapsed < TOTAL_SECONDS_BOUND, f"historical replay took {elapsed:.1f}s"
    return tuple(recorded)


@pytest.mark.parametrize("replay", REPLAYS, ids=[f"{item.families[0]}-{item.correction[:8]}" for item in REPLAYS])
def test_historical_defect_is_detected_by_its_committed_guard(outcomes: tuple[Outcome, ...], replay: Replay) -> None:
    outcome = next(item for item in outcomes if item.replay is replay)
    assert (
        outcome.defect_code == 1
    ), f"{replay.families}: the historical defect passed its own guard\n{outcome.defect_output[-2000:]}"
    assert "ImportError" not in outcome.defect_output, (
        f"{replay.families}: the replay failed to import instead of failing behaviourally\n"
        f"{outcome.defect_output[-2000:]}"
    )
    assert "FAILED" in outcome.defect_output or "failed" in outcome.defect_output, outcome.defect_output[-2000:]
    assert outcome.defect_seconds < CASE_SECONDS_BOUND, f"defect replay took {outcome.defect_seconds:.1f}s"

    assert (
        outcome.corrected_code == 0
    ), f"{replay.families}: corrected content failed its own guard\n{outcome.corrected_output[-2000:]}"
    assert outcome.corrected_seconds < CASE_SECONDS_BOUND, f"control replay took {outcome.corrected_seconds:.1f}s"


def test_replay_is_reused_per_correction_not_per_family(outcomes: tuple[Outcome, ...]) -> None:
    """Several families fixed by one commit share one immutable replay tree."""
    corrections = {item.replay.correction for item in outcomes}
    families = {family for item in outcomes for family in item.replay.families}
    assert len(families) >= 6
    assert len(corrections) < len(outcomes)


def test_unverifiable_persisted_evidence_was_really_blocking_reacquisition(tmp_path: Path) -> None:
    """The real pre-correction head persisted an unverifiable row as completed."""
    defect = _extract(_commit(PRE_CORRECTION_HEAD), tmp_path / "pre-correction")
    guard = "tests/test_onchain_capital_flow_acquisition.py"
    shutil.copyfile(ROOT / guard, defect / guard)
    selectors = (
        "tests/test_onchain_capital_flow_acquisition.py::test_transfer_corroboration_recovers_after_missing_receipt",
    )
    code, elapsed, output = _run(defect, selectors)
    assert code == 1, f"the pre-correction head did not reproduce the defect\n{output[-3000:]}"
    assert "FAILED" in output and "ImportError" not in output, output[-3000:]
    assert elapsed < CASE_SECONDS_BOUND

    code, elapsed, output = _run(ROOT, selectors)
    assert code == 0, f"the corrected working tree still fails its guard\n{output[-3000:]}"
    assert elapsed < CASE_SECONDS_BOUND
