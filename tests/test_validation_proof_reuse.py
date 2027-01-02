"""Issue #415: a proof may only be reused for the work it actually proves.

Every branch of the reuse decision that is not an explicit, identity-matched
acceptance has to end in the full lane running again. These fixtures are the
adversarial pass over that boundary: each one supplies something that *looks*
like proof -- a receipt for another head, a receipt from before the gate chain
changed, a successful run of a workflow that merely shares a name -- and
asserts the boundary refuses it.
"""

from __future__ import annotations

import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import hunter_governance_review_v2 as governance
import hunter_pr_preflight as preflight
import hunter_pre_push
import hunter_validation_receipt as receipts
import hunter_validation_reuse as reuse
import pytest

ROOT = Path(__file__).resolve().parents[1]
PRE_PR_WORKFLOW = f".github/workflows/{reuse.PRE_PR_WORKFLOW_PATH.rsplit(chr(47), 1)[-1]}"

HEAD = "a" * 40
FOREIGN_HEAD = "b" * 40
CONTENT = f"tree:{'c' * 40}"
OTHER_CONTENT = f"tree:{'d' * 40}"
DEFINITION = "sha256:definition"
TOOLCHAIN = "sha256:toolchain"
NOW = datetime(2026, 9, 6, 12, 0, tzinfo=UTC)

IDENTITY = receipts.ValidationIdentity(content=CONTENT, definition=DEFINITION, toolchain=TOOLCHAIN)


def _receipt(**overrides: Any) -> receipts.ValidationReceipt:
    values: dict[str, Any] = {
        "lane": receipts.FULL_LANE,
        "result": receipts.PASSED,
        "head_sha": HEAD,
        "content_identity": CONTENT,
        "definition_identity": DEFINITION,
        "toolchain_identity": TOOLCHAIN,
        "produced_at": NOW - timedelta(minutes=5),
        "produced_by": "local-preflight",
    }
    values.update(overrides)
    return receipts.ValidationReceipt(**values)


# --------------------------------------------------------------------------
# Receipt verification: what may and may not stand in for a full-lane run.
# --------------------------------------------------------------------------


def test_matching_identity_is_reusable() -> None:
    assert receipts.verify(_receipt(), IDENTITY, head_sha=HEAD, now=NOW) is None


def test_verification_cannot_be_asked_to_skip_the_head_binding() -> None:
    """The binding has no default, so no caller can drop it by omission.

    This is the property the defect turned on: `head_sha` was optional, the push
    boundary passed it and the local reuse path did not, and nothing detected
    the difference. A required keyword makes that divergence impossible to
    write rather than merely discouraged.
    """
    with pytest.raises(TypeError):
        receipts.verify(_receipt(), IDENTITY, now=NOW)  # type: ignore[call-arg]


def test_changed_head_invalidates_reusable_proof() -> None:
    """A new commit is new content, so its tree identity is a different identity."""
    blocker = receipts.verify(_receipt(content_identity=OTHER_CONTENT), IDENTITY, head_sha=HEAD, now=NOW)

    assert blocker is not None
    assert "content identity" in blocker


def test_foreign_head_proof_fails_closed() -> None:
    """Identical content is not enough when the proof names another head.

    Two heads can carry the same tree, so the content check alone would let a
    proof recorded for one candidate authorize another. The head binding is
    what keeps a proof attached to the candidate it was made for.
    """
    blocker = receipts.verify(_receipt(head_sha=FOREIGN_HEAD), IDENTITY, head_sha=HEAD, now=NOW)

    assert blocker is not None
    assert "foreign" in blocker


def test_changed_validation_definition_invalidates_reusable_proof() -> None:
    blocker = receipts.verify(_receipt(definition_identity="sha256:other"), IDENTITY, head_sha=HEAD, now=NOW)

    assert blocker == "validation definition changed since the receipt was produced"


def test_changed_toolchain_invalidates_reusable_proof() -> None:
    blocker = receipts.verify(_receipt(toolchain_identity="sha256:other"), IDENTITY, head_sha=HEAD, now=NOW)

    assert blocker == "validation toolchain changed since the receipt was produced"


def test_stale_receipt_fails_closed() -> None:
    stale = _receipt(produced_at=NOW - timedelta(seconds=receipts.DEFAULT_MAX_AGE_SECONDS + 1))

    blocker = receipts.verify(stale, IDENTITY, head_sha=HEAD, now=NOW)

    assert blocker is not None
    assert "stale" in blocker


def test_receipt_dated_in_the_future_fails_closed() -> None:
    blocker = receipts.verify(_receipt(produced_at=NOW + timedelta(minutes=1)), IDENTITY, head_sha=HEAD, now=NOW)

    assert blocker == "receipt was produced in the future"


def test_failed_result_is_never_a_proof() -> None:
    blocker = receipts.verify(_receipt(result=receipts.FAILED), IDENTITY, head_sha=HEAD, now=NOW)

    assert blocker is not None
    assert "not a proof" in blocker


@pytest.mark.parametrize(
    "document",
    [
        pytest.param("not-an-object", id="not-an-object"),
        pytest.param([], id="list"),
        pytest.param({}, id="empty"),
        pytest.param({"schema": "hunter.validation-receipt/99"}, id="unsupported-schema"),
        pytest.param({"schema": receipts.RECEIPT_SCHEMA}, id="no-fields"),
    ],
)
def test_malformed_receipt_documents_fail_closed(document: Any) -> None:
    receipt, problem = receipts.ValidationReceipt.from_document(document)

    assert receipt is None
    assert problem


def test_receipt_with_missing_field_fails_closed() -> None:
    document = _receipt().to_document()
    del document["content_identity"]

    receipt, problem = receipts.ValidationReceipt.from_document(document)

    assert receipt is None
    assert "content_identity" in problem


def test_receipt_with_naive_timestamp_fails_closed() -> None:
    document = _receipt().to_document()
    document["produced_at"] = "2026-09-06T12:00:00"

    receipt, problem = receipts.ValidationReceipt.from_document(document)

    assert receipt is None
    assert "timezone" in problem


def test_receipt_with_unknown_lane_fails_closed() -> None:
    document = _receipt().to_document()
    document["lane"] = "push-safety"

    receipt, problem = receipts.ValidationReceipt.from_document(document)

    assert receipt is None
    assert "lane" in problem


def test_receipt_round_trips_through_its_document_form() -> None:
    receipt, problem = receipts.ValidationReceipt.from_document(_receipt().to_document())

    assert problem == ""
    assert receipt == _receipt()


def test_unreadable_receipt_file_fails_closed(tmp_path: Path) -> None:
    path = tmp_path / "full.json"
    path.write_text("{ not json", encoding="utf-8")

    receipt, problem = receipts.load(path)

    assert receipt is None
    assert "unreadable" in problem


def test_absent_receipt_file_fails_closed(tmp_path: Path) -> None:
    receipt, problem = receipts.load(tmp_path / "full.json")

    assert receipt is None
    assert problem


def test_stored_receipt_is_loaded_back_unchanged(tmp_path: Path) -> None:
    path = tmp_path / "receipts" / "full.json"
    receipts.store(_receipt(), path)

    loaded, problem = receipts.load(path)

    assert problem == ""
    assert loaded == _receipt()


# --------------------------------------------------------------------------
# Identity derivation.
# --------------------------------------------------------------------------


def _definition_root(tmp_path: Path) -> Path:
    root = tmp_path / "root"
    for relative in receipts.DEFINITION_PATHS:
        destination = root / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes((ROOT / relative).read_bytes())
    _git(root, "init", "-q")
    _git(root, "add", "-A")
    return root


def test_definition_identity_is_stable_for_identical_definition_files(tmp_path: Path) -> None:
    first = _definition_root(tmp_path / "a")
    second = _definition_root(tmp_path / "b")

    assert receipts.definition_identity(first) == receipts.definition_identity(second)


@pytest.mark.parametrize("relative", receipts.DEFINITION_PATHS)
def test_every_declared_definition_file_changes_the_definition_identity(tmp_path: Path, relative: str) -> None:
    """A declared definition file that cannot move the identity is not governing it."""
    root = _definition_root(tmp_path)
    before = receipts.definition_identity(root)
    target = root / relative
    target.write_bytes(target.read_bytes() + b"\n# validation definition drift\n")

    assert receipts.definition_identity(root) != before


def _git(root: Path, *args: str) -> str:
    completed = subprocess.run(
        ("git", "-c", "user.name=Test", "-c", "user.email=test@example.com", *args),
        cwd=root,
        check=True,
        capture_output=True,
        text=True,
    )
    return completed.stdout.strip()


def _committed_definition_repo(tmp_path: Path) -> Path:
    """A real repository carrying the validation-definition files, one commit deep."""
    root = _definition_root(tmp_path)
    # The receipt store is ignored in the real repository; without that here the
    # recorded receipt would itself dirty the tree and there would be no content
    # identity to bind.
    (root / ".gitignore").write_text(f"{receipts.RECEIPT_DIR.as_posix()}/\n", encoding="utf-8")
    _git(root, "init", "-q")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "definition files")
    return root


def test_a_receipt_for_one_commit_is_refused_on_another_commit_with_the_same_tree(tmp_path: Path) -> None:
    """The production reuse path binds the head, not only the content.

    Two commits can carry a byte-identical tree -- amending a message is the
    everyday way to produce one -- so content identity alone would let a proof
    recorded for one candidate authorize another. This drives `reuse_blocker`,
    the function the preflight actually calls, rather than `verify` directly:
    the binding was previously present in the verifier and lost at that caller,
    so a fixture that called the verifier could not have caught it.
    """
    root = _committed_definition_repo(tmp_path)
    first_head = receipts.resolve_head_sha(root)
    tree = receipts.content_identity(root)
    receipts.record(root, head_sha=first_head, produced_by="local-preflight")

    assert receipts.reuse_blocker(root) is None, "the commit the receipt was recorded on must reuse it"

    _git(root, "commit", "-q", "--amend", "-m", "same tree, different commit")
    second_head = receipts.resolve_head_sha(root)

    # The premise of the test: genuinely the same content, genuinely a new commit.
    assert second_head != first_head
    assert receipts.content_identity(root) == tree

    blocker = receipts.reuse_blocker(root)

    assert blocker is not None, "a receipt for another commit must not authorize this one"
    assert "foreign" in blocker


def test_missing_definition_file_fails_closed(tmp_path: Path) -> None:
    root = _definition_root(tmp_path)
    (root / receipts.DEFINITION_PATHS[0]).unlink()

    with pytest.raises(receipts.ValidationEvidenceUnavailable):
        receipts.definition_identity(root)


def test_gate_chain_is_part_of_the_definition_identity(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Editing the gate list has to retire prior proof even if no file moved.

    The gate chain is a module constant, so a definition identity built only
    from file digests would happily reuse a proof produced by a different set
    of gates.
    """
    root = _definition_root(tmp_path)
    before = receipts.definition_identity(root)
    monkeypatch.setattr(preflight, "NORMAL_QUALITY_GATES", preflight.NORMAL_QUALITY_GATES[:-1])

    assert receipts.definition_identity(root) != before


def test_pinned_toolchain_reads_the_repository_pins() -> None:
    pinned = receipts.pinned_toolchain(ROOT)

    assert set(pinned) == {"python", *receipts.TOOLCHAIN_DISTRIBUTIONS}
    constraints = (ROOT / "requirements" / "ci-constraints.txt").read_text(encoding="utf-8")
    for name in receipts.TOOLCHAIN_DISTRIBUTIONS:
        assert f"{name}=={pinned[name]}" in constraints


def test_measured_toolchain_names_every_pinned_tool() -> None:
    assert set(receipts.measured_toolchain()) == {"python", *receipts.TOOLCHAIN_DISTRIBUTIONS}


def test_toolchain_identity_is_order_independent() -> None:
    assert receipts.toolchain_identity({"a": "1", "b": "2"}) == receipts.toolchain_identity({"b": "2", "a": "1"})


def test_toolchain_identity_separates_different_versions() -> None:
    assert receipts.toolchain_identity({"a": "1"}) != receipts.toolchain_identity({"a": "2"})


def test_dirty_tree_has_no_content_identity(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(receipts, "_run_git", lambda root, *args: " M src/hunter/example.py")

    with pytest.raises(receipts.ValidationEvidenceUnavailable, match="not clean"):
        receipts.content_identity(tmp_path)


def test_unresolved_tree_object_is_refused() -> None:
    with pytest.raises(receipts.ValidationEvidenceUnavailable):
        receipts.tree_identity("HEAD")


# --------------------------------------------------------------------------
# CI reuse: when pull-request CI may stand on the trusted hosted proof.
# --------------------------------------------------------------------------

TREE = "e" * 40


def _stub_identity(monkeypatch: pytest.MonkeyPatch, *, integration: str | None = None) -> None:
    monkeypatch.setattr(receipts, "content_identity", lambda root: integration or f"tree:{TREE}")
    monkeypatch.setattr(receipts, "commit_tree_identity", lambda root, commit: f"tree:{TREE}")
    monkeypatch.setattr(receipts, "definition_identity", lambda root: DEFINITION)
    monkeypatch.setattr(receipts, "measured_toolchain", lambda: {"python": "3.11.13"})
    monkeypatch.setattr(receipts, "pinned_toolchain", lambda root: {"python": "3.11.13"})


def _run(**overrides: Any) -> dict[str, Any]:
    run: dict[str, Any] = {
        "id": 10,
        "head_sha": HEAD,
        "name": reuse.PRE_PR_WORKFLOW_NAME,
        "path": reuse.PRE_PR_WORKFLOW_PATH,
        "event": "push",
        "status": "completed",
        "conclusion": "success",
        "updated_at": (NOW - timedelta(minutes=3)).isoformat().replace("+00:00", "Z"),
    }
    run.update(overrides)
    return run


def _resolve(tmp_path: Path, runs: list[Any], **overrides: Any) -> reuse.ReuseDecision:
    options: dict[str, Any] = {
        "event_name": "pull_request",
        "head_sha": HEAD,
        "repository": "fafa33/Project-Hunter",
        "token": "",
        "now": NOW,
        "fetch": lambda repository, token, path: (
            {
                "jobs": [
                    {
                        "id": 101,
                        "run_id": 10,
                        "name": "Hunter Pre-PR Preflight",
                        "status": "completed",
                        "conclusion": "success",
                    }
                ]
            }
            if "/jobs?" in path
            else {"workflow_runs": runs}
        ),
    }
    options.update(overrides)
    return reuse.resolve(tmp_path, **options)


def test_identical_integration_tree_reuses_the_trusted_exact_head_proof(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stub_identity(monkeypatch)

    decision = _resolve(tmp_path, [_run()])

    assert decision.reusable, decision.reason


def test_advanced_main_producing_a_different_integration_tree_runs_the_full_lane(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A materially different merge tree is different work, so it is proven again."""
    _stub_identity(monkeypatch, integration=f"tree:{'f' * 40}")

    decision = _resolve(tmp_path, [_run()])

    assert not decision.reusable
    assert "integration tree differs" in decision.reason


def test_reuse_requires_a_trusted_run_record(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _stub_identity(monkeypatch)

    decision = _resolve(tmp_path, [])

    assert not decision.reusable
    assert "no exact-head" in decision.reason


def test_foreign_head_run_cannot_authorize_this_candidate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _stub_identity(monkeypatch)

    decision = _resolve(tmp_path, [_run(head_sha=FOREIGN_HEAD)])

    assert not decision.reusable
    assert "no exact-head" in decision.reason


def test_another_workflow_wearing_the_same_name_cannot_authorize_reuse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Name and path are matched together; a workflow file may be added freely."""
    _stub_identity(monkeypatch)

    decision = _resolve(tmp_path, [_run(path=".github/workflows/impostor.yml")])

    assert not decision.reusable


def test_non_push_event_run_cannot_authorize_reuse(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _stub_identity(monkeypatch)

    decision = _resolve(tmp_path, [_run(event="workflow_dispatch")])

    assert not decision.reusable


def test_unsuccessful_run_cannot_authorize_reuse(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _stub_identity(monkeypatch)

    decision = _resolve(tmp_path, [_run(conclusion="failure")])

    assert not decision.reusable
    assert "concluded failure" in decision.reason


def test_incomplete_run_cannot_authorize_reuse(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _stub_identity(monkeypatch)

    decision = _resolve(tmp_path, [_run(status="in_progress", conclusion=None)])

    assert not decision.reusable
    assert decision.pending
    # The truthful reason names the observed status rather than a generic "not completed".
    assert "is in_progress" in decision.reason


def test_pending_authoritative_run_falls_back_immediately_without_cross_workflow_wait(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stub_identity(monkeypatch)
    decision = _resolve(tmp_path, [_run(status="in_progress", conclusion=None)])
    assert decision.reusable is False
    assert decision.pending is True
    assert "in_progress" in decision.reason


def test_reuse_module_has_no_polling_or_sleep_boundary() -> None:
    source = (ROOT / "scripts" / "hunter_validation_reuse.py").read_text(encoding="utf-8")
    forbidden = ("time.sleep", "wait_for_authoritative_run", "--wait-seconds", "--poll-seconds")
    assert all(
        token not in source for token in forbidden
    ), "validation reuse must remain a one-shot evidence lookup; never reintroduce cross-workflow waiting"


def test_ci_quality_gate_does_not_wait_for_cross_workflow_proof() -> None:
    ci = _ci_workflow()
    quality = ci["jobs"]["quality"]
    runs = "\n".join(str(step.get("run", "")) for step in quality["steps"])
    assert "hunter_validation_reuse.py" not in runs
    assert quality["timeout-minutes"] <= 10


def test_latest_run_for_the_head_decides_rather_than_any_green_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A superseded green run never outvotes the current one for the same head."""
    _stub_identity(monkeypatch)

    decision = _resolve(tmp_path, [_run(id=10), _run(id=11, conclusion="failure")])

    assert not decision.reusable


def test_m3_latest_attempt_cannot_be_replaced_by_prior_green_attempt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stub_identity(monkeypatch)
    decision = _resolve(
        tmp_path,
        [
            _run(id=41, run_attempt=1),
            _run(id=41, run_attempt=2, conclusion="failure"),
        ],
    )
    assert not decision.reusable
    assert "failure" in decision.reason


@pytest.mark.parametrize("bad_attempt", [0, -1, "unreadable", None])
def test_m3_malformed_attempt_identity_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_attempt: Any
) -> None:
    _stub_identity(monkeypatch)
    decision = _resolve(tmp_path, [_run(run_attempt=bad_attempt)])
    assert not decision.reusable
    assert "identity" in decision.reason


def test_codex_finding_fresh_rerun_is_pending_despite_old_creation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stub_identity(monkeypatch)
    old = (NOW - timedelta(hours=3)).isoformat().replace("+00:00", "Z")
    fresh = (NOW - timedelta(minutes=1)).isoformat().replace("+00:00", "Z")
    decision = _resolve(
        tmp_path, [_run(run_attempt=2, status="in_progress", conclusion=None, created_at=old, run_started_at=fresh)]
    )
    assert not decision.reusable
    assert decision.pending


def test_m3_stranded_pending_run_has_terminal_diagnosis(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _stub_identity(monkeypatch)
    old = (NOW - timedelta(minutes=46)).isoformat().replace("+00:00", "Z")
    decision = _resolve(tmp_path, [_run(status="queued", conclusion=None, created_at=old)])
    assert not decision.reusable
    assert not decision.pending
    assert "deadline" in decision.reason


def test_m3_recent_pending_run_remains_nonblocking(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _stub_identity(monkeypatch)
    decision = _resolve(tmp_path, [_run(status="queued", conclusion=None)])
    assert not decision.reusable
    assert decision.pending


def test_stale_trusted_run_fails_closed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _stub_identity(monkeypatch)
    old = (NOW - timedelta(seconds=receipts.DEFAULT_MAX_AGE_SECONDS + 60)).isoformat().replace("+00:00", "Z")

    decision = _resolve(tmp_path, [_run(updated_at=old)])

    assert not decision.reusable
    assert "stale" in decision.reason


def test_unreadable_run_timestamp_fails_closed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _stub_identity(monkeypatch)

    decision = _resolve(tmp_path, [_run(updated_at="whenever", created_at="")])

    assert not decision.reusable
    assert "unreadable" in decision.reason


def test_push_event_never_reuses(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A push to main validates the branch it is creating, not a candidate."""
    _stub_identity(monkeypatch)

    decision = _resolve(tmp_path, [_run()], event_name="push")

    assert not decision.reusable


def test_missing_head_sha_fails_closed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _stub_identity(monkeypatch)

    decision = _resolve(tmp_path, [_run()], head_sha="")

    assert not decision.reusable


def test_tests_first_red_head_never_authorizes_reuse(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _stub_identity(monkeypatch)
    (tmp_path / reuse.MODE_MARKER).write_text("tests-first-red\n", encoding="utf-8")

    decision = _resolve(tmp_path, [_run()])

    assert not decision.reusable
    assert "tests-first-red" in decision.reason


def test_runner_toolchain_that_does_not_match_the_pin_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Matching the pin is how one boundary concludes anything about another's."""
    _stub_identity(monkeypatch)
    monkeypatch.setattr(receipts, "measured_toolchain", lambda: {"python": "3.12.0"})

    decision = _resolve(tmp_path, [_run()])

    assert not decision.reusable
    assert "toolchain" in decision.reason


def test_unavailable_git_evidence_fails_closed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def unavailable(root: Path) -> str:
        raise receipts.ValidationEvidenceUnavailable("no such object")

    monkeypatch.setattr(receipts, "content_identity", unavailable)

    decision = _resolve(tmp_path, [_run()])

    assert not decision.reusable
    assert "unavailable" in decision.reason


@pytest.mark.parametrize("payload", [None, {}, {"workflow_runs": "not-a-list"}])
def test_malformed_run_payload_fails_closed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, payload: Any) -> None:
    _stub_identity(monkeypatch)

    decision = reuse.resolve(
        tmp_path,
        event_name="pull_request",
        head_sha=HEAD,
        repository="fafa33/Project-Hunter",
        token="",
        now=NOW,
        fetch=lambda repository, token, path: payload,
    )

    assert not decision.reusable
    assert "malformed" in decision.reason


def test_api_failure_fails_closed_onto_the_full_lane(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _stub_identity(monkeypatch)
    monkeypatch.setenv("GITHUB_EVENT_NAME", "pull_request")
    monkeypatch.setenv("PR_HEAD_SHA", HEAD)
    monkeypatch.setenv("GH_REPO", "fafa33/Project-Hunter")
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)

    def exploding(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("GitHub is unavailable")

    monkeypatch.setattr(reuse, "resolve", exploding)

    assert reuse.main([]) == 0


def test_reuse_decision_is_written_to_the_step_output(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    output = tmp_path / "output.txt"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))

    reuse._emit(reuse.ReuseDecision(False, "because"))

    assert output.read_text(encoding="utf-8").strip() == "reusable=false"


def test_reuse_names_the_same_trusted_workflow_candidate_admission_requires() -> None:
    """The reuse decision and candidate admission must mean the same proof.

    They are deliberately not the same module -- one runs untrusted inside CI,
    the other trusted from the default branch -- so the binding between them is
    asserted here rather than left to a shared import.
    """
    assert reuse.PRE_PR_WORKFLOW_NAME == governance.PRE_PR_WORKFLOW_NAME
    assert reuse.PRE_PR_WORKFLOW_PATH == governance.PRE_PR_WORKFLOW_PATH


def test_reuse_marker_matches_the_canonical_preflight_mode_marker() -> None:
    assert reuse.MODE_MARKER == hunter_pre_push.MODE_MARKER.as_posix()


def test_ci_quality_gate_is_pr_attached_and_never_duplicates_full_lane() -> None:
    workflow = _ci_workflow()
    job = workflow["jobs"]["quality"]
    runs = "\n".join(str(step.get("run", "")) for step in job["steps"])

    assert "pull_request" in workflow[True]
    assert "workflow_run" not in workflow[True]
    assert "github.event_name == 'pull_request'" in str(job["if"])
    assert "compileall" in runs
    assert "hunter_pr_preflight.py" not in runs
    assert "hunter_validation_reuse.py" not in runs
    assert "pytest" not in runs
    assert job["timeout-minutes"] <= 10
    assert job["permissions"] == {"actions": "read", "contents": "read"}

    main = workflow["jobs"]["main-validation"]
    main_runs = "\n".join(str(step.get("run", "")) for step in main["steps"])
    assert "github.event_name == 'push'" in str(main["if"])
    assert "hunter_pr_preflight.py --mode normal" in main_runs


def test_proof_only_consumer_fails_closed_without_starting_or_waiting_for_validation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(reuse, "resolve", lambda *_args, **_kwargs: reuse.ReuseDecision(False, "proof pending", True))
    assert (
        reuse.main(["--require-proof", "--event-name", "pull_request", "--head-sha", "a" * 40, "--repository", "o/r"])
        == 2
    )


def test_proof_only_consumer_accepts_completed_exact_head_proof(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(reuse, "resolve", lambda *_args, **_kwargs: reuse.ReuseDecision(True, "exact proof"))
    assert (
        reuse.main(["--require-proof", "--event-name", "pull_request", "--head-sha", "a" * 40, "--repository", "o/r"])
        == 0
    )


def _ci_workflow() -> Any:
    import yaml

    return yaml.safe_load((ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8"))


def test_ci_workflow_can_read_the_trusted_run_record() -> None:
    workflow = _ci_workflow()

    assert workflow["permissions"] == {}
    assert workflow["jobs"]["quality"]["permissions"]["actions"] == "read"


def test_hgcc1_contract_change_invalidates_receipt_reuse(tmp_path: Path) -> None:
    """Verifies that altering HGCC-1 contract files invalidates receipt reuse."""
    root = _definition_root(tmp_path)
    before_identity = receipts.definition_identity(root)

    policy_file = root / "docs" / "CODE_WRITE_POLICY.json"
    policy_file.write_bytes(policy_file.read_bytes() + b"\n")

    after_identity = receipts.definition_identity(root)
    assert before_identity != after_identity, "Altering CODE_WRITE_POLICY.json must change definition identity"


def test_live_contract_identity_changes_invalidate_receipt_reuse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _definition_root(tmp_path)

    ruleset_v1 = [{"id": 1, "name": "r1", "enforcement": "active", "target": "branch", "rules": [{"type": "deletion"}]}]
    ruleset_v2 = [
        {
            "id": 1,
            "name": "r1",
            "enforcement": "active",
            "target": "branch",
            "rules": [{"type": "deletion"}, {"type": "non_fast_forward"}],
        }
    ]

    current_rulesets = [ruleset_v1]

    def fake_request(*, url, method, headers, data, token, what):
        assert method == "GET" and token == "token"
        if "/rulesets?" in url:
            return [{"id": 1, "enforcement": "active", "target": "branch"}]
        return {**current_rulesets[0][0], "bypass_actors": []}

    monkeypatch.setattr("hunter_github_transport.request_rest_json", fake_request)

    identity_v1 = receipts.live_contract_identity(root, "fafa33/Project-Hunter", "token")

    current_rulesets[0] = ruleset_v2
    identity_v2 = receipts.live_contract_identity(root, "fafa33/Project-Hunter", "token")

    assert identity_v1 != identity_v2, "Live ruleset change must change live contract identity"


def test_missing_live_contract_observation_fails_closed_when_required(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _definition_root(tmp_path)

    def failing_pages(*args, **kwargs):
        raise RuntimeError("GitHub API unavailable")

    monkeypatch.setattr("hunter_github_transport.request_rest_json", failing_pages)

    with pytest.raises(receipts.ValidationEvidenceUnavailable, match="unavailable or unverifiable"):
        receipts.live_contract_identity(root, "fafa33/Project-Hunter", "token", require_live=True)


def test_configured_live_ruleset_outage_fails_closed_without_explicit_require_live(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _definition_root(tmp_path)

    def unavailable(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("GitHub rulesets unavailable")

    monkeypatch.setattr("hunter_github_transport.request_rest_json", unavailable)
    with pytest.raises(receipts.ValidationEvidenceUnavailable, match="unavailable or unverifiable"):
        receipts.live_contract_identity(root, "fafa33/Project-Hunter", "token")


def test_aggregate_receipt_reuse_writes_json_report_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _committed_definition_repo(tmp_path)
    head_sha = receipts.resolve_head_sha(root)
    receipts.record(root, head_sha=head_sha, produced_by="local-preflight")

    monkeypatch.setattr(preflight, "_repository_root", lambda: root)
    report_file = "reused_report.json"

    exit_code = preflight.run_preflight(
        mode="aggregate",
        reuse_receipt=True,
        report_path=report_file,
    )

    assert exit_code == 0
    resolved_path = preflight.validate_and_resolve_report_path(report_file, root)
    assert resolved_path.is_file()

    import json

    data = json.loads(resolved_path.read_text(encoding="utf-8"))
    assert data["schema"] == "hunter.preflight-report/1"
    assert data["mode"] == "aggregate"
    assert data["overall_outcome"] == "passed"
    assert all(g["outcome"] == "reused" for g in data["gates"])
    assert "receipt_reference" in data


def test_m3_canonical_job_proof_is_bound_to_run_attempt_and_job() -> None:
    run = _run(id=10, run_attempt=2)

    def fetch(_repo: str, _token: str, _path: str) -> dict[str, Any]:
        return {
            "jobs": [
                {
                    "id": 101,
                    "run_id": 10,
                    "name": "Hunter Pre-PR Preflight",
                    "status": "completed",
                    "conclusion": "success",
                }
            ]
        }

    digest, blocker = reuse._canonical_job_proof("fafa33/Project-Hunter", "", run, HEAD, fetch)
    assert blocker == ""
    assert digest is not None and digest.startswith("sha256:")
    changed, _ = reuse._canonical_job_proof("fafa33/Project-Hunter", "", {**run, "run_attempt": 3}, HEAD, fetch)
    assert changed != digest


@pytest.mark.parametrize(
    "jobs",
    [
        [],
        [{"id": 101, "run_id": 999, "name": "Hunter Pre-PR Preflight", "status": "completed", "conclusion": "success"}],
        [{"id": 101, "run_id": 10, "name": "Hunter Pre-PR Preflight", "status": "completed", "conclusion": "failure"}],
    ],
)
def test_m3_canonical_job_proof_rejects_missing_foreign_failed_job(jobs: list[dict[str, Any]]) -> None:
    digest, reason = reuse._canonical_job_proof(
        "fafa33/Project-Hunter", "", _run(), HEAD, lambda _repo, _token, _path: {"jobs": jobs}
    )
    assert digest is None
    assert reason


def test_532_nested_conftest_is_definition_identity(tmp_path: Path) -> None:
    root = _committed_definition_repo(tmp_path)
    before = receipts.definition_identity(root)
    nested = root / "tests" / "new" / "conftest.py"
    nested.parent.mkdir(parents=True)
    nested.write_text("# new proof input", encoding="utf-8")
    _git(root, "add", nested.as_posix())
    assert receipts.definition_identity(root) != before


@pytest.mark.parametrize(
    "defect",
    [
        "",
        "missing_install",
        "failed_install",
        "incomplete_jobs",
        "foreign_head",
        "foreign_repo",
        "wrong_attempt",
        "stale",
        "failed",
        "different_definition",
        "different_pin",
        "unavailable",
        "incomplete_runs",
        "red",
    ],
)
def test_532_proof_only_adjudicates_without_installed_tools(tmp_path, monkeypatch, defect):
    _stub_identity(monkeypatch)
    trusted = tmp_path / "trusted"
    trusted.mkdir()
    monkeypatch.setattr(receipts, "resolve_head_sha", lambda root: HEAD)
    monkeypatch.setattr(receipts, "measured_toolchain", lambda: pytest.fail("proof-only must not require tools"))
    if defect == "different_definition":
        monkeypatch.setattr(
            receipts, "definition_identity", lambda root: DEFINITION if root == trusted else "different"
        )
    if defect == "different_pin":
        monkeypatch.setattr(
            receipts, "pinned_toolchain", lambda root: {"python": "3.11.13" if root == trusted else "3.11.12"}
        )
    if defect == "red":
        (tmp_path / reuse.MODE_MARKER).write_text("tests-first-red")
    repo = "fafa33/Project-Hunter"
    run = _run(
        run_attempt=1,
        repository={"full_name": repo},
        head_repository={"full_name": "other/repo" if defect == "foreign_repo" else repo},
    )
    if defect == "stale":
        run["updated_at"] = (NOW - timedelta(days=30)).isoformat()
    if defect == "failed":
        run["conclusion"] = "failure"
    names = list(reuse._PRODUCER_STEPS)
    if defect == "missing_install":
        names.remove("Install project")
    steps = [
        {
            "name": name,
            "number": index,
            "status": "completed",
            "conclusion": "failure" if defect == "failed_install" and name == "Install project" else "success",
        }
        for index, name in enumerate(names, 1)
    ]
    job = {
        "id": 101,
        "run_id": 10,
        "run_attempt": 2 if defect == "wrong_attempt" else 1,
        "head_sha": "f" * 40 if defect == "foreign_head" else HEAD,
        "name": "Hunter Pre-PR Preflight",
        "status": "completed",
        "conclusion": "success",
        "steps": steps,
    }
    reads = []

    def fetch(_repo, _token, path):
        reads.append(path)
        if defect == "unavailable":
            raise OSError("fixture transport unavailable")
        if "/jobs?" in path:
            return {"total_count": 2 if defect == "incomplete_jobs" else 1, "jobs": [job]}
        return {"total_count": 2 if defect == "incomplete_runs" else 1, "workflow_runs": [run]}

    result = reuse.resolve(
        tmp_path,
        event_name="pull_request",
        head_sha=HEAD,
        repository=repo,
        token="fixture",
        now=NOW,
        fetch=fetch,
        trusted_definition_root=trusted,
    )
    assert result.reusable == (defect == ""), result.reason
    if not defect:
        assert len(reads) == 2, reads


def test_532_shadow_is_never_a_full_receipt() -> None:
    payload = _receipt().to_document()
    payload.update(schema=receipts.INCREMENTAL_SHADOW_SCHEMA, lane="incremental")
    parsed, reason = receipts.ValidationReceipt.from_document(payload)
    assert parsed is None and reason


@pytest.mark.parametrize(
    "problem", ["foreign-pr", "foreign-base", "foreign-producer", "nonlinear", "unknown", "env", "missing-source"]
)
def test_532_incremental_shadow_falls_back_to_full_on_incomplete_binding(problem: str) -> None:
    from dataclasses import replace

    base = "c" * 40
    identity = reuse.ShadowIdentity("fafa33/Project-Hunter", 854, base, HEAD, "d" * 64, "e" * 64)
    source_identity = replace(identity, head_sha=FOREIGN_HEAD)
    source = reuse.ShadowSource(
        source_identity, 123, 1, 456, "f" * 64, "trusted-full", {"tests/test_a.py::test_green": ("passed", "1" * 64)}
    )
    if problem == "foreign-pr":
        source = replace(source, identity=replace(source_identity, pr_number=855))
    elif problem == "foreign-base":
        source = replace(source, identity=replace(source_identity, base_sha="0" * 40))
    elif problem == "foreign-producer":
        source = replace(source, producer="candidate")
    elif problem == "env":
        source = replace(source, identity=replace(source_identity, environment_digest="0" * 64))
    decision = reuse.incremental_shadow_decision(
        identity,
        source if problem != "missing-source" else None,
        {"tests/test_a.py::test_green": "1" * 64},
        affected=(),
        linear=problem != "nonlinear",
        complete_closure=problem != "unknown",
    )
    assert decision["lane"] == "incremental" and decision["mode"] == "shadow"
    assert decision["authoritative"] is False and decision["execution"] == "full"
    assert decision["would_preserve"] == []


def test_532_incremental_shadow_only_preserves_hypothetical_green_identical_inputs() -> None:
    from dataclasses import replace

    identity = reuse.ShadowIdentity("fafa33/Project-Hunter", 854, "c" * 40, HEAD, "d" * 64, "e" * 64)
    source = reuse.ShadowSource(
        replace(identity, head_sha=FOREIGN_HEAD),
        123,
        1,
        456,
        "f" * 64,
        "trusted-full",
        {
            "green": ("passed", "1" * 64),
            "red": ("failed", "1" * 64),
            "changed": ("passed", "2" * 64),
            "dependent": ("passed", "1" * 64),
            "unknown": ("passed", "1" * 64),
            "flaky": ("flaky", "1" * 64),
        },
    )
    decision = reuse.incremental_shadow_decision(
        identity,
        source,
        {
            "green": "1" * 64,
            "red": "1" * 64,
            "changed": "1" * 64,
            "dependent": "1" * 64,
            "unknown": None,
            "flaky": "1" * 64,
            "new": "1" * 64,
        },
        affected=("dependent",),
        linear=True,
        complete_closure=True,
    )
    assert decision["would_preserve"] == ["green"]
    assert set(decision["would_rerun"]) == {"red", "changed", "dependent", "unknown", "flaky", "new"}
    assert decision["execution"] == "full" and decision["authoritative"] is False
    assert decision["source"]["head_sha"] == FOREIGN_HEAD
    assert decision["head_sha"] == HEAD


def test_532_shadow_comparison_distinguishes_estimate_from_reusable_proof() -> None:
    plan = {
        "head_sha": HEAD,
        "base_sha": "c" * 40,
        "repository": "fafa33/Project-Hunter",
        "pr": 854,
        "run_id": 202,
        "run_attempt": 1,
        "impact": {"linear": True, "full_required": False, "affected_paths": ["tests/test_changed.py"]},
        "expected_source": {"head_sha": FOREIGN_HEAD, "run_id": 101, "run_attempt": 1, "job_id": 1001},
    }
    previous = {
        "head_sha": FOREIGN_HEAD,
        "base_sha": "c" * 40,
        "repository": "fafa33/Project-Hunter",
        "pr": 854,
        "run_id": 101,
        "run_attempt": 1,
        "authoritative": False,
        "execution": "full",
        "exitstatus": 0,
        "units": {
            "tests/test_green.py::test_green": {"outcome": "passed", "seconds": 1.0},
            "tests/test_changed.py::test_changed": {"outcome": "passed", "seconds": 3.0},
        },
    }
    current = {
        "authoritative": False,
        "execution": "full",
        "exitstatus": 1,
        "units": {
            "tests/test_green.py::test_green": {"outcome": "failed", "seconds": 1.0},
            "tests/test_changed.py::test_changed": {"outcome": "passed", "seconds": 3.0},
        },
    }
    for document in (plan, previous):
        document.update(definition_digest="d" * 64, environment_digest="e" * 64)
    assert isinstance(current["units"], dict) and isinstance(previous["units"], dict)
    current.update(collection=list(current["units"]), collection_complete=True)
    previous.update(collection=list(previous["units"]), collection_complete=True)
    report = reuse.compare_shadow_observations(plan, current, previous)
    assert report["potential_preserve"] == ["tests/test_green.py::test_green"]
    assert report["observed_escapes"] == ["tests/test_green.py::test_green"]
    assert report["would_preserve"] == [] and report["authoritative"] is False
    assert report["execution"] == "full"
    previous["pr"] = 855
    refused = reuse.compare_shadow_observations(plan, current, previous)
    assert refused["potential_preserve"] == [] and refused["would_preserve"] == []


@pytest.mark.parametrize(
    "defect",
    [
        None,
        "foreign-pr",
        "foreign-base",
        "failed",
        "wrong-attempt",
        "retry",
        "not-full",
        "absent-artifact",
        "oversized",
    ],
)
def test_532_shadow_source_is_exact_bounded_run_and_artifact(monkeypatch, defect):
    base, previous = "c" * 40, FOREIGN_HEAD
    run = {
        "id": 101,
        "run_attempt": 1,
        "head_sha": previous,
        "path": ".github/workflows/hunter-trusted-preflight-upgrade.yml",
        "event": "pull_request_target",
        "status": "completed",
        "conclusion": "success",
        "pull_requests": [{"number": 854, "base": {"sha": base}, "head": {"sha": previous}}],
    }
    job = {
        "id": 1001,
        "name": "Trusted Candidate Preflight Validation",
        "run_id": 101,
        "run_attempt": 1,
        "status": "completed",
        "conclusion": "success",
        "steps": [{"name": "Execute immutable trusted gate chain against exact candidate", "conclusion": "success"}],
    }
    job["steps"].append({"name": "Retain incremental shadow observation (not proof)", "conclusion": "success"})
    artifact = {
        "name": "hunter-incremental-shadow-101-1",
        "id": 10010,
        "expired": False,
        "size_in_bytes": 1000,
        "digest": "sha256:" + "f" * 64,
    }
    if defect == "foreign-pr":
        run["pull_requests"][0]["number"] = 855
    elif defect == "foreign-base":
        run["pull_requests"][0]["base"]["sha"] = "0" * 40
    elif defect == "failed":
        run["conclusion"] = "failure"
    elif defect == "wrong-attempt":
        job["run_attempt"] = 2
    elif defect == "retry":
        run["run_attempt"] = 2
        job["run_attempt"] = 2
    elif defect == "not-full":
        job["steps"][0]["conclusion"] = "skipped"
    elif defect == "oversized":
        artifact["size_in_bytes"] = 5_000_000
    calls = []

    def fetch(repository, token, endpoint):
        calls.append(endpoint)
        if "workflows/" in endpoint:
            assert f"head_sha={previous}" in endpoint
            return {"total_count": 1, "workflow_runs": [run]}
        if "/jobs?" in endpoint:
            return {"total_count": 1, "jobs": [job]}
        assert "/artifacts?name=hunter-incremental-shadow-101-1" in endpoint
        return (
            {"total_count": 0, "artifacts": []}
            if defect == "absent-artifact"
            else {"total_count": 1, "artifacts": [artifact]}
        )

    monkeypatch.setattr(reuse, "_fetch", fetch)
    observed = reuse.find_shadow_source("fafa33/Project-Hunter", "fixture", 854, base, previous)
    assert (observed is not None) == (defect is None)
    assert 1 <= len(calls) <= 3


def test_532_verified_shadow_observation_archive_rejects_digest_mismatch_and_extra_file():
    import hashlib
    import io
    import json
    import zipfile

    def archive(extra=False):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            z.writestr("shadow.json", json.dumps({"head_sha": FOREIGN_HEAD}))
            if extra:
                z.writestr("unexpected.json", "{}")
        return buf.getvalue()

    payload = archive()
    assert reuse.verified_shadow_archive(payload, "sha256:" + hashlib.sha256(payload).hexdigest()) == {
        "head_sha": FOREIGN_HEAD
    }
    assert reuse.verified_shadow_archive(payload, "sha256:" + "0" * 64) is None
    extra = archive(True)
    assert reuse.verified_shadow_archive(extra, "sha256:" + hashlib.sha256(extra).hexdigest()) is None


def test_532_shadow_missing_green_unit_is_not_erased_from_denominator():
    old = "tests/test_a.py::test_a"
    current_node = "tests/test_b.py::test_b"
    identity = {
        "repository": "fafa33/Project-Hunter",
        "pr": 854,
        "base_sha": "c" * 40,
        "definition_digest": "d" * 64,
        "environment_digest": "e" * 64,
    }
    plan = {
        **identity,
        "head_sha": HEAD,
        "run_id": 202,
        "run_attempt": 1,
        "impact": {"linear": True, "full_required": False, "affected_paths": []},
        "expected_source": {
            "head_sha": FOREIGN_HEAD,
            "run_id": 101,
            "run_attempt": 1,
            "job_id": 1001,
            "artifact_id": 10,
            "artifact_digest": "sha256:" + "1" * 64,
        },
    }
    previous = {
        **identity,
        "head_sha": FOREIGN_HEAD,
        "run_id": 101,
        "run_attempt": 1,
        "authoritative": False,
        "execution": "full",
        "exitstatus": 0,
        "collection_complete": True,
        "collection": [old, current_node],
        "units": {old: {"outcome": "passed", "seconds": 1}, current_node: {"outcome": "passed", "seconds": 1}},
    }
    current = {
        "authoritative": False,
        "execution": "full",
        "exitstatus": 0,
        "collection_complete": True,
        "collection": [current_node],
        "units": {current_node: {"outcome": "passed", "seconds": 1}},
    }
    report = reuse.compare_shadow_observations(plan, current, previous)
    assert old in report["missing_prior_units"] and old in report["observed_escapes"]
    assert report["sample_eligible"] is False
    assert report["would_preserve"] == []


def test_532_shadow_download_binds_archive_id_and_never_forwards_token(monkeypatch):
    import hashlib
    import io
    import json
    import urllib.error
    import zipfile
    from email.message import Message
    from types import SimpleNamespace

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        archive.writestr("shadow.json", json.dumps({"head_sha": FOREIGN_HEAD}))
    payload = buf.getvalue()
    digest = "sha256:" + hashlib.sha256(payload).hexdigest()
    calls = []

    def open_request(request, timeout):
        calls.append(request)
        if len(calls) == 1:
            headers = Message()
            headers["Location"] = "https://production.blob.core.windows.net/fixture/zip?signature=example"
            raise urllib.error.HTTPError(request.full_url, 302, "redirect", headers, io.BytesIO())
        return io.BytesIO(payload)

    monkeypatch.setattr(reuse.urllib.request, "build_opener", lambda *args: SimpleNamespace(open=open_request))
    source = {"artifact_id": 42, "artifact_digest": digest, "artifact_size": len(payload)}
    assert reuse.download_shadow_artifact("fafa33/Project-Hunter", "fixture-token", source) == {
        "head_sha": FOREIGN_HEAD
    }
    assert calls[0].full_url.endswith("/actions/artifacts/42/zip")
    assert calls[0].get_header("Authorization") == "Bearer fixture-token"
    assert calls[1].get_header("Authorization") is None
    calls.clear()
    source["artifact_digest"] = "sha256:" + "0" * 64
    assert reuse.download_shadow_artifact("fafa33/Project-Hunter", "fixture-token", source) is None


def test_532_shadow_zero_prediction_is_not_successful_sample():
    import hashlib
    import json

    node = "tests/test_a.py::test_a"
    identity = {
        "repository": "fafa33/Project-Hunter",
        "pr": 854,
        "base_sha": "c" * 40,
        "definition_digest": "d" * 64,
        "environment_digest": "e" * 64,
    }
    plan = {
        **identity,
        "head_sha": HEAD,
        "run_id": 202,
        "run_attempt": 1,
        "impact": {"linear": True, "full_required": False, "affected_paths": []},
        "expected_source": {
            "head_sha": FOREIGN_HEAD,
            "run_id": 101,
            "run_attempt": 1,
            "job_id": 1001,
            "artifact_id": 10,
            "artifact_digest": "sha256:" + "1" * 64,
        },
        "source_bytes_verified": True,
        "current_inputs": {},
        "previous_inputs": {},
    }
    current = {
        "authoritative": False,
        "execution": "full",
        "exitstatus": 0,
        "collection_complete": True,
        "collection": [node],
        "units": {node: {"outcome": "passed", "seconds": 1}},
    }
    previous = {
        **current,
        **identity,
        "head_sha": FOREIGN_HEAD,
        "run_id": 101,
        "run_attempt": 1,
        "schema": receipts.INCREMENTAL_SHADOW_SCHEMA,
        "freshly_executed": [node],
        "unit_input_digests": {},
    }
    previous["receipt_digest"] = receipts.incremental_shadow_receipt_digest(previous)
    report = reuse.compare_shadow_observations(plan, current, previous)
    assert report["sample_eligible"] is False and report["would_preserve"] == []
    # A qualified current digest but no proven identical prior digest is also zero.
    plan["current_inputs"] = {node: "a" * 64}
    plan["previous_inputs"] = {node: "a" * 64}
    previous["unit_input_digests"] = {
        node: hashlib.sha256(
            json.dumps(
                ["b" * 64, hashlib.sha256(json.dumps([node], separators=(",", ":")).encode()).hexdigest()],
                separators=(",", ":"),
            ).encode()
        ).hexdigest()
    }
    previous["receipt_digest"] = receipts.incremental_shadow_receipt_digest(previous)
    assert reuse.compare_shadow_observations(plan, current, previous)["sample_eligible"] is False


@pytest.mark.parametrize("problem", [None, "failed", "unqualified", "changed", "foreign", "expired", "unverified"])
def test_532_local_preventive_unit_reuse_refuses_uncertain_or_untrusted_evidence(problem):
    now = datetime(2026, 12, 28, tzinfo=UTC)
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
        "base": "c" * 40,
        "source_created_at": now.isoformat(),
        "manifest": manifest,
        "unit_digest": receipts.preventive_unit_digest(manifest),
        "cases": [["tests.test_unit", "test_case"]],
    }
    current = dict(manifest)
    if problem == "failed":
        prior["result"] = "failed"
    elif problem == "unqualified":
        current["qualified"] = False
    elif problem == "changed":
        current["environment"] = "f" * 64
    elif problem == "foreign":
        prior["base"] = FOREIGN_HEAD
    elif problem == "expired":
        prior["source_created_at"] = (now - timedelta(days=8)).isoformat()
    result = reuse.reusable_preventive_unit(
        current, prior, base="c" * 40, source_verified=problem != "unverified", now=now
    )
    assert (result is not None) is (problem is None)


def test_532_local_preventive_signed_partial_survives_failure_restart_and_new_head(tmp_path, monkeypatch):
    """Native Git and SSH signature, not a mocked cache acceptance."""
    repo = tmp_path / "repo"
    repo.mkdir()
    key = tmp_path / "test-ephemeral-key"
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key)], check=True)
    signers = tmp_path / "test-signers"
    signers.write_text("test@example.invalid " + key.with_suffix(".pub").read_text())
    signer = receipts.PreventiveSigner(key, signers, "test@example.invalid")

    def git(*args):
        return subprocess.check_output(["git", *args], cwd=repo, stderr=subprocess.PIPE, text=True).strip()

    git("init")
    git("config", "user.email", "test@example.invalid")
    git("config", "user.name", "Test")
    git("config", "gpg.format", "ssh")
    git("config", "user.signingkey", str(key))
    git("config", "commit.gpgsign", "true")
    (repo / ".gitignore").write_text(".hunter/validation-receipts/\n")
    (repo / "tests").mkdir()
    (repo / "tests/test_a.py").write_text("def test_pass(): assert True\n")
    (repo / "tests/test_b.py").write_text("def test_fail(): assert False\n")
    (repo / "tests/test_c.py").write_text("def test_changed(): assert True\n")
    (repo / "unrelated.txt").write_text("before")
    git("add", ".")
    git("commit", "-m", "signed base")
    original = git("rev-parse", "HEAD")
    (repo / "unrelated.txt").write_text("first")
    git("add", ".")
    git("commit", "-m", "signed source")
    first = git("rev-parse", "HEAD")
    # HOME and injected config cannot replace the OS account signer policy.
    import pwd
    from types import SimpleNamespace

    trusted_home = tmp_path / "trusted-home"
    trusted_home.mkdir()
    (trusted_home / ".gitconfig").write_text(
        f'[gpg]\n    format = ssh\n[gpg "ssh"]\n    allowedSignersFile = {signers}\n'
        f"[user]\n    signingkey = {key}\n"
    )
    with monkeypatch.context() as patch:
        patch.setattr(pwd, "getpwuid", lambda _: SimpleNamespace(pw_dir=str(trusted_home)))
        patch.setenv("HOME", str(repo))
        patch.setenv("GIT_CONFIG_GLOBAL", str(repo / "forged-config"))
        patch.setenv("GITHUB_ACTIONS", "true")
        assert receipts.preventive_signer(repo, first) is None
        patch.delenv("GITHUB_ACTIONS", raising=False)
        assert receipts.preventive_signer(repo, first) == signer
    manifest = {"qualified": True, "environment": "fixed", "collection": ["tests/test_a.py::test_pass"]}
    cases = [["tests.test_a", "test_pass"]]
    run = reuse.LocalPreventiveRun(repo, original, first, signer, "definition", "environment")
    run.remember("tests/test_a.py", manifest, cases, passed=True)
    run.remember("tests/test_b.py", manifest, [], passed=False)
    run.remember("tests/test_c.py", manifest, cases, passed=True)
    assert run.seal("blocked")
    package = receipts.load_preventive_checkpoint(repo, signer)
    assert package["current"]["state"] == "blocked"
    assert package["units"]["tests/test_a.py"]["result"] == "passed"
    assert package["units"]["tests/test_b.py"]["result"] == "failed"
    (repo / "tests/test_b.py").write_text("def test_fail(): assert True\n")
    (repo / "tests/test_c.py").write_text("def test_changed(): assert 1 == 1\n")
    git("add", "tests/test_b.py", "tests/test_c.py")
    git("commit", "-m", "signed correction")
    second = git("rev-parse", "HEAD")
    resumed = reuse.LocalPreventiveRun(repo, original, second, signer, "definition", "environment")
    import hunter_ci_impact as impact

    from hunter.evidence_intelligence.engineering_context_authority import _capture_dependency_snapshot, _prepared_graph

    snap = _capture_dependency_snapshot(repo)
    prepared = (snap, _prepared_graph(snap))
    affected, ambiguous = impact._local_preventive_delta(repo, prepared, first, second)
    assert not ambiguous and affected == {"tests/test_b.py", "tests/test_c.py"}
    resumed.delta_resolver = lambda source: impact._local_preventive_delta(repo, prepared, source, second)
    prior = resumed.reuse("tests/test_a.py", manifest)
    assert prior is not None and prior["source_head"] == first
    assert resumed.reuse("tests/test_b.py", manifest) is None
    assert resumed.reuse("tests/test_c.py", manifest) is None
    assert resumed.reuse("tests/test_unrun.py", manifest) is None
    assert resumed.reuse("tests/test_a.py", {**manifest, "environment": "changed"}) is None
    resumed.remember_reuse("tests/test_a.py", prior)
    resumed.remember("tests/test_b.py", manifest, cases, passed=True)
    assert resumed.seal("passed")
    combined = receipts.load_preventive_checkpoint(repo, signer)
    assert combined["current"]["head"] == second
    assert combined["current"]["units"]["tests/test_a.py"]["outcome"] == "reused"
    assert combined["current"]["units"]["tests/test_b.py"]["outcome"] == "executed"
    # Same package with a broken signature does not survive re-open.
    path = receipts.preventive_checkpoint_path(repo)
    import base64
    import json

    envelope = json.loads(path.read_bytes())
    envelope["signature"] = base64.b64encode(b"forged").decode()
    path.write_text(json.dumps(envelope))
    assert receipts.load_preventive_checkpoint(repo, signer) is None
    with monkeypatch.context() as patch:
        patch.setenv("GIT_DIR", str(tmp_path / "fake.git"))
        patch.setenv("GIT_CONFIG_COUNT", "1")
        patch.setenv("GIT_CONFIG_KEY_0", "gpg.format")
        patch.setenv("GIT_CONFIG_VALUE_0", "openpgp")
        assert receipts._run_preventive_git(repo, "rev-parse", "HEAD") == second
        patch.setattr(receipts, "store_preventive_checkpoint", lambda *args: False)
        assert not resumed.remember("tests/test_new.py", manifest, cases, passed=True)
        assert "tests/test_new.py" not in resumed.units and "tests/test_new.py" not in resumed.current


def test_532_local_preventive_requires_exact_collection():
    import hunter_ci_impact as impact

    collected = ["tests/test_unit.py::test_a[1]", "tests/test_unit.py::test_a[2]"]
    assert impact._checkpoint_matches_collection(
        [["tests.test_unit", "test_a[1]"], ["tests.test_unit", "test_a[2]"]], collected
    )
    assert not impact._checkpoint_matches_collection([["tests.test_unit", "test_a[1]"]], collected)
    assert not impact._checkpoint_matches_collection(
        [["tests.test_unit", "test_a[1]"], ["tests.test_unit", "test_a[1]"]], collected
    )
    # Actual native receipt false refusal: opaque parameter IDs may contain
    # colons that are neither class qualifiers nor the JUnit separator.
    name = r"test_a_code_outside_the_failed_vocabulary_is_never_echoed[EXECUTION_NOT_COMPLETED\n::warning::x]"
    native = f"tests/test_unit.py::{name}"
    assert impact._checkpoint_matches_collection([["tests.test_unit", name]], [native])
    assert impact._junit_case_identity(f"tests.test_unit::{name}") == ("tests.test_unit", name)
    assert impact._junit_selector_identity(f"tests/test_unit.py::TestContract::{name}") == (
        "tests.test_unit.TestContract",
        name,
    )
    assert not impact._checkpoint_matches_collection([["tests.test_unit", name + "different"]], [native])


def test_532_environment_fast_witness_rejects_restored_mtime(tmp_path, monkeypatch):
    """Signed prior byte digest is reused only while OS file identity is stable."""
    import os

    path = tmp_path / "installed.py"
    path.write_text("before")

    def inventory(env, root):
        stamp = receipts._preventive_file_stamp(path)
        return (
            receipts.preventive_unit_digest({"stamp": stamp}),
            {path: stamp},
            True,
            receipts.preventive_unit_digest({"mode": stamp[2]}),
        )

    monkeypatch.setattr(receipts, "_preventive_environment_inventory", inventory)
    first = receipts.preventive_environment_snapshot({})
    before = path.stat()
    assert receipts.preventive_environment_snapshot({}, previous=first) == first
    path.write_text("after!")
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    second = receipts.preventive_environment_snapshot({}, previous=first)
    assert path.stat().st_mtime_ns == before.st_mtime_ns
    assert path.stat().st_size == before.st_size
    assert second["stat"] != first["stat"] and second["bytes"] != first["bytes"]
    assert second["identity"] != first["identity"]


def test_532_environment_semantic_witness_rehashes_metadata_and_preserves_equivalent_context(tmp_path, monkeypatch):
    """Stat is a revalidation trigger, not interchangeable with execution semantics."""
    import os

    path = tmp_path / "installed.py"
    path.write_text("before")

    def inventory(env, root):
        stamp = receipts._preventive_file_stamp(path)
        return (
            receipts.preventive_unit_digest({"stamp": stamp, "env": sorted(env.items())}),
            {path: stamp},
            True,
            receipts.preventive_unit_digest({"mode": stamp[2], "env": sorted(env.items())}),
        )

    monkeypatch.setattr(receipts, "_preventive_environment_inventory", inventory)
    first = receipts.preventive_environment_snapshot({"LANG": "C"})
    prior = path.stat()
    legacy = {key: first[key] for key in ("stat", "bytes", "identity", "git_safe")}
    bridge = receipts.preventive_environment_snapshot({"LANG": "C"}, previous=legacy)
    assert bridge["identity"] == first["identity"] and bridge["semantic"] == first["semantic"]
    os.utime(path, ns=(prior.st_atime_ns, prior.st_mtime_ns + 1_000_000_000))
    unsealed = receipts.preventive_environment_snapshot({"LANG": "C"}, previous=first)
    assert unsealed["identity"] != first["identity"]
    assert receipts.preventive_environment_snapshot({"LANG": "C"}, previous=legacy)["identity"] != first["identity"]
    # Only the existing terminal seal of the authenticated previous native
    # run may attest stability; this is a fixture of that signed state.
    sealed = {**first, "terminal_stable": "yes"}
    touched = receipts.preventive_environment_snapshot({"LANG": "C"}, previous=sealed)
    assert touched["stat"] != first["stat"] and touched["bytes"] == first["bytes"]
    assert touched["identity"] == first["identity"] and touched["terminal_stable"] == "no"
    changed_env = receipts.preventive_environment_snapshot({"LANG": "it_IT.UTF-8"}, previous=touched)
    assert changed_env["identity"] != touched["identity"]
    os.chmod(path, 0o700)
    changed_mode = receipts.preventive_environment_snapshot({"LANG": "C"}, previous=touched)
    assert changed_mode["identity"] != touched["identity"]
    path.write_text("after!")
    os.utime(path, ns=(prior.st_atime_ns, prior.st_mtime_ns))
    changed_bytes = receipts.preventive_environment_snapshot({"LANG": "C"}, previous=changed_mode)
    assert changed_bytes["bytes"] != first["bytes"] and changed_bytes["identity"] != first["identity"]


def test_532_verified_collection_reuse_requires_fresh_exact_nodes(tmp_path):
    import hunter_ci_impact as impact

    tests = tmp_path / "tests"
    tests.mkdir()
    first = "tests/test_a.py::test_a"
    second = "tests/test_b.py::test_b"
    (tests / "test_a.py").write_text("import pytest\n@pytest.mark.parametrize('x',[1,2])\ndef test_a(x): assert x\n")
    (tests / "test_b.py").write_text("def test_b(): assert True\n")
    summary, counts, nodes = impact._collect_selected_batches(
        tmp_path, (first, second), impact.preventive_environment(), focused_files=(), focused_nodes=()
    )
    assert summary["state"] == "collectable_not_executed" and counts["tests/test_a.py"] == 2
    assert not impact._checkpoint_matches_collection([["tests.test_a", "test_a[1]"]], nodes["tests/test_a.py"])


def test_532_local_checkpoint_resume_keeps_hosted_independent(monkeypatch, tmp_path):
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    assert reuse.LocalPreventiveRun.open(tmp_path, HEAD, HEAD, {}) is None


def test_532_local_package_unknown_is_scoped_to_its_consumers(tmp_path):
    """A dynamic consumer stays unproven, not every unrelated static package."""
    import hunter_ci_impact as impact

    from hunter.evidence_intelligence.engineering_context_authority import _capture_dependency_snapshot, _prepared_graph

    repo = tmp_path / "repo"
    repo.mkdir()

    def git(*args):
        return subprocess.check_output(["git", *args], cwd=repo, stderr=subprocess.PIPE, text=True).strip()

    git("init")
    git("config", "user.email", "test@example.invalid")
    git("config", "user.name", "Test")
    git("config", "commit.gpgsign", "false")
    (repo / "src").mkdir()
    (repo / "tests").mkdir()
    (repo / "src/core.py").write_text("value = 1\n")
    (repo / "src/dynamic.py").write_text(
        "from core import value\nimport importlib\ndef load(name): return importlib.import_module(name)\n"
    )
    (repo / "src/other.py").write_text("value = 3\n")
    (repo / "tests/test_affected.py").write_text("from core import value\ndef test_value(): assert value\n")
    (repo / "tests/test_uncertain.py").write_text("from dynamic import load\ndef test_dynamic(): assert load\n")
    (repo / "tests/test_independent.py").write_text("from other import value\ndef test_other(): assert value\n")
    git("add", ".")
    git("commit", "-m", "source")
    source = git("rev-parse", "HEAD")
    (repo / "src/core.py").write_text("value = 2\n")
    git("add", "src/core.py")
    git("commit", "-m", "limited correction")
    head = git("rev-parse", "HEAD")
    snapshot = _capture_dependency_snapshot(repo)
    prepared = (snapshot, _prepared_graph(snapshot))
    affected, global_unknown = impact._local_preventive_delta(repo, prepared, source, head)
    assert not global_unknown
    assert {"tests/test_affected.py", "tests/test_uncertain.py"} <= affected
    assert "tests/test_independent.py" not in affected


def test_532_native_definition_separates_full_proof_consumers(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    (repo / "scripts").mkdir(parents=True)
    receipt = repo / "scripts/hunter_validation_receipt.py"
    reuse_file = repo / "scripts/hunter_validation_reuse.py"

    def git(*args):
        return subprocess.check_output(["git", *args], cwd=repo, stderr=subprocess.PIPE, text=True).strip()

    git("init")
    git("config", "user.email", "test@example.invalid")
    git("config", "user.name", "Test")
    git("config", "commit.gpgsign", "false")
    monkeypatch.setattr(
        receipts,
        "DEFINITION_PATHS",
        (
            "scripts/hunter_validation_receipt.py",
            "scripts/hunter_validation_reuse.py",
        ),
    )
    old_receipt = (
        "from __future__ import annotations\nimport re\n"
        "def live_contract_identity(root): return 'old'\n"
        "def current_identity(root): return live_contract_identity(root)\n"
        "def record(root): return current_identity(root)\n"
        "def preventive_signer(root, head):\n"
        "    def record(): return 'native'\n"
        "    return record()\n"
    )
    old_reuse = (
        "REVIEW_METADATA_PATHS = frozenset({'.hunter/pre-ready-hostile-review.json'})\n"
        "def compute_tested_tree_digest(root, head_sha): return head_sha in REVIEW_METADATA_PATHS\n"
        "def verify_equivalence(root, head_sha): return compute_tested_tree_digest(root, head_sha)\n"
        "class LocalPreventiveRun:\n    def remember(self): return True\n"
    )
    receipt.write_text(old_receipt)
    reuse_file.write_text(old_reuse)
    git("add", ".")
    git("commit", "-m", "signed-definition source")
    source = git("rev-parse", "HEAD")
    definition = receipts.definition_identity(repo)
    updated_receipt = old_receipt.replace(
        "def live_contract_identity(root): return 'old'",
        "_REMOTE_OWNER_REPO = re.compile('^repo$')\n"
        "def repository_from_remotes(root=None): return _REMOTE_OWNER_REPO.match(root)\n"
        "def live_contract_identity(root): return repository_from_remotes(root)",
    )
    updated_reuse = old_reuse.replace(
        "REVIEW_METADATA_PATHS = frozenset({'.hunter/pre-ready-hostile-review.json'})\n", ""
    ).replace("head_sha in REVIEW_METADATA_PATHS", "head_sha == '.hunter/pre-ready-hostile-review.json'")
    receipt.write_text(updated_receipt)
    reuse_file.write_text(updated_reuse)
    git("add", ".")
    git("commit", "-m", "full receipt contract only")
    head = git("rev-parse", "HEAD")
    assert receipts.definition_identity(repo) != definition
    assert receipts.local_preventive_definition_compatible(repo, source, head, definition)
    assert not receipts.local_preventive_definition_compatible(repo, source, head, "0" * 64)

    receipt.write_text(updated_receipt.replace("return 'native'", "return current_identity(root)"))
    git("add", ".")
    git("commit", "-m", "native consumer indirectly reaches full receipt")
    assert not receipts.local_preventive_definition_compatible(repo, source, git("rev-parse", "HEAD"), definition)

    receipt.write_text(updated_receipt.replace("return 'native'", "return live_contract_identity(root)"))
    git("add", ".")
    git("commit", "-m", "native consumer reaches full receipt")
    assert not receipts.local_preventive_definition_compatible(repo, source, git("rev-parse", "HEAD"), definition)

    receipt.write_text(
        updated_receipt.replace(
            "return repository_from_remotes(root)", "globals()['native'] = None; return repository_from_remotes(root)"
        )
    )
    git("add", ".")
    git("commit", "-m", "opaque global state mutation")
    assert not receipts.local_preventive_definition_compatible(repo, source, git("rev-parse", "HEAD"), definition)

    receipt.write_text(updated_receipt.replace("re.compile('^repo$')", "load_mutable_state()"))
    git("add", ".")
    git("commit", "-m", "unproven initialization")
    assert not receipts.local_preventive_definition_compatible(repo, source, git("rev-parse", "HEAD"), definition)

    receipt.write_text(updated_receipt)
    reuse_file.write_text(updated_reuse.replace("return True", "return compute_tested_tree_digest('', '')"))
    git("add", ".")
    git("commit", "-m", "native consumer reaches tested tree")
    assert not receipts.local_preventive_definition_compatible(repo, source, git("rev-parse", "HEAD"), definition)


def test_532_local_definition_compatibility_requires_unchanged_execution_and_exact_source(tmp_path, monkeypatch):
    """Selection-only changes can preserve local execution evidence, never hosted proof."""
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "scripts").mkdir()
    path = repo / "scripts/hunter_ci_impact.py"

    def git(*args):
        return subprocess.check_output(["git", *args], cwd=repo, stderr=subprocess.PIPE, text=True).strip()

    git("init")
    git("config", "user.email", "test@example.invalid")
    git("config", "user.name", "Test")
    git("config", "commit.gpgsign", "false")
    monkeypatch.setattr(receipts, "DEFINITION_PATHS", ("scripts/hunter_ci_impact.py",))
    path.write_text("def _local_preventive_delta(): return True\ndef _execute_selector_batch(): return 1\n")
    git("add", ".")
    git("commit", "-m", "source")
    source = git("rev-parse", "HEAD")
    definition = receipts.definition_identity(repo)
    path.write_text("def _local_preventive_delta(): return False\ndef _execute_selector_batch(): return 1\n")
    git("add", ".")
    git("commit", "-m", "selection change")
    head = git("rev-parse", "HEAD")
    assert receipts.definition_identity(repo) != definition
    assert receipts.local_preventive_definition_compatible(repo, source, head, definition)
    assert not receipts.local_preventive_definition_compatible(repo, source, head, "0" * 64)
    path.write_text("def _local_preventive_delta(): return False\ndef _execute_selector_batch(): return 0\n")
    git("add", ".")
    git("commit", "-m", "execution change")
    assert not receipts.local_preventive_definition_compatible(repo, source, git("rev-parse", "HEAD"), definition)
    path.write_text(
        "@alter_executor()\ndef _local_preventive_delta(): return False\ndef _execute_selector_batch(): return 1\n"
    )
    git("add", ".")
    git("commit", "-m", "selection definition side effect")
    assert not receipts.local_preventive_definition_compatible(repo, source, git("rev-parse", "HEAD"), definition)

    # Forwarding the exact authenticated Base is a selection-only change;
    # neither an arbitrary caller value nor a changed test-body executor is
    # equivalent to the original definition.
    source_code = (
        "from __future__ import annotations\n"
        "def _local_preventive_delta(): return True\n"
        "def execute_obligations(incremental): return _local_preventive_delta()\n"
        "def _execute_selector_batch(): return 1\n"
    )
    path.write_text(source_code)
    git("add", ".")
    git("commit", "-m", "exact before-Base definition")
    source = git("rev-parse", "HEAD")
    definition = receipts.definition_identity(repo)
    updated = source_code.replace(
        "def _local_preventive_delta():", "def _local_preventive_delta(*, trusted_base=None):"
    ).replace("return _local_preventive_delta()", "return _local_preventive_delta(trusted_base=incremental.base)")
    path.write_text(updated)
    git("add", ".")
    git("commit", "-m", "forward authenticated Base")
    assert receipts.local_preventive_definition_compatible(repo, source, git("rev-parse", "HEAD"), definition)
    path.write_text(updated.replace("trusted_base=incremental.base", "trusted_base=incremental.head"))
    git("add", ".")
    git("commit", "-m", "substituted untrusted Base")
    assert not receipts.local_preventive_definition_compatible(repo, source, git("rev-parse", "HEAD"), definition)

    # Structural planning reachability, including a new literal default, is
    # not a native body revision. No helper-name exemption is needed.
    before = (
        "from __future__ import annotations\n"
        "def fixture_scope(): return True\n"
        "def _local_preventive_manifests(): return fixture_scope()\n"
        "def _execute_selector_batch(): return 1\n"
    )
    path.write_text(before)
    git("add", ".")
    git("commit", "-m", "signed structure before planning growth")
    source = git("rev-parse", "HEAD")
    definition = receipts.definition_identity(repo)
    after = before.replace("fixture_scope():", "fixture_scope(*, shared=False):").replace(
        "return fixture_scope()", "return fixture_scope(shared=True)"
    )
    path.write_text(after)
    git("add", ".")
    git("commit", "-m", "planning-only structural correction")
    assert receipts.local_preventive_definition_compatible(repo, source, git("rev-parse", "HEAD"), definition)
    path.write_text(after.replace("return True", "globals()['executor'] = None; return True"))
    git("add", ".")
    git("commit", "-m", "attempted executor mutation in planner")
    assert not receipts.local_preventive_definition_compatible(repo, source, git("rev-parse", "HEAD"), definition)
    path.write_text(after.replace("return 1", "return 2"))
    git("add", ".")
    git("commit", "-m", "actual invocation changed")
    assert not receipts.local_preventive_definition_compatible(repo, source, git("rev-parse", "HEAD"), definition)

    # An opaque-partition refinement may evolve structurally without revoking
    # identical body execution. It is not a trusted helper-name exemption.
    before = (
        "from __future__ import annotations\n"
        "def _refine_opaque_functional_partitions(): return (1,)\n"
        "def _local_preventive_manifests(): return _refine_opaque_functional_partitions()\n"
        "def _execute_selector_batch(): return 1\n"
    )
    path.write_text(before)
    git("add", ".")
    git("commit", "-m", "signed opaque refinement definition")
    source = git("rev-parse", "HEAD")
    definition = receipts.definition_identity(repo)
    after = before.replace("return (1,)", "return (1, 2)")
    path.write_text(after)
    git("add", ".")
    git("commit", "-m", "changed only independent plan partition")
    assert receipts.local_preventive_definition_compatible(repo, source, git("rev-parse", "HEAD"), definition)
    path.write_text(
        after.replace(
            "def _execute_selector_batch(): return 1",
            "def _execute_selector_batch(): return _refine_opaque_functional_partitions()",
        )
    )
    git("add", ".")
    git("commit", "-m", "execution consumes changed partition helper")
    assert not receipts.local_preventive_definition_compatible(repo, source, git("rev-parse", "HEAD"), definition)
    path.write_text(after.replace("return (1, 2)", "globals()['executor'] = None; return (1, 2)"))
    git("add", ".")
    git("commit", "-m", "partition helper mutates native execution")
    assert not receipts.local_preventive_definition_compatible(repo, source, git("rev-parse", "HEAD"), definition)


def test_532_local_signed_package_survives_proven_selection_definition_migration(tmp_path, monkeypatch):
    import hunter_ci_impact as impact

    from hunter.evidence_intelligence.engineering_context_authority import _capture_dependency_snapshot, _prepared_graph

    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "scripts").mkdir()
    (repo / "tests").mkdir()
    (repo / ".gitignore").write_text(".hunter/validation-receipts/\n")
    (repo / "tests/test_independent.py").write_text("def test_one(): assert True\n")
    path = repo / "scripts/hunter_ci_impact.py"
    path.write_text("def _local_preventive_delta(): return True\ndef _execute_selector_batch(): return 1\n")
    key = tmp_path / "fixture-key"
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key)], check=True)
    signers = tmp_path / "signers"
    signers.write_text("test@example.invalid " + key.with_suffix(".pub").read_text())
    signer = receipts.PreventiveSigner(key, signers, "test@example.invalid")

    def git(*args):
        return subprocess.check_output(["git", *args], cwd=repo, stderr=subprocess.PIPE, text=True).strip()

    git("init")
    git("config", "user.email", "test@example.invalid")
    git("config", "user.name", "Test")
    git("config", "gpg.format", "ssh")
    git("config", "user.signingkey", str(key))
    git("config", "commit.gpgsign", "true")
    monkeypatch.setattr(receipts, "DEFINITION_PATHS", ("scripts/hunter_ci_impact.py",))
    git("add", ".")
    git("commit", "-m", "signed source")
    source = git("rev-parse", "HEAD")
    definition = receipts.definition_identity(repo)
    manifest = {
        "qualified": True,
        "definition": definition,
        "environment": "fixed",
        "collection": ["tests/test_independent.py::test_one"],
    }
    run = reuse.LocalPreventiveRun(repo, source, source, signer, definition, "fixed")
    assert run.remember("tests/test_independent.py", manifest, [["tests.test_independent", "test_one"]], passed=True)
    path.write_text("def _local_preventive_delta(): return False\ndef _execute_selector_batch(): return 1\n")
    git("add", ".")
    git("commit", "-m", "signed selection correction")
    head = git("rev-parse", "HEAD")
    new_definition = receipts.definition_identity(repo)
    resumed = reuse.LocalPreventiveRun(repo, source, head, signer, new_definition, "fixed")
    snap = _capture_dependency_snapshot(repo)
    prepared = (snap, _prepared_graph(snap))
    resumed.delta_resolver = lambda old: impact._local_preventive_delta(
        repo, prepared, old, head, definition_gate=resumed.definition_compatible_source
    )
    prior = resumed.reuse("tests/test_independent.py", {**manifest, "definition": new_definition})
    assert prior is not None
    assert prior["source_head"] == source and prior["manifest"]["definition"] == definition
    assert (
        resumed.reuse("tests/test_independent.py", {**manifest, "definition": new_definition, "environment": "wrong"})
        is None
    )

    path.write_text("def _local_preventive_delta(): return False\ndef _execute_selector_batch(): return 0\n")
    git("add", ".")
    git("commit", "-m", "actual body executor changed")
    changed = git("rev-parse", "HEAD")
    changed_definition = receipts.definition_identity(repo)
    rejected = reuse.LocalPreventiveRun(repo, source, changed, signer, changed_definition, "fixed")
    changed_snapshot = _capture_dependency_snapshot(repo)
    changed_prepared = (changed_snapshot, _prepared_graph(changed_snapshot))
    rejected.delta_resolver = lambda old: impact._local_preventive_delta(
        repo, changed_prepared, old, changed, definition_gate=rejected.definition_compatible_source
    )
    assert rejected.reuse("tests/test_independent.py", {**manifest, "definition": changed_definition}) is None


def test_532_checkpoint_storage_recovers_large_repeated_plan_without_raising_bounds(tmp_path, monkeypatch):
    import base64
    import hashlib
    import json
    import lzma
    import zlib

    key = tmp_path / "fixture-storage-key"
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key)], check=True)
    signers = tmp_path / "signers"
    signers.write_text("test@example.invalid " + key.with_suffix(".pub").read_text())
    signer = receipts.PreventiveSigner(key, signers, "test@example.invalid")
    # The same immutable native inventory appears in separated parts of a
    # checkpoint, beyond the legacy compression window. No actual test bodies.
    inventory = [hashlib.sha256(str(i).encode()).hexdigest() for i in range(1600)]
    document = {
        "schema": receipts.PREVENTIVE_CHECKPOINT_SCHEMA,
        "trusted_proof": False,
        "units": {},
        "current": {"plan": {"inventory": inventory}},
        "plans": {"prior": {"inventory": inventory}},
    }
    data = receipts._preventive_bytes(document)
    fast = len(base64.b64encode(lzma.compress(data, preset=3)))
    tight = len(base64.b64encode(lzma.compress(data, preset=6))) + 1024
    assert len(base64.b64encode(zlib.compress(data))) > fast > tight
    monkeypatch.setattr(receipts, "_PREVENTIVE_WIRE_LIMIT", tight)
    path = receipts.preventive_checkpoint_path(tmp_path)
    path.parent.mkdir(parents=True)
    # Authentic legacy XZ evidence remains readable, including the bounded
    # fallback used before the structurally growing signed root.
    legacy = receipts._preventive_bytes(
        {
            "payload": base64.b64encode(lzma.compress(data, preset=6)).decode(),
            "signature": base64.b64encode(signer.sign(data)).decode(),
        }
    )
    path.write_bytes(legacy)
    assert receipts.load_preventive_checkpoint(tmp_path, signer) == document
    envelope = json.loads(legacy)
    encoded = base64.b64decode(envelope["payload"])
    envelope["payload"] = base64.b64encode(encoded + lzma.compress(b"extra")).decode()
    path.write_text(json.dumps(envelope))
    assert receipts.load_preventive_checkpoint(tmp_path, signer) is None
    path.write_bytes(legacy)
    with monkeypatch.context() as legacy_bound:
        legacy_bound.setattr(receipts, "_PREVENTIVE_RAW_LIMIT", len(data) - 1)
        assert receipts.load_preventive_checkpoint(tmp_path, signer) is None
    assert receipts.store_preventive_checkpoint(tmp_path, document, signer)
    legacy_digest = hashlib.sha256(legacy).hexdigest()
    assert receipts.recover_preventive_checkpoint(tmp_path, signer, legacy_digest) == (
        document,
        None,
    )
    generation = path.read_bytes()
    generation_digest = hashlib.sha256(generation).hexdigest()
    # Natural growth beyond both whole-document bounds is allowed; each
    # content-addressed page and signed root is independently bounded.
    monkeypatch.setattr(receipts, "_PREVENTIVE_RAW_LIMIT", len(data) - 1)
    grown = {
        **document,
        "plans": {str(i): {"inventory": inventory[i:] + inventory[:i]} for i in range(7)},
    }
    assert len(receipts._preventive_bytes(grown)) > receipts._PREVENTIVE_RAW_LIMIT
    assert receipts.store_preventive_checkpoint(tmp_path, grown, signer)
    assert receipts.load_preventive_checkpoint(tmp_path, signer) == grown
    assert receipts.recover_preventive_checkpoint(tmp_path, signer, generation_digest) == (document, legacy_digest)
    current = path.read_bytes()
    raw_root = receipts._preventive_decode_envelope(current, signer)
    objects = path.parent / "preventive.objects"
    assert len(current) <= tight and all(item.stat().st_size <= tight for item in objects.iterdir())
    page = objects / raw_root["root"]
    original = page.read_bytes()
    page.write_bytes(original + b"bad")
    assert receipts.load_preventive_checkpoint(tmp_path, signer) is None
    page.write_bytes(original)
    assert receipts.load_preventive_checkpoint(tmp_path, signer) == grown
    page.unlink()
    assert receipts.load_preventive_checkpoint(tmp_path, signer) is None
    page.symlink_to(path)
    assert receipts.load_preventive_checkpoint(tmp_path, signer) is None
    page.unlink()
    page.write_bytes(original)
    path.write_text("{}")
    assert receipts.load_preventive_checkpoint(tmp_path, signer) is None
    assert receipts.recover_preventive_checkpoint(tmp_path, signer, generation_digest) == (document, legacy_digest)
    path.write_bytes(current)
    # Independent recovery and atomic refusal preserve every earlier root.
    too_large = {**grown, "oversized_individual_value": "x" * (tight + 1)}
    assert not receipts.store_preventive_checkpoint(tmp_path, too_large, signer)
    assert path.read_bytes() == current
    assert receipts.load_preventive_checkpoint(tmp_path, signer) == grown
    # Native writer authenticates once and updates just changed records and
    # bounded reference pages; unchanged large prior generations never serialize again.
    before, writer = receipts.open_preventive_checkpoint(tmp_path, signer)
    assert before == grown
    one = {
        **grown,
        "units": {"a": {"result": "passed"}},
        "current": {**grown["current"], "units": {"a": {"outcome": "executed"}}},
    }
    assert receipts.store_preventive_checkpoint(tmp_path, one, signer, writer, {"a"}, {"a"}, False)
    first_root = hashlib.sha256(path.read_bytes()).hexdigest()
    two = {
        **one,
        "units": {**one["units"], "b": {"result": "passed"}},
        "current": {**one["current"], "units": {**one["current"]["units"], "b": {"outcome": "executed"}}},
    }
    canonical = receipts._preventive_bytes
    observed = []

    def measured(value):
        data = canonical(value)
        observed.append(len(data))
        return data

    with monkeypatch.context() as hot:
        hot.setattr(receipts, "_preventive_bytes", measured)
        assert receipts.store_preventive_checkpoint(tmp_path, two, signer, writer, {"b"}, {"b"}, False)
    assert sum(observed) < len(data)
    assert receipts.load_preventive_checkpoint(tmp_path, signer) == two
    assert receipts.recover_preventive_checkpoint(tmp_path, signer, first_root)[0] == one
    # Terminal validation cannot rely on stale in-memory index trust or a
    # forgotten dirty key; old signed root remains independently recoverable.
    terminal_root = path.read_bytes()
    omitted = {**two, "units": {**two["units"], "c": {"result": "passed"}}}
    assert not receipts.store_preventive_checkpoint(tmp_path, omitted, signer, writer, set(), set(), True)
    assert path.read_bytes() == terminal_root
    immutable = objects / writer.fields["plans"]
    valid_page = immutable.read_bytes()
    immutable.write_bytes(valid_page + b"bad")
    assert not receipts.store_preventive_checkpoint(tmp_path, two, signer, writer, set(), set(), True)
    assert path.read_bytes() == terminal_root
    immutable.write_bytes(valid_page)
    assert receipts.store_preventive_checkpoint(tmp_path, two, signer, writer, set(), set(), True)
    assert receipts.load_preventive_checkpoint(tmp_path, signer) == two


def test_532_packed_checkpoint_preserves_shared_native_plan_arrays(tmp_path, monkeypatch):
    import base64
    import hashlib
    import json
    import lzma

    key = tmp_path / "fixture-packed-key"
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key)], check=True)
    signers = tmp_path / "signers"
    signers.write_text("test@example.invalid " + key.with_suffix(".pub").read_text())
    signer = receipts.PreventiveSigner(key, signers, "test@example.invalid")
    native = [
        "tests/test_native.py::test_case[" + hashlib.sha256(str(i).encode()).hexdigest() + "]" for i in range(100)
    ]

    def plan(head):
        return {
            "head": head,
            "input_table": [["src/a.py", "100644 blob " + "a" * 40]],
            "order": ["package"],
            "packages": {
                "package": {
                    "tests": list(native),
                    "argv": list(native),
                    "functional_contracts": [],
                    "input_indices": [0],
                }
            },
        }

    document = {
        "schema": receipts.PREVENTIVE_CHECKPOINT_SCHEMA,
        "trusted_proof": False,
        "units": {},
        "current": {"plan": plan("new")},
        "plans": {"one": plan("one"), "two": plan("two")},
    }
    packed = receipts._pack_preventive_document(document)
    expanded = receipts._preventive_bytes(document)
    bound = max(len(packed), len(receipts._preventive_bytes(document["current"]["plan"]))) + 100
    assert len(expanded) > bound
    monkeypatch.setattr(receipts, "_PREVENTIVE_RAW_LIMIT", bound)
    # Preserve the old packed signed transport as an independent recovery
    # generation while exercising the same hostile legacy reader.
    path = receipts.preventive_checkpoint_path(tmp_path)
    path.parent.mkdir(parents=True)
    original = receipts._preventive_bytes(
        {
            "payload": base64.b64encode(lzma.compress(packed)).decode(),
            "signature": base64.b64encode(signer.sign(packed)).decode(),
        }
    )
    path.write_bytes(original)
    assert receipts.load_preventive_checkpoint(tmp_path, signer) == document
    forged = json.loads(packed)
    forged["document"]["current"]["plan"]["order"] = len(forged["pool"])
    payload = receipts._preventive_bytes(forged)
    signature = signer.sign(payload)
    path.write_bytes(
        receipts._preventive_bytes(
            {
                "payload": base64.b64encode(lzma.compress(payload)).decode(),
                "signature": base64.b64encode(signature).decode(),
            }
        )
    )
    assert receipts.load_preventive_checkpoint(tmp_path, signer) is None
    path.write_bytes(original)
    assert receipts.load_preventive_checkpoint(tmp_path, signer) == document
    digest = hashlib.sha256(original).hexdigest()
    assert receipts.store_preventive_checkpoint(tmp_path, document, signer)
    assert receipts.load_preventive_checkpoint(tmp_path, signer) == document
    assert receipts.recover_preventive_checkpoint(tmp_path, signer, digest) == (
        document,
        None,
    )


def test_532_local_package_plan_is_signed_before_execution_and_complete_on_seal(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".gitignore").write_text(".hunter/validation-receipts/\n")
    (repo / "tests").mkdir()
    for name in ("a", "b"):
        (repo / f"tests/test_{name}.py").write_text(f"def test_{name}(): assert True\n")
    key = tmp_path / "fixture-plan-key"
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key)], check=True)
    signers = tmp_path / "signers"
    signers.write_text("test@example.invalid " + key.with_suffix(".pub").read_text())
    signer = receipts.PreventiveSigner(key, signers, "test@example.invalid")

    def git(*args):
        return subprocess.check_output(["git", *args], cwd=repo, stderr=subprocess.PIPE, text=True).strip()

    git("init")
    git("config", "user.email", "test@example.invalid")
    git("config", "user.name", "Test")
    git("config", "gpg.format", "ssh")
    git("config", "user.signingkey", str(key))
    git("config", "commit.gpgsign", "true")
    git("add", ".")
    git("commit", "-m", "signed plan candidate")
    head = git("rev-parse", "HEAD")
    run = reuse.LocalPreventiveRun(repo, head, head, signer, "definition", "environment")
    import hunter_ci_impact as impact

    from hunter.evidence_intelligence.engineering_context_authority import _capture_dependency_snapshot, _prepared_graph

    files = ("tests/test_a.py", "tests/test_b.py")
    collection = {file: (f"{file}::test_{name}",) for file, name in zip(files, ("a", "b"), strict=True)}
    obligations = [
        {"id": f"PO-{name}", "families": [f"DFF-{name}"], "selectors": collection[file], "consumer_selectors": []}
        for file, name in zip(files, ("a", "b"), strict=True)
    ]
    snapshot = _capture_dependency_snapshot(repo)
    manifests = impact._local_preventive_manifests(
        repo,
        (snapshot, _prepared_graph(snapshot)),
        run,
        tuple(node for nodes in collection.values() for node in nodes),
        files,
        (),
        collection,
        obligations,
    )
    signed = receipts.load_preventive_checkpoint(repo, signer)
    assert signed["current"]["state"] == "planned"
    plan = signed["current"]["plan"]
    assert set(plan["packages"]) == set(manifests) and not signed["current"]["units"]
    assert plan["order"] == list(files)
    assert signed["current"]["plan_sha256"] == receipts.preventive_unit_digest(plan)
    assert signed["current"]["plan_sha256"] not in signed.get("plans", {})
    assert not run.remember("tests/test_a.py", {**manifests["tests/test_a.py"], "argv": ["other"]}, [], passed=True)
    assert run.remember("tests/test_a.py", manifests["tests/test_a.py"], [["tests.test_a", "test_a"]], passed=True)
    assert not run.seal("passed")
    signed = receipts.load_preventive_checkpoint(repo, signer)
    assert signed["current"]["plan"] == plan and set(signed["current"]["units"]) == {"tests/test_a.py"}
    assert run.remember("tests/test_b.py", manifests["tests/test_b.py"], [], passed=False)
    assert run.seal("blocked")
    retry = reuse.LocalPreventiveRun(repo, head, head, signer, "definition", "environment")
    impact._local_preventive_manifests(
        repo,
        (snapshot, _prepared_graph(snapshot)),
        retry,
        tuple(node for nodes in collection.values() for node in nodes),
        files,
        (),
        collection,
        obligations,
    )
    restored = receipts.load_preventive_checkpoint(repo, signer)
    assert restored["current"]["plan"]["order"] == ["tests/test_b.py", "tests/test_a.py"]
    previously_passed = retry.reuse("tests/test_a.py", manifests["tests/test_a.py"])
    assert previously_passed is not None
    assert retry.reuse("tests/test_b.py", manifests["tests/test_b.py"]) is None
    assert retry.remember("tests/test_b.py", manifests["tests/test_b.py"], [["tests.test_b", "test_b"]], passed=True)
    retry.remember_reuse("tests/test_a.py", previously_passed)
    assert retry.seal("passed")
    signed = receipts.load_preventive_checkpoint(repo, signer)
    source_plan = signed["units"]["tests/test_a.py"]["source_plan_sha256"]
    assert signed["plans"][source_plan] == plan
    assert signed["current"]["plan"]["order"] == ["tests/test_b.py", "tests/test_a.py"]
    assert set(signed["current"]["units"]) == set(manifests)
    # Even an outer signed record cannot substitute a different source plan.
    signed["plans"][source_plan]["packages"]["tests/test_a.py"]["package_id"] = "0" * 64
    assert receipts.store_preventive_checkpoint(repo, signed, signer)
    forged = reuse.LocalPreventiveRun(repo, head, head, signer, "definition", "environment")
    assert forged.reuse("tests/test_a.py", manifests["tests/test_a.py"]) is None
    # Invalid signature is not equivalent to absent history: refuse before bodies.
    receipts.preventive_checkpoint_path(repo).write_text("{}")
    with pytest.raises(receipts.ValidationEvidenceUnavailable):
        reuse.LocalPreventiveRun(repo, head, head, signer, "definition", "environment")


def test_532_effective_shared_module_preserves_independent_native_package(tmp_path):
    import hunter_ci_impact as impact

    from hunter.evidence_intelligence.engineering_context_authority import _capture_dependency_snapshot, _prepared_graph

    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".gitignore").write_text(".hunter/validation-receipts/\n")
    (repo / "tests").mkdir()
    (repo / "src").mkdir()
    shared = repo / "src/shared.py"
    shared.write_text("VERSION = 1\ndef a(): return VERSION\ndef b(): return VERSION + 1\n")
    a, b = "tests/test_a.py", "tests/test_b.py"
    (repo / a).write_text("from shared import a\ndef test_a(): assert a() == 1\n")
    (repo / b).write_text("from shared import b\ndef test_b(): assert b() == 2\n")
    key = tmp_path / "fixture-effective-key"
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key)], check=True)
    signers = tmp_path / "signers"
    signers.write_text("test@example.invalid " + key.with_suffix(".pub").read_text())
    signer = receipts.PreventiveSigner(key, signers, "test@example.invalid")

    def git(*args):
        return subprocess.check_output(["git", *args], cwd=repo, stderr=subprocess.PIPE, text=True).strip()

    git("init")
    git("config", "user.name", "Test")
    git("config", "user.email", "test@example.invalid")
    git("config", "gpg.format", "ssh")
    git("config", "user.signingkey", str(key))
    git("config", "commit.gpgsign", "true")
    git("add", ".")
    git("commit", "-m", "initial shared component")
    base = git("rev-parse", "HEAD")
    nodes = (f"{a}::test_a", f"{b}::test_b")
    collection = {a: (nodes[0],), b: (nodes[1],)}
    obligations = [
        {"id": f"PO-{name}", "families": [f"DFF-{name}"], "selectors": [node], "consumer_selectors": []}
        for name, node in zip(("A", "B"), nodes, strict=True)
    ]

    def prepare(head):
        run = reuse.LocalPreventiveRun(repo, base, head, signer, "definition", "environment")
        snap = _capture_dependency_snapshot(repo)
        prepared = (snap, _prepared_graph(snap))
        manifests = impact._local_preventive_manifests(repo, prepared, run, nodes, (), (), collection, obligations)
        run.delta_resolver = lambda source: impact._local_preventive_delta(repo, prepared, source, head)
        run.package_delta_resolver = lambda source, manifest: impact._local_functional_package_delta(
            repo, prepared, source, head, manifest
        )
        return run, manifests

    env = impact.preventive_environment()
    env["PYTHONPATH"] = str(repo / "src")
    run, manifests = prepare(base)
    assert manifests[a]["source_projections"]["src/shared.py"]["symbols"] == ["a"]
    assert manifests[b]["source_projections"]["src/shared.py"]["symbols"] == ["b"]
    inputs, batches = impact._execute_selectors(
        repo, nodes, env, collection_nodes=collection, incremental=run, manifests=manifests
    )
    assert all(batch["pytest_returncode"] == 0 for batch in batches)
    assert {row["outcome"] for row in inputs} == {"executed"}
    assert run.seal("passed")
    shared.write_text(shared.read_text().replace("VERSION + 1", "VERSION + 2"))
    (repo / b).write_text((repo / b).read_text().replace("== 2", "== 3"))
    git("add", ".")
    git("commit", "-m", "limited B correction")
    head = git("rev-parse", "HEAD")
    resumed, manifests = prepare(head)
    inputs, batches = impact._execute_selectors(
        repo,
        nodes,
        env,
        collection_nodes=collection,
        incremental=resumed,
        manifests=manifests,
    )
    assert {row["selector"]: row["outcome"] for row in inputs} == {nodes[0]: "reused", nodes[1]: "executed"}
    assert resumed.reused_units == 1 and resumed.seal("passed")
    # The same shared module's initializer is a genuine common contract.
    shared.write_text(shared.read_text().replace("VERSION = 1", "VERSION = 2"))
    git("add", ".")
    git("commit", "-m", "changed shared initializer")
    changed, manifests = prepare(git("rev-parse", "HEAD"))
    assert changed.reuse(a, manifests[a]) is None and changed.reuse(b, manifests[b]) is None


def test_532_native_functional_packages_are_frozen_and_executed_without_duplicate_nodes(tmp_path):
    import hunter_ci_impact as impact

    from hunter.evidence_intelligence.engineering_context_authority import _capture_dependency_snapshot, _prepared_graph

    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".gitignore").write_text(".hunter/validation-receipts/\n")
    (repo / "tests").mkdir()
    file = "tests/test_contract.py"
    journal = tmp_path / "body-log"
    (repo / file).write_text(
        "from pathlib import Path\n"
        f"LOG = Path({str(journal)!r})\n"
        "def test_a():\n    with LOG.open('a') as f: f.write('a\\n')\n"
        "def test_b():\n    with LOG.open('a') as f: f.write('b\\n')\n"
    )
    key = tmp_path / "package-key"
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key)], check=True)
    signers = tmp_path / "signers"
    signers.write_text("test@example.invalid " + key.with_suffix(".pub").read_text())
    signer = receipts.PreventiveSigner(key, signers, "test@example.invalid")

    def git(*args):
        return subprocess.check_output(["git", *args], cwd=repo, stderr=subprocess.PIPE, text=True).strip()

    git("init")
    git("config", "user.email", "test@example.invalid")
    git("config", "user.name", "Test")
    git("config", "gpg.format", "ssh")
    git("config", "user.signingkey", str(key))
    git("config", "commit.gpgsign", "true")
    git("add", ".")
    git("commit", "-m", "signed split candidate")
    head = git("rev-parse", "HEAD")
    run = reuse.LocalPreventiveRun(repo, head, head, signer, "definition", "environment")
    nodes = (f"{file}::test_a", f"{file}::test_b")
    obligations = [
        {"id": f"PO-{name}", "families": [f"DFF-{name}"], "selectors": [node], "consumer_selectors": []}
        for name, node in zip(("A", "B"), nodes, strict=True)
    ]
    snapshot = _capture_dependency_snapshot(repo)
    manifests = impact._local_preventive_manifests(
        repo, (snapshot, _prepared_graph(snapshot)), run, nodes, (), (), {file: nodes}, obligations
    )
    assert len(manifests) == 2 and not journal.exists()
    signed = receipts.load_preventive_checkpoint(repo, signer)
    assert signed["current"]["state"] == "planned"
    assert {v["test_file"] for v in signed["current"]["plan"]["packages"].values()} == {file}
    inputs, batches = impact._execute_selectors(
        repo,
        nodes,
        impact.preventive_environment(),
        collection_nodes={file: nodes},
        incremental=run,
        manifests=manifests,
    )
    assert len(batches) == 2 and all(batch["pytest_returncode"] == 0 for batch in batches)
    assert {row["selector"] for row in inputs if row["outcome"] == "executed"} == set(nodes)
    assert sorted(journal.read_text().splitlines()) == ["a", "b"]
    assert run.seal("passed")
    signed = receipts.load_preventive_checkpoint(repo, signer)
    assert set(signed["current"]["units"]) == set(signed["current"]["plan"]["packages"])
    # Limited correction to the B body changes the file blob, not A's
    # proven independent functional source and actual execution inputs.
    path = repo / file
    path.write_text(path.read_text().replace("f.write('b\\n')", "f.write('b\\n'); assert 2 == 2"))
    git("add", file)
    git("commit", "-m", "signed limited B correction")
    corrected = git("rev-parse", "HEAD")
    assert corrected != head
    resumed = reuse.LocalPreventiveRun(repo, head, corrected, signer, "definition", "environment")
    snapshot = _capture_dependency_snapshot(repo)
    prepared = (snapshot, _prepared_graph(snapshot))
    manifests = impact._local_preventive_manifests(repo, prepared, resumed, nodes, (), (), {file: nodes}, obligations)
    resumed.delta_resolver = lambda source: impact._local_preventive_delta(repo, prepared, source, corrected)
    resumed.package_delta_resolver = lambda source, manifest: impact._local_functional_package_delta(
        repo, prepared, source, corrected, manifest
    )
    inputs, batches = impact._execute_selectors(
        repo,
        nodes,
        impact.preventive_environment(),
        collection_nodes={file: nodes},
        incremental=resumed,
        manifests=manifests,
    )
    assert {row["selector"]: row["outcome"] for row in inputs} == {nodes[0]: "reused", nodes[1]: "executed"}
    assert sorted(journal.read_text().splitlines()) == ["a", "b", "b"]
    assert resumed.seal("passed")


def test_532_opaque_invocation_refines_independent_shared_contract_before_execution(tmp_path, monkeypatch):
    import hunter_ci_impact as impact

    from hunter.evidence_intelligence.engineering_context_authority import _capture_dependency_snapshot, _prepared_graph

    repo = tmp_path / "repo"
    repo.mkdir()

    import os

    runtime_file = tmp_path / "runtime.py"
    runtime_file.write_text("before")
    env_context = {"LANG": "C"}

    def inventory(env, root):
        stamp = receipts._preventive_file_stamp(runtime_file)
        return (
            receipts.preventive_unit_digest({"stamp": stamp, "env": sorted(env.items())}),
            {runtime_file: stamp},
            True,
            receipts.preventive_unit_digest({"mode": stamp[2], "env": sorted(env.items())}),
        )

    monkeypatch.setattr(receipts, "_preventive_environment_inventory", inventory)
    (repo / ".gitignore").write_text(".hunter/validation-receipts/\n")
    (repo / "src").mkdir()
    (repo / "tests").mkdir()
    dynamic = repo / "src/dynamic_component.py"
    dynamic.write_text("def load(name): return __import__(name)\n")
    file = "tests/test_contract.py"
    (repo / file).write_text(
        "def test_core(): assert 1 + 1 == 2\n"
        "def test_opaque():\n"
        "    from dynamic_component import load\n"
        "    assert load('math').sqrt(4) == 2\n"
    )
    key = tmp_path / "opaque-package-key"
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key)], check=True)
    signers = tmp_path / "signers"
    signers.write_text("test@example.invalid " + key.with_suffix(".pub").read_text())
    signer = receipts.PreventiveSigner(key, signers, "test@example.invalid")

    def git(*args):
        return subprocess.check_output(["git", *args], cwd=repo, stderr=subprocess.PIPE, text=True).strip()

    git("init")
    git("config", "user.name", "Test")
    git("config", "user.email", "test@example.invalid")
    git("config", "gpg.format", "ssh")
    git("config", "user.signingkey", str(key))
    git("config", "commit.gpgsign", "true")
    git("add", ".")
    git("commit", "-m", "shared contract with two independent execution surfaces")
    base = git("rev-parse", "HEAD")
    nodes = (f"{file}::test_core", f"{file}::test_opaque")
    collection = {file: nodes}
    obligations = [{"id": "PO-SHARED", "families": ["DFF-SHARED"], "selectors": list(nodes), "consumer_selectors": []}]

    def prepare(head):
        run = reuse.LocalPreventiveRun(repo, base, head, signer, "definition", "")
        run.effective_env = env_context
        run.environment_state = receipts.preventive_environment_snapshot(env_context, repo, run.environment_state)
        run.environment = run.environment_state["identity"]
        snap = _capture_dependency_snapshot(repo)
        prepared = (snap, _prepared_graph(snap))
        manifests = impact._local_preventive_manifests(repo, prepared, run, nodes, (), (), collection, obligations)
        run.delta_resolver = lambda source: impact._local_preventive_delta(repo, prepared, source, head)
        run.package_delta_resolver = lambda source, manifest: impact._local_functional_package_delta(
            repo, prepared, source, head, manifest
        )
        return run, manifests

    env = impact.preventive_environment()
    env["PYTHONPATH"] = str(repo / "src")
    run, manifests = prepare(base)
    assert len(manifests) == 2
    assert {tuple(m["collection"]) for m in manifests.values()} == {(nodes[0],), (nodes[1],)}
    plan = run.package_plan
    for package in plan["packages"].values():
        assert package["functional_contracts"][0]["id"] == "PO-SHARED"
        assert package["functional_contracts"][0]["selectors"] == package["tests"]
        paths = {plan["input_table"][index][0] for index in package["input_indices"]}
        assert ("src/dynamic_component.py" in paths) == (package["tests"] == [nodes[1]])
    # Both slices belong to the same obligation, and only the complete exact
    # native plan may seal passed. The dynamic source is never waived.
    assert not run.seal("passed")
    inputs, batches = impact._execute_selectors(
        repo, nodes, env, collection_nodes=collection, incremental=run, manifests=manifests
    )
    assert all(batch["pytest_returncode"] == 0 for batch in batches)
    assert {row["outcome"] for row in inputs} == {"executed"}
    assert run.seal("passed")
    assert run.environment_state["terminal_stable"] == "yes"
    assert receipts.load_preventive_checkpoint(repo, signer)["environment_state"]["terminal_stable"] == "yes"
    previous_stat = runtime_file.stat()
    os.utime(runtime_file, ns=(previous_stat.st_atime_ns, previous_stat.st_mtime_ns + 1_000_000_000))
    dynamic.write_text(dynamic.read_text().replace("return __import__(name)", "return __import__(name)  # real delta"))
    git("add", ".")
    git("commit", "-m", "change the opaque invocation only")
    resumed, manifests = prepare(git("rev-parse", "HEAD"))
    assert resumed.environment == run.environment
    assert resumed.environment_state["terminal_stable"] == "no"
    inputs, batches = impact._execute_selectors(
        repo, nodes, env, collection_nodes=collection, incremental=resumed, manifests=manifests
    )
    assert {row["selector"]: row["outcome"] for row in inputs} == {nodes[0]: "reused", nodes[1]: "executed"}
    assert resumed.reused_units == 1 and resumed.seal("passed")
    # Introducing a genuine shared fixture forbids package subdivision.
    (repo / "tests/conftest.py").write_text(
        "import pytest\n@pytest.fixture(scope='module', autouse=True)\ndef shared(): yield\n"
    )
    git("add", ".")
    git("commit", "-m", "shared fixture changes execution independence")
    coupled_run, coupled = prepare(git("rev-parse", "HEAD"))
    assert len(coupled) == 1
    # A runtime mutation after planning cannot seal even when no unit had
    # been reused. This does not make prior partial evidence terminal-stable.
    prior_runtime_stat = runtime_file.stat()
    runtime_file.write_text("after!")
    os.utime(runtime_file, ns=(prior_runtime_stat.st_atime_ns, prior_runtime_stat.st_mtime_ns))
    assert not coupled_run.seal("blocked")
    assert coupled_run.environment_state["terminal_stable"] == "no"


def test_532_local_domain_contract_change_reuses_only_independent_signed_body(tmp_path, monkeypatch):
    """The full definition still changes, but unchanged local test bodies are independent."""
    import hunter_ci_impact as impact

    from hunter.evidence_intelligence.engineering_context_authority import _capture_dependency_snapshot, _prepared_graph

    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "scripts").mkdir()
    (repo / "tests").mkdir()
    (repo / ".gitignore").write_text(".hunter/validation-receipts/\n")
    independent = "tests/test_independent.py"
    affected = "tests/test_affected.py"
    (repo / independent).write_text("def test_one(): assert 1 == 1\n")
    (repo / affected).write_text(
        "import hunter_readiness_handoff\ndef test_one(): assert hunter_readiness_handoff.VALUE\n"
    )
    runner_path = repo / "scripts/hunter_ci_impact.py"
    runner_path.write_text("def _execute_selector_batch(): return 1\n")
    domain_path = repo / "scripts/hunter_readiness_handoff.py"
    domain_path.write_text("VALUE = True\n")
    key = tmp_path / "fixture-key"
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key)], check=True)
    signers = tmp_path / "signers"
    signers.write_text("test@example.invalid " + key.with_suffix(".pub").read_text())
    signer = receipts.PreventiveSigner(key, signers, "test@example.invalid")

    def git(*args):
        return subprocess.check_output(["git", *args], cwd=repo, stderr=subprocess.PIPE, text=True).strip()

    git("init")
    git("config", "user.email", "test@example.invalid")
    git("config", "user.name", "Test")
    git("config", "gpg.format", "ssh")
    git("config", "user.signingkey", str(key))
    git("config", "commit.gpgsign", "true")
    monkeypatch.setattr(
        receipts, "DEFINITION_PATHS", ("scripts/hunter_ci_impact.py", "scripts/hunter_readiness_handoff.py")
    )
    git("add", ".")
    git("commit", "-m", "signed source")
    source = git("rev-parse", "HEAD")
    definition = receipts.definition_identity(repo)
    manifests = {
        file: {"qualified": True, "definition": definition, "environment": "fixed", "collection": [file + "::test_one"]}
        for file in (independent, affected)
    }
    run = reuse.LocalPreventiveRun(repo, source, source, signer, definition, "fixed")
    for file, manifest in manifests.items():
        assert run.remember(file, manifest, [[file.removesuffix(".py").replace("/", "."), "test_one"]], passed=True)
    domain_path.write_text("VALUE = False\n")
    git("add", ".")
    git("commit", "-m", "signed domain contract change")
    head = git("rev-parse", "HEAD")
    new_definition = receipts.definition_identity(repo)
    assert new_definition != definition
    assert receipts.local_preventive_definition_compatible(repo, source, head, definition)
    assert not receipts.local_preventive_definition_compatible(repo, source, head, "0" * 64)
    resumed = reuse.LocalPreventiveRun(repo, source, head, signer, new_definition, "fixed")
    snapshot = _capture_dependency_snapshot(repo)
    prepared = (snapshot, _prepared_graph(snapshot))
    resumed.delta_resolver = lambda old: impact._local_preventive_delta(
        repo, prepared, old, head, definition_gate=resumed.definition_compatible_source
    )
    prior = resumed.reuse(independent, {**manifests[independent], "definition": new_definition})
    assert prior is not None and prior["source_head"] == source and prior["manifest"]["definition"] == definition
    assert resumed.reuse(affected, {**manifests[affected], "definition": new_definition}) is None
    runner_path.write_text("def _execute_selector_batch(): return 0\n")
    git("add", ".")
    git("commit", "-m", "changed actual native execution")
    assert not receipts.local_preventive_definition_compatible(repo, source, git("rev-parse", "HEAD"), definition)


def test_532_aggregate_independent_failures_preserves_signed_success_and_resumes(tmp_path):
    import hunter_ci_impact as impact

    from hunter.evidence_intelligence.engineering_context_authority import _capture_dependency_snapshot, _prepared_graph

    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".gitignore").write_text(".hunter/validation-receipts/\n")
    (repo / "tests").mkdir()
    names = ("a", "b", "c", "d")
    for name in names:
        (repo / f"tests/test_{name}.py").write_text(f"def test_{name}(): assert {name in {'b', 'd'}}\n")
    key = tmp_path / "fixture-aggregate-key"
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key)], check=True)
    signers = tmp_path / "signers"
    signers.write_text("test@example.invalid " + key.with_suffix(".pub").read_text())
    signer = receipts.PreventiveSigner(key, signers, "test@example.invalid")

    def git(*args):
        return subprocess.check_output(["git", *args], cwd=repo, stderr=subprocess.PIPE, text=True).strip()

    git("init")
    git("config", "user.email", "test@example.invalid")
    git("config", "user.name", "Test")
    git("config", "gpg.format", "ssh")
    git("config", "user.signingkey", str(key))
    git("config", "commit.gpgsign", "true")
    git("add", ".")
    git("commit", "-m", "signed aggregate candidate")
    base = git("rev-parse", "HEAD")
    files = tuple(f"tests/test_{name}.py" for name in names)
    collection = {file: (f"{file}::test_{name}",) for file, name in zip(files, names, strict=True)}
    selectors = tuple(node for nodes in collection.values() for node in nodes)
    obligations = [
        {"id": f"PO-{name}", "families": [f"DFF-{name}"], "selectors": collection[file], "consumer_selectors": []}
        for file, name in zip(files, names, strict=True)
    ]

    def execute(head):
        run = reuse.LocalPreventiveRun(repo, base, head, signer, "definition", "environment")
        snap = _capture_dependency_snapshot(repo)
        prepared = (snap, _prepared_graph(snap))
        manifests = impact._local_preventive_manifests(
            repo, prepared, run, selectors, files, (), collection, obligations
        )
        run.delta_resolver = lambda source: impact._local_preventive_delta(repo, prepared, source, head)
        run.package_delta_resolver = lambda source, manifest: impact._local_functional_package_delta(
            repo, prepared, source, head, manifest
        )
        results, batches = impact._execute_selectors(
            repo,
            selectors,
            impact.preventive_environment(),
            focused_files=files,
            collection_nodes=collection,
            incremental=run,
            manifests=manifests,
        )
        return run, results, batches

    run, results, batches = execute(base)
    assert len(batches) == 4
    assert [row["outcome"] for row in results] == ["blocked", "executed", "blocked", "executed"]
    assert run.seal("blocked")
    first = receipts.load_preventive_checkpoint(repo, signer)
    assert first["current"]["state"] == "blocked"
    assert {k: v["result"] for k, v in first["units"].items()} == {
        files[0]: "failed",
        files[1]: "passed",
        files[2]: "failed",
        files[3]: "passed",
    }
    for name in ("a", "c"):
        (repo / f"tests/test_{name}.py").write_text(f"def test_{name}(): assert True\n")
    git("add", ".")
    git("commit", "-m", "signed shared correction")
    retry, results, batches = execute(git("rev-parse", "HEAD"))
    assert [row["outcome"] for row in results] == ["executed", "reused", "executed", "reused"]
    assert sum(bool(row.get("reused")) for row in batches) == 2
    assert retry.seal("passed")
    final = receipts.load_preventive_checkpoint(repo, signer)
    assert final["current"]["state"] == "passed"
    assert final["units"][files[1]]["source_head"] == base
    assert final["units"][files[3]]["source_head"] == base


def test_532_frozen_dispatcher_contract_binds_other_retained_symbols(tmp_path):
    import ast

    import hunter_ci_impact as impact

    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".gitignore").write_text(".hunter/validation-receipts/\n")
    (repo / "src").mkdir()
    (repo / "tests").mkdir()
    source = (
        "import argparse\n"
        "def main(argv):\n"
        "    parser = argparse.ArgumentParser(prog='demo')\n"
        "    sub = parser.add_subparsers(dest='command')\n"
        "    sub.add_parser('rank')\n"
        "    sub.add_parser('plugin')\n"
        "    args = parser.parse_args(argv)\n"
        "    if args.command == 'plugin':\n"
        "        from demo_plugins import dynamic\n"
        "        return dynamic()\n"
        "    if args.command == 'rank':\n"
        "        return 3\n"
        "    return 0\n"
        "def helper(): return 7\n"
    )
    module = "src/demo.py"
    test = "tests/test_demo.py"
    (repo / module).write_text(source)
    (repo / test).write_text(
        "from demo import main, helper\ndef test_demo(): assert main(['rank']) == 3 and helper() == 7\n"
    )
    key = tmp_path / "fixture-dispatch-key"
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key)], check=True)
    signers = tmp_path / "signers"
    signers.write_text("test@example.invalid " + key.with_suffix(".pub").read_text())
    signer = receipts.PreventiveSigner(key, signers, "test@example.invalid")

    def git(*args):
        return subprocess.check_output(["git", *args], cwd=repo, stderr=subprocess.PIPE, text=True).strip()

    git("init")
    git("config", "user.email", "test@example.invalid")
    git("config", "user.name", "Test")
    git("config", "gpg.format", "ssh")
    git("config", "user.signingkey", str(key))
    git("config", "commit.gpgsign", "true")
    git("add", ".")
    git("commit", "-m", "signed dispatcher candidate")
    head = git("rev-parse", "HEAD")
    command = {"main": ("rank",)}
    tree = impact._functional_module_source(source, ["helper", "main"], literal_commands=command)
    assert tree is not None
    digest = receipts.preventive_unit_digest(
        {"schema": "hunter.functional-module.v1", "ast": ast.dump(tree, include_attributes=False)}
    )
    descriptor = {
        "kind": "module-surface",
        "symbols": ["helper", "main"],
        "literal_commands": command,
        "sha256": digest,
    }
    inputs = [(module, "functional-python " + digest), (test, "100644 blob " + git("rev-parse", f"HEAD:{test}"))]
    collection = [f"{test}::test_demo"]
    manifest = {
        "qualified": True,
        "definition": "definition",
        "environment": "environment",
        "source_projections": {module: descriptor},
        "test_file": test,
        "argv": collection,
        "collection": collection,
        "dependency_manifest": {"count": len(inputs), "sha256": receipts.preventive_unit_digest({"inputs": inputs})},
        "contracts": receipts.preventive_unit_digest({"applicable": []}),
    }
    run = reuse.LocalPreventiveRun(repo, head, head, signer, "definition", "environment")
    invalid = {**manifest, "source_projections": {module: {**descriptor, "literal_commands": {"foreign": ("rank",)}}}}
    assert not run.freeze_plan({test: invalid}, {test: inputs}, {test: []})
    assert run.freeze_plan({test: manifest}, {test: inputs}, {test: []})
    root = receipts.load_preventive_checkpoint(repo, signer)
    assert root["current"]["state"] == "planned"
    assert root["current"]["plan"]["packages"][test]["tests"] == collection
    assert root["current"]["units"] == {}


def test_532_first_pre_push_after_base_advance_reuses_only_authenticated_unaffected_body(tmp_path):
    import json

    # Verify the actual lightweight import boundary, not a mock of it.
    import os
    import sys
    import time

    import hunter_ci_impact as impact

    from hunter.evidence_intelligence.engineering_context_authority import _capture_dependency_snapshot, _prepared_graph

    child = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; "
            "names = ('hunter_ci_impact', 'hunter_governance_review_v2', 'hunter_pr_preflight'); "
            "sys.modules.update(dict.fromkeys(names)); "
            "import hunter_pre_push; "
            "assert all(name not in vars(hunter_pre_push) for name in ('impact', 'governance', 'preflight')); "
            "assert hunter_pre_push._parse_updates(['refs/heads/example ' + '1'*40 + "
            "' refs/heads/example ' + '0'*40]) == [('refs/heads/example', '1'*40, 'refs/heads/example')]",
        ],
        cwd=ROOT,
        env={**os.environ, "PYTHONPATH": f"{ROOT / 'src'}{os.pathsep}{ROOT / 'scripts'}"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert child.returncode == 0, child.stderr

    raw_fixture = tmp_path / "raw_scope"
    raw_fixture.mkdir()
    _assert_raw_collection_and_opaque_inputs_are_independent(raw_fixture)

    local_scope_fixture = tmp_path / "local_scope"
    local_scope_fixture.mkdir()
    _assert_local_import_surface_preserves_scope_and_rejects_escape(local_scope_fixture)

    management_fixture = tmp_path / "management"
    management_fixture.mkdir()
    _assert_management_identifier_is_not_body_data_or_dynamic_authority(management_fixture)

    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".gitignore").write_text(".hunter/validation-receipts/\n")
    (repo / "tests").mkdir()
    for name in ("a", "b", "c"):
        (repo / f"tests/test_{name}.py").write_text(f"def test_{name}(): assert True\n")
    # B reaches the active leaf through a second source module. A changed
    # sibling callable is not an executable dependency of B.
    (repo / "tests/single.py").write_text("def value(): return 1\ndef spare(): return 2\n")
    (repo / "tests/test_a.py").write_text(
        "from single import value\nstate = []\ndef test_a(): assert not state and value() == 1\n"
    )
    leaf = repo / "tests/leaf.py"
    leaf.write_text("def active(): return 1\ndef unused(): return 2\n")
    (repo / "tests/bridge.py").write_text("def chosen():\n    import leaf as producer\n    return producer.active()\n")
    (repo / "tests/test_b.py").write_text(
        "from bridge import chosen\nstate = []\ndef test_b(): assert not state and chosen() == 1\n"
    )
    (repo / "docs").mkdir()
    registry_path = repo / "docs/DEFECT_REGISTRY.json"
    assert registry_path.parent.is_dir()
    original_selectors = ["tests/test_a.py::test_a", "tests/test_b.py::test_b"]
    registry = {
        "families": [
            {
                "id": "DFF-A",
                "applicability": {"changed_paths": ["tests/"]},
                "regression_evidence": original_selectors.copy(),
            }
        ],
        "preventive_obligations": [
            {
                "id": "PO-SHARED",
                "finding_ids": ["original"],
                "families": ["DFF-A"],
                "changed_paths": ["tests/test_a.py"],
                "selectors": original_selectors.copy(),
                "consumer_selectors": [],
            }
        ],
    }
    registry_path.write_text(json.dumps(registry))
    key = tmp_path / "fixture-base-key"
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key)], check=True)
    signers = tmp_path / "signers"
    signers.write_text("test@example.invalid " + key.with_suffix(".pub").read_text())
    signer = receipts.PreventiveSigner(key, signers, "test@example.invalid")

    def git(*args):
        return subprocess.check_output(["git", *args], cwd=repo, stderr=subprocess.PIPE, text=True).strip()

    git("init")
    git("config", "user.email", "test@example.invalid")
    git("config", "user.name", "Test")
    git("config", "gpg.format", "ssh")
    git("config", "user.signingkey", str(key))
    git("config", "commit.gpgsign", "true")
    git("add", ".")
    git("commit", "-m", "signed original base")
    old_base = git("rev-parse", "HEAD")
    (repo / "base-note").write_text("trusted base advances")
    git("add", "base-note")
    git("commit", "-m", "signed source and next base")
    source_head = git("rev-parse", "HEAD")
    files = ("tests/test_a.py", "tests/test_b.py")
    collection = {file: (f"{file}::test_{name}",) for file, name in zip(files, ("a", "b"), strict=True)}
    selectors = tuple(node for nodes in collection.values() for node in nodes)

    def prepare(base, head):
        run = reuse.LocalPreventiveRun(repo, base, head, signer, "definition", "environment")
        snap = _capture_dependency_snapshot(repo)
        prepared = (snap, _prepared_graph(snap))
        obligations, error = impact.load_obligations(repo)
        assert not error
        manifests = impact._local_preventive_manifests(
            repo, prepared, run, selectors, files, (), collection, obligations
        )
        run.delta_resolver = lambda source: impact._local_preventive_delta(
            repo, prepared, source, head, trusted_base=base
        )
        run.package_delta_resolver = lambda source, manifest: impact._local_functional_package_delta(
            repo, prepared, source, head, manifest
        )
        return run, manifests

    def execute(run, manifests):
        return impact._execute_selectors(
            repo,
            selectors,
            impact.preventive_environment(),
            focused_files=files,
            collection_nodes=collection,
            incremental=run,
            manifests=manifests,
        )

    began = time.monotonic()
    original, manifests = prepare(old_base, source_head)
    results, batches = execute(original, manifests)
    assert [r["outcome"] for r in results] == ["executed", "executed"]
    assert original.seal("passed")
    initial_cost = time.monotonic() - began
    old_root = receipts.load_preventive_checkpoint(repo, signer)
    assert old_root["units"][files[0]]["manifest"]["source_projections"]["tests/single.py"]["symbols"] == ["value"]
    old_unit = old_root["units"][files[1]]
    surfaces = old_unit["manifest"]["source_projections"]
    assert surfaces["tests/bridge.py"]["symbols"] == ["chosen"]
    assert surfaces["tests/leaf.py"]["symbols"] == ["active"]
    assert files[1] not in surfaces  # mutable test declarations remain exact whole-file evidence.
    candidate_branch = git("branch", "--show-current")
    git("checkout", "-b", "protected-base", old_base)
    git("checkout", "-b", "protected-change")
    (repo / files[0]).write_text("def test_a(): assert 1 == 1\n")
    leaf.write_text("def active(): return 1\ndef unused(): return 3\n")
    registry["families"][0]["regression_evidence"].append("tests/test_c.py::test_c")
    registry["preventive_obligations"][0]["finding_ids"].append("another-finding")
    registry["preventive_obligations"][0]["changed_paths"].append("tests/test_c.py")
    registry["preventive_obligations"][0]["selectors"].append("tests/test_c.py::test_c")
    registry_path.write_text(json.dumps(registry))
    git("add", files[0], "tests/leaf.py", "docs/DEFECT_REGISTRY.json")
    git("commit", "-m", "signed protected producer change")
    git("checkout", "protected-base")
    git("merge", "--no-ff", "--no-edit", "protected-change")
    new_base = git("rev-parse", "HEAD")
    git("checkout", candidate_branch)
    git("merge", "--no-ff", "--no-edit", new_base)
    git("checkout", "protected-base")
    leaf.write_text("def active(): return 1\ndef unused(): return 4\n")
    git("add", "tests/leaf.py")
    git("commit", "-m", "second independently accepted Base")
    new_base = git("rev-parse", "HEAD")
    git("checkout", candidate_branch)
    git("merge", "--no-ff", "--no-edit", new_base)
    head = git("rev-parse", "HEAD")
    prepared = (_capture_dependency_snapshot(repo),)
    prepared = (prepared[0], _prepared_graph(prepared[0]))
    assert impact._local_preventive_delta(repo, prepared, source_head, head, trusted_base=old_base)[1]
    assert not impact._local_preventive_delta(repo, prepared, source_head, head, trusted_base=new_base)[1]
    began = time.monotonic()
    first, current_manifests = prepare(new_base, head)
    assert first.reuse(files[0], current_manifests[files[0]]) is None
    assert old_unit["manifest"]["contracts"] != current_manifests[files[1]]["contracts"]
    old_plan = first.source_plans[old_unit["source_plan_sha256"]]
    assert old_plan["packages"][files[1]]["package_id"] == first.package_plan["packages"][files[1]]["package_id"]
    unaffected = first.reuse(files[1], current_manifests[files[1]])
    assert unaffected is not None and unaffected["base"] == old_base
    assert unaffected["source_head"] == source_head
    # Even a matching functional identity cannot replace the original
    # full provenance digest: reconstruct the immutable registry and refuse.
    package = first.package_plan["packages"][files[1]]
    forged = {**current_manifests[files[1]], "contracts": "0" * 64}
    saved_digest = package["manifest_sha256"]
    package["manifest_sha256"] = receipts.preventive_unit_digest(forged)
    assert first.reuse(files[1], forged) is None
    package["manifest_sha256"] = saved_digest
    assert first.reuse(files[1], current_manifests[files[1]]) is not None
    old_row = first.units[files[1]]
    first.units[files[1]] = {**old_row, "base": head}
    assert first.reuse(files[1], current_manifests[files[1]]) is None
    first.units[files[1]] = old_row
    result, batches = execute(first, current_manifests)
    assert [r["outcome"] for r in result] == ["executed", "reused"]
    assert first.seal("passed")
    new_root = receipts.load_preventive_checkpoint(repo, signer)
    assert new_root["base"] == new_base and new_root["units"][files[1]] == old_unit
    assert new_root["current"]["units"][files[1]]["source_head"] == source_head
    assert new_root["trusted_proof"] is False
    print("first-prepush fixture wall seconds:", initial_cost, time.monotonic() - began)
    # The same transitive leaf with an actual executed-symbol edit cannot
    # reuse. This branch is confined to the signed temporary fixture.
    git("checkout", "-b", "changed-active-symbol")
    leaf.write_text("def active(): return 4\ndef unused(): return 4\n")
    git("add", "tests/leaf.py")
    git("commit", "-m", "signed actual transitive body change")
    altered, altered_manifests = prepare(new_base, git("rev-parse", "HEAD"))
    assert altered.reuse(files[1], altered_manifests[files[1]]) is None
    git("checkout", candidate_branch)
    # A true change to B's coverage role is not metadata and must refuse reuse.
    registry["preventive_obligations"][0]["selectors"].remove(original_selectors[1])
    registry["preventive_obligations"][0]["consumer_selectors"].append(original_selectors[1])
    registry_path.write_text(json.dumps(registry))
    git("add", "docs/DEFECT_REGISTRY.json")
    git("commit", "-m", "signed actual local responsibility change")
    next_run, next_manifests = prepare(new_base, git("rev-parse", "HEAD"))
    assert next_run.reuse(files[1], next_manifests[files[1]]) is None


def test_532_all_failure_identifiers_are_bounded_and_preserved(tmp_path):
    import hunter_ci_impact as impact

    (tmp_path / "tests").mkdir()
    file = "tests/test_findings.py"
    (tmp_path / file).write_text(
        "import pytest\n"
        "@pytest.mark.parametrize('i', range(17), ids=[f'failure number {i}' for i in range(17)])\n"
        "def test_failed(i): assert False\n"
        "@pytest.mark.parametrize('i', [1], ids=['unsafe/parameter'])\n"
        "def test_opaque(i): assert False\n"
        "def test_independent(): assert True\n"
    )
    results, batch = impact._execute_selector_batch(
        tmp_path,
        tuple(file + "::" + name for name in ("test_independent", "test_failed", "test_opaque")),
        impact.preventive_environment(),
        focused_file=file,
    )
    assert [row["outcome"] for row in results] == ["executed", "blocked", "blocked"]
    assert batch["pytest_returncode"] == 1
    assert not batch["focused_file_passed"] and not batch["_checkpoint_cases"]
    names = [entry["node"] for entry in batch["failed_cases"]]
    assert batch["failed_case_count"] == len(names) == 18
    assert any("failure number 16" in name for name in names)
    assert any("test_opaque[sha256:" in name for name in names)
    assert all("unsafe/parameter" not in name for name in names)


def _assert_management_identifier_is_not_body_data_or_dynamic_authority(tmp_path):
    import ast

    import hunter_ci_impact as impact

    from hunter.evidence_intelligence.engineering_context_authority import (
        _capture_dependency_snapshot,
        _prepared_graph,
        _python_references,
    )

    path = ".hunter/pre-ready-hostile-review.json"
    # Local, immutable identifier comparisons must not look like file reads.
    text = f"def classify(observed):\n    name = {path!r}\n    return observed == name\n"
    assert impact._identifier_only_metadata_reference(ast.parse(text), path) == frozenset()
    assert (
        impact._identifier_only_metadata_reference(
            ast.parse(f"def classify(observed):\n    name = {path!r}\n    return open(name).read()\n"), path
        )
        is None
    )
    assert (
        impact._identifier_only_metadata_reference(
            ast.parse(
                f"def classify(observed, unknown):\n    assert observed == {path!r}\n    return open(unknown).read()\n"
            ),
            path,
        )
        is None
    )
    # A finite import target has a real source edge; an open target still
    # requires evidence and is not qualified merely because code is unchanged.
    bounded = "import importlib\nTARGET = 'pkg.reader'\nmodule = importlib.import_module(TARGET)\n"
    imports, _, _, opaque, _ = _python_references(bounded, "scripts/caller.py")
    assert "pkg.reader" in imports and not opaque
    assert _python_references(
        "import importlib\ndef load(name): return importlib.import_module(name)\n", "scripts/caller.py"
    )[3]

    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".hunter").mkdir()
    (repo / "scripts").mkdir()
    (repo / "tests").mkdir()
    (repo / path).write_text('{"review_id":"old"}')
    owner = "scripts/name_owner.py"
    comparison = "tests/test_name_only.py"
    reader = "tests/test_actual_reader.py"
    reflective = "tests/test_reflective_reader.py"
    direct = "tests/test_direct_identifier.py"
    alias_comparison = "tests/test_alias_identifier.py"
    (repo / direct).write_text(f"def test_name(): assert {path!r} != 'other'\n")
    (repo / alias_comparison).write_text(
        "import name_owner as owner\ndef test_name(): assert owner.REVIEW != 'other'\n"
    )
    (repo / owner).write_text(f"REVIEW = {path!r}\n")
    (repo / comparison).write_text("from name_owner import REVIEW as NAME\ndef test_path(): assert NAME != 'name'\n")
    (repo / reader).write_text("from name_owner import REVIEW as NAME\ndef test_data(): assert open(NAME).read()\n")

    (repo / reflective).write_text(
        "from name_owner import REVIEW as NAME\n"
        "import name_owner as owner\n"
        "def test_data(): assert open(getattr(owner, 'REVIEW')).read() and NAME != 'name'\n"
    )

    def git(*args):
        return subprocess.check_output(["git", *args], cwd=repo, stderr=subprocess.PIPE, text=True).strip()

    git("init")
    git("config", "user.email", "test@example.invalid")
    git("config", "user.name", "Test")
    git("add", ".")
    git("commit", "-m", "original exact inputs")
    before = git("rev-parse", "HEAD")
    (repo / path).write_text('{"review_id":"new"}')
    git("add", path)
    git("commit", "-m", "new management document")
    after = git("rev-parse", "HEAD")
    snapshot = _capture_dependency_snapshot(repo)
    prepared = (snapshot, _prepared_graph(snapshot))
    # The canonical impact graph still retains the actual path and its
    # consumers; the body proof distinguishes name use from data use.
    assert owner in prepared[1].reverse[path]
    assert direct not in prepared[1].reverse[path]
    assert prepared[1].identifier_roles[direct][path] == frozenset()
    for consumer, expected in (
        (comparison, True),
        (alias_comparison, True),
        (direct, True),
        (reader, False),
        (reflective, False),
    ):
        inputs = {name: "fixture" for name in (path, owner, consumer)}
        assert impact._local_metadata_equivalent(repo, prepared, before, after, path, {}, inputs, {}) is expected

    # The canonical package input construction, rather than only a late
    # delta exception, separates the metadata identifier from file data.
    graph = prepared[1]
    forward = {}
    for producer, consumers in graph.reverse.items():
        for consumer in consumers:
            forward.setdefault(consumer, set()).add(producer)
    for consumer, expected in ((comparison, False), (alias_comparison, False), (reader, True), (reflective, True)):
        inputs, projections = impact._local_effective_package_inputs(
            graph,
            consumer,
            [
                f"{consumer}::"
                + (
                    "test_name"
                    if consumer == alias_comparison
                    else "test_path" if consumer == comparison else "test_data"
                )
            ],
            {path, owner, consumer},
            dict(snapshot.sources),
            forward,
            {},
        )
        assert (path in inputs) is expected
        if not expected:
            assert owner in inputs and consumer in inputs

    # Native authenticated proof: the actual reader is never treated as an
    # identifier-only package, even when the file is a management artifact.
    import os

    (repo / ".gitignore").write_text(".hunter/validation-receipts/\n")
    (repo / path).write_text('{"review_id":"old"}')
    key = tmp_path / "role-key"
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key)], check=True)
    signers = tmp_path / "role-signers"
    signers.write_text("test@example.invalid " + key.with_suffix(".pub").read_text())
    signer = receipts.PreventiveSigner(key, signers, "test@example.invalid")
    git("config", "gpg.format", "ssh")
    git("config", "user.signingkey", str(key))
    git("config", "commit.gpgsign", "true")
    git("config", "user.email", "test@example.invalid")
    git("add", ".")
    git("commit", "-m", "signed metadata and payload source")
    signed_base = git("rev-parse", "HEAD")
    files = (comparison, reader)
    collection = {comparison: (comparison + "::test_path",), reader: (reader + "::test_data",)}
    selectors = tuple(node for group in collection.values() for node in group)

    def prepare(revision):
        run = reuse.LocalPreventiveRun(repo, signed_base, revision, signer, "definition", "environment")
        snap = _capture_dependency_snapshot(repo)
        pair = (snap, _prepared_graph(snap))
        manifests = impact._local_preventive_manifests(repo, pair, run, selectors, files, (), collection, ())
        run.delta_resolver = lambda source: impact._local_preventive_delta(repo, pair, source, revision)
        run.package_delta_resolver = lambda source, manifest: impact._local_functional_package_delta(
            repo, pair, source, revision, manifest
        )
        return run, manifests

    original, manifests = prepare(signed_base)
    env = {**impact.preventive_environment(), "PYTHONPATH": f"{repo / 'scripts'}{os.pathsep}{repo / 'tests'}"}
    results, _ = impact._execute_selectors(
        repo,
        selectors,
        env,
        focused_files=files,
        collection_nodes=collection,
        incremental=original,
        manifests=manifests,
    )
    assert all(result["outcome"] == "executed" for result in results)
    assert original.seal("passed")
    (repo / path).write_text('{"review_id":"new"}')
    git("add", path)
    git("commit", "-m", "signed management payload change")
    resumed, manifests = prepare(git("rev-parse", "HEAD"))
    assert path not in resumed._plan_inputs(resumed.package_plan, comparison, manifests[comparison])
    assert path in resumed._plan_inputs(resumed.package_plan, reader, manifests[reader])
    assert resumed.reuse(comparison, manifests[comparison]) is not None
    assert resumed.reuse(reader, manifests[reader]) is None


def _assert_local_import_surface_preserves_scope_and_rejects_escape(tmp_path):
    import ast

    from hunter.evidence_intelligence.engineering_context_authority import (
        _capture_dependency_snapshot,
        _module_surface_requests,
        _prepared_graph,
    )

    (tmp_path / "tests").mkdir()
    (tmp_path / "tests/leaf.py").write_text("def needed(): return 1\ndef unrelated(): return 2\n")
    path = "tests/bridge.py"
    source = "def run():\n    import leaf as dep\n    return dep.needed()\n"
    (tmp_path / path).write_text(source)
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True)
    graph = _prepared_graph(_capture_dependency_snapshot(tmp_path))
    leaf = "tests/leaf.py"

    def requests(content):
        return _module_surface_requests(ast.parse(content), path, graph)

    assert requests(source)[leaf] == frozenset({"needed"})
    assert requests(
        "def run():\n    try:\n        import leaf as dep\n        return dep.needed()\n    except ImportError:\n        return None\n"
    )[leaf] == frozenset({"needed"})
    assert requests("def run():\n    from leaf import needed\n    return needed()\n")[leaf] == frozenset({"needed"})
    assert leaf not in requests("def run():\n    import leaf as dep\n    return dep\n")
    assert leaf not in requests(source + "def outside(): return dep.unrelated()\n")
    assert leaf not in requests("def run():\n    import leaf as dep\n    return globals()[str(dep)]\n")
    assert leaf not in requests("def run():\n    import leaf as dep\n    dep = other\n    return dep.needed()\n")
    assert leaf not in requests("def run():\n    if condition:\n        import leaf as dep\n    return dep.needed()\n")


def _assert_raw_collection_and_opaque_inputs_are_independent(tmp_path):
    import hunter_ci_impact as impact

    from hunter.evidence_intelligence.engineering_context_authority import _capture_dependency_snapshot, _prepared_graph

    directory = tmp_path / "tests"
    directory.mkdir()
    contents = {
        "test_probe.py": (
            "from stable import chosen\nfrom opaque import load\nstate = []\n"
            "def test_a(): assert chosen() == 1 and load\n"
            "def test_b():\n    from unrelated import value\n    assert value()\n"
        ),
        "stable.py": (
            "def chosen(): return 1\n" "def unused():\n    from unrelated import value\n    return value()\n"
        ),
        "opaque.py": "def load(name): return __import__(name)\n",
        "unrelated.py": "def value(): return True\n",
        "patchable.py": (
            "class Plugin:\n" "    def load(self):\n        from unrelated import value\n        return value()\n"
        ),
        "test_patch.py": (
            "def test_patch(monkeypatch):\n" "    monkeypatch.setattr('patchable.Plugin.load', lambda self: None)\n"
        ),
    }
    for name, source in contents.items():
        (directory / name).write_text(source)
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True)
    snapshot = _capture_dependency_snapshot(tmp_path)
    graph = _prepared_graph(snapshot)
    forward = {}
    for producer, consumers in graph.reverse.items():
        for consumer in consumers:
            forward.setdefault(consumer, set()).add(producer)
    path = "tests/test_probe.py"
    inputs = {f"tests/{name}" for name in ("test_probe.py", "stable.py", "opaque.py", "unrelated.py")}
    assert not impact._functional_fixture_independence(snapshot, path, inputs)
    assert impact._functional_fixture_independence(snapshot, path, inputs, allow_shared_state=True)
    result, projections = impact._local_effective_package_inputs(
        graph,
        path,
        [f"{path}::test_a"],
        inputs,
        dict(snapshot.sources),
        forward,
        {},
        preserve_raw_test=True,
    )
    assert path in result and path not in projections
    assert "tests/opaque.py" in result and "tests/opaque.py" in graph.uncertain
    assert "tests/opaque.py" not in projections
    assert "tests/unrelated.py" not in result
    assert projections["tests/stable.py"]["symbols"] == ["chosen"]
    patch_path = "tests/test_patch.py"
    patch_inputs = {patch_path, "tests/patchable.py", "tests/unrelated.py"}
    narrowed, surfaces = impact._local_effective_package_inputs(
        graph,
        patch_path,
        [f"{patch_path}::test_patch"],
        patch_inputs,
        dict(snapshot.sources),
        forward,
        {},
    )
    assert narrowed == {patch_path, "tests/patchable.py"}
    assert surfaces["tests/patchable.py"]["symbols"] == []
    fixture = "tests/conftest.py"
    reporting = (
        "def pytest_terminal_summary(terminalreporter):\n"
        "    state = getattr(terminalreporter.config, 'report_state', None)\n"
        "    if state: terminalreporter.write_line(state)\n"
    )
    fixture_inputs = patch_inputs | {fixture}
    reporting_sources = {**dict(snapshot.sources), fixture: reporting}
    assert impact._functional_fixture_independence(
        reporting_sources, patch_path, fixture_inputs, allow_shared_state=True
    )
    source_cache = {}
    narrowed_reporting, reporting_surfaces = impact._local_effective_package_inputs(
        graph, patch_path, [f"{patch_path}::test_patch"], fixture_inputs, reporting_sources, forward, source_cache
    )
    cache_size = len(source_cache)
    assert impact._local_effective_package_inputs(
        graph, patch_path, [f"{patch_path}::test_patch"], fixture_inputs, reporting_sources, forward, source_cache
    ) == (narrowed_reporting, reporting_surfaces)
    assert len(source_cache) == cache_size
    assert reporting_surfaces.get("tests/patchable.py", {}).get("symbols") == []
    assert "tests/unrelated.py" not in narrowed_reporting
    unknown = {**reporting_sources, fixture: reporting + "def inspect_fixture(request): return request.module\n"}
    assert not impact._functional_fixture_independence(unknown, patch_path, fixture_inputs, allow_shared_state=True)
    refused, refused_projections = impact._local_effective_package_inputs(
        graph, patch_path, [f"{patch_path}::test_patch"], fixture_inputs, unknown, forward, source_cache
    )
    assert refused == fixture_inputs and not refused_projections
    # A second executable occurrence in the selected source must retain
    # the real receiver rather than inheriting the patch-only surface.
    direct = contents["test_patch.py"].replace(
        "    monkeypatch.setattr", "    from patchable import Plugin\n    assert Plugin\n    monkeypatch.setattr"
    )
    direct_sources = {**dict(snapshot.sources), patch_path: direct}
    _, direct_surfaces = impact._local_effective_package_inputs(
        graph, patch_path, [f"{patch_path}::test_patch"], patch_inputs, direct_sources, forward, {}
    )
    assert direct_surfaces.get("tests/patchable.py", {}).get("symbols") != []
    assert impact._literal_dispatch_mutation_safe(graph, "tests/stable.py", patch_path, ("patchable.Plugin.load",), {})
    assert not impact._literal_dispatch_mutation_safe(graph, "tests/stable.py", patch_path, ("stable.chosen",), {})
    assert not impact._literal_dispatch_mutation_safe(
        graph, "tests/stable.py", patch_path, ("patchable.Plugin.load",), {"patchable.Plugin": ()}
    )
    import ast

    from hunter.evidence_intelligence.engineering_context_authority import (
        _module_surface_requests,
        _projected_dependency_inputs,
    )

    child_code = "import sys; sys.modules['unrelated'] = None; " "from stable import chosen; assert chosen() == 1"
    child_source = (
        f"import sys, subprocess\n" f"def test_child(): subprocess.run([sys.executable, '-c', {child_code!r}])\n"
    )
    actual, unknown = _projected_dependency_inputs(graph, patch_path, child_source)
    assert "tests/stable.py" in actual and not unknown
    assert _module_surface_requests(ast.parse(child_source), patch_path, graph)["tests/stable.py"] == frozenset(
        {"chosen"}
    )
    dynamically_supplied = child_source.replace(repr(child_code), "script")
    assert _projected_dependency_inputs(graph, patch_path, dynamically_supplied)[1]
    shadowed = child_source.replace("def test_child():", "def test_child(sys):")
    assert _projected_dependency_inputs(graph, patch_path, shadowed)[1]
