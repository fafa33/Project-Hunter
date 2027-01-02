"""Issue #575: trusted resolve writer identity and canonical manual-PR adoption (ADR 0039 L7).

Two verified defects are covered here:

1. ``cmd_resolve`` recorded a ledger writer job id (``resolve``) that no trusted workflow run can
   ever have (the real job is ``resolve-finding``), so every resolution record failed the real
   run-provenance check.
2. A manually created PR has no Issue Agent execution ledger, remediation authorization or
   ``PUBLISHED`` record. Its exact-head evidence is a signed Knowledge Receipt plus the owner's
   authenticated disposition reply, so resolution must be possible from those facts alone -- never
   by fabricating an authorization the lifecycle never issued.

Every test below is a decision about observed state: no secret, node id, head or owner reply is
invented by the resolver.
"""

from __future__ import annotations

import argparse
import ast
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import hunter_issue_agent_lifecycle as lifecycle
import pytest
import test_issue_agent_control as ct
import test_issue_agent_remediation_reconcile as rr
import test_issue_agent_remediation_resolution as res
import test_issue_agent_roles as rt

from hunter.automation import issue_agent_control as control
from hunter.automation import issue_agent_knowledge as knowledge
from hunter.automation import issue_agent_remediation as remediation
from hunter.automation import issue_agent_state as state

ROOT = Path(__file__).resolve().parents[1]
HEAD = res.REMEDIATED
FAMILY = res.FAMILY
TESTS = [
    res.TEST,
    "tests/test_issue_575_preventive_obligations.py::test_missing_focused_test_fails_closed_in_bound_record",
]
RECORDED_AT = "2026-11-27T08:28:09Z"


@pytest.fixture(autouse=True)
def _prompt_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HUNTER_PROMPT_AUTOMATION_SIGNING_KEY", "11" * 32)
    monkeypatch.setenv(
        "HUNTER_PROMPT_AUTOMATION_VERIFYING_KEY",
        "d04ab232742bb4ab3a1368bd4615e4e6d0224ab71a016baf8520a332c9778737",
    )


@pytest.fixture
def repos(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    # The canonical pre-push hook exports its own Git worktree bindings.
    # These nested fixture repositories must resolve their own .git metadata.
    for name in ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE", "GIT_PREFIX"):
        monkeypatch.delenv(name, raising=False)
    return rr.repos.__wrapped__(tmp_path)


@pytest.fixture
def store(repos: dict[str, Any]) -> Any:
    return state.GitLedgerStore(repos["remote"], workdir=repos["tmp"] / "work")


# --- the trusted writer identity ---------------------------------------------------------------------------


def test_the_trusted_resolve_finding_job_identity_is_allowed() -> None:
    """The real reconcile job id is a valid writer; a made-up one is refused by the real checker."""

    check = control.run_provenance(ct.FakeGitHub(), ct.CONFIG)
    recorded = {
        "workflow_path": control.RECONCILE_WORKFLOW,
        "role": "reconcile",
        "run_id": 300,
        "run_attempt": 1,
        "head_sha": rt.CONTROL,
    }
    assert check({**recorded, "job": "resolve-finding"}, {})
    assert not check({**recorded, "job": "resolve"}, {})
    assert not check({**recorded, "job": "authorize"}, {})


def test_cmd_resolve_records_the_actual_trusted_workflow_job() -> None:
    """A structural guard: the resolver's writer identity must name the job that actually exists."""

    tree = ast.parse((ROOT / "scripts" / "hunter_issue_agent_lifecycle.py").read_text(encoding="utf-8"))
    command = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "cmd_resolve")
    writer_calls = [
        node
        for node in ast.walk(command)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "_writer"
    ]
    assert len(writer_calls) == 1

    def value(node: ast.expr) -> Any:
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == "control":
            return getattr(control, node.attr)
        return ast.literal_eval(node)

    args = [value(arg) for arg in writer_calls[0].args]
    assert args == ["reconcile", "resolve-finding", control.RECONCILE_WORKFLOW]


# --- a verified manual-PR knowledge view -------------------------------------------------------------------


def manual_view(
    store: state.GitLedgerStore,
    *,
    head: str = HEAD,
    family: str | None = FAMILY,
    tests: list[str] | None = None,
    outcome: str = "matched-family",
    receipt: bool = True,
) -> tuple[str, Any]:
    """An ingested finding with a signed deterministic family link andKnowledge Receipt at ``head``."""

    view = rr.ingested(store, {**rr.OBSERVATION, "reviewed_head_sha": res.HEAD, "path": res.GUARD})
    identity = next(iter(view.findings))
    chosen_tests = list(tests if tests is not None else TESTS)
    writes = [
        knowledge.Write(
            "finding_classified",
            {
                "finding_id": identity,
                "outcome": "matched" if family else "ambiguous",
                "family_id": family,
                "candidate_id": None,
                "basis": "deterministic",
                "regression_tests": [],
                "authorization_id": None,
            },
        )
    ]
    if receipt:
        writes.append(
            knowledge.Write(
                "knowledge_receipt",
                {
                    "finding_id": identity,
                    "fingerprint": view.findings[identity].ingested["fingerprint"],
                    "invariant": "Exact-head remediation evidence for a manually created pull request",
                    "affected_paths": [res.GUARD],
                    "correction_commit": head,
                    "regression_evidence": chosen_tests,
                    "outcome": outcome,
                    "family_id": family if outcome == "matched-family" else None,
                },
            )
        )
    rr.knowledge.append(
        store,
        writes,
        trust=rr.TRUST,
        provenance=rr.rt.trusted,
        signing_key=rr.KEY,
        recorded_by={
            "workflow_path": control.KNOWLEDGE_WORKFLOW,
            "job": "knowledge-ingest",
            "role": "knowledge-ingest",
            "run_id": 100,
            "run_attempt": 1,
            "head_sha": rt.CONTROL,
        },
        recorded_at=RECORDED_AT,
    )
    _head, verified = knowledge.read(store, trust=rr.TRUST, provenance=rr.rt.trusted)
    return identity, verified


def owner_reply_body(head: str = HEAD, family: str = FAMILY, tests: list[str] | None = None) -> str:
    chosen = list(tests if tests is not None else TESTS)
    selectors = " ".join(f"[test:{item}]" for item in chosen)
    return (
        f"Confirmed and fixed in {head}. [family:{family}] "
        f"Exact-head regression evidence: {selectors}. "
        f"Hosted exact-head proof succeeded at {head}."
    )


def owner_reply(comment_id: int = 9001, *, login: str = "fafa33", body: str | None = None) -> dict[str, Any]:
    return {
        "id": comment_id,
        "user": {"login": login},
        "in_reply_to_id": res.COMMENT_ID,
        "body": body if body is not None else owner_reply_body(),
    }


class ManualWorld(res.World):
    """The post-fix world of a manually created PR: a signed receipt and an owner reply on the thread."""

    def __init__(self, *, head: str = HEAD) -> None:
        super().__init__(head=head)
        self.comments: list[dict[str, Any]] = []
        self.resolve_only_fails = False
        self.mutations = 0

    def get(self, path: str) -> control.Read:
        if path.split("?", 1)[0].endswith(f"/pulls/{rr.PULL_REQUEST}/comments"):
            page = int(path.rsplit("&page=", 1)[1]) if "&page=" in path else 1
            start = (page - 1) * control.COMMENTS_PAGE_SIZE
            return control.Read("ok", self.comments[start : start + control.COMMENTS_PAGE_SIZE])
        return super().get(path)

    def graphql(self, query: str, variables: Any) -> control.Read:
        if "resolveReviewThread(input" in query and self.resolve_only_fails:
            return control.Read("unknown")
        return super().graphql(query, variables)

    def reply(self, path: str, body: Any) -> control.Read:
        self.mutations += 1
        return super().reply(path, body)


def manual_world() -> ManualWorld:
    world = ManualWorld()
    world.thread(outdated=True)
    world.comments = [owner_reply()]
    return world


def append_resolution(store: state.GitLedgerStore, view: Any, identity: str, reply_id: int, receipt_digest: str) -> Any:
    writes = remediation.resolution_writes(
        view,
        identity,
        remediated_head_sha=HEAD,
        reply_comment_id=reply_id,
        adoption_receipt_sha256=receipt_digest,
    )
    rr.knowledge.append(
        store,
        writes,
        trust=rr.TRUST,
        provenance=rr.rt.trusted,
        signing_key=rr.KEY,
        recorded_by={
            "workflow_path": control.RECONCILE_WORKFLOW,
            "job": "resolve-finding",
            "role": "reconcile",
            "run_id": 300,
            "run_attempt": 1,
            "head_sha": rt.CONTROL,
        },
        recorded_at=RECORDED_AT,
    )
    _head, closed = knowledge.read(store, trust=rr.TRUST, provenance=rr.rt.trusted)
    return closed


# --- RED-to-GREEN: valid adoption, resolution and idempotency ----------------------------------------------


def test_a_manually_created_pr_is_adopted_from_signed_receipt_evidence(
    store: state.GitLedgerStore,
) -> None:
    identity, view = manual_view(store)
    world = manual_world()
    proof = control.manual_adoption_proof(world, ct.CONFIG, view, identity)
    assert proof is not None
    assert proof.remediated_head_sha == HEAD and proof.preflight_run_id == 555
    assert proof.authorization_id == ""  # no execution authorization is invented for a manual PR
    assert proof.family_id == FAMILY and set(proof.regression_tests) == set(TESTS)
    assert proof.adoption_receipt_sha256
    assert proof.existing_reply_id == 9001
    assert (
        remediation.proven_writes(
            view,
            identity,
            authorization_id="x",
            remediated_head_sha=HEAD,
            receipt_sha256=res.RECEIPT,
            preflight_run_id=555,
        )
        == []
    )


def test_manual_adoption_resolves_the_exact_thread_and_records_it_once(
    store: state.GitLedgerStore,
) -> None:
    identity, view = manual_view(store)
    world = manual_world()
    proof = control.manual_adoption_proof(world, ct.CONFIG, view, identity)
    assert proof is not None
    assert control.resolve_thread(world, ct.CONFIG, proof, "unused") == 9001
    assert world.replies == []  # the owner's valid reply is reused; no duplicate is posted
    assert world.resolved == [res.THREAD_NODE]
    closed = append_resolution(store, view, identity, 9001, proof.adoption_receipt_sha256 or "")
    assert closed.findings[identity].open is False
    assert (
        remediation.resolution_writes(
            closed,
            identity,
            remediated_head_sha=HEAD,
            reply_comment_id=9001,
            adoption_receipt_sha256=proof.adoption_receipt_sha256,
        )
        == []
    )


def test_an_interrupted_resolve_retries_without_a_second_reply(
    store: state.GitLedgerStore,
) -> None:
    identity, view = manual_view(store)
    world = manual_world()
    proof = control.manual_adoption_proof(world, ct.CONFIG, view, identity)
    assert proof is not None
    world.resolve_only_fails = True
    assert control.resolve_thread(world, ct.CONFIG, proof, "unused") is None
    assert world.replies == [] and world.mutations == 0
    world.resolve_only_fails = False
    assert control.resolve_thread(world, ct.CONFIG, proof, "unused") == 9001
    assert world.resolved == [res.THREAD_NODE] and world.mutations == 0


def test_a_thread_already_resolved_by_the_owner_needs_no_mutation(
    store: state.GitLedgerStore,
) -> None:
    identity, view = manual_view(store)
    world = manual_world()
    world.threads.clear()
    world.thread(resolved=True, outdated=True)
    proof = control.manual_adoption_proof(world, ct.CONFIG, view, identity)
    assert proof is not None and proof.existing_reply_id == 9001
    assert control.resolve_thread(world, ct.CONFIG, proof, "unused") == 9001
    assert world.replies == [] and world.resolved == [] and world.mutations == 0


def test_a_head_that_moves_after_proof_is_never_mutated(
    store: state.GitLedgerStore,
) -> None:
    identity, view = manual_view(store)
    world = manual_world()
    proof = control.manual_adoption_proof(world, ct.CONFIG, view, identity)
    assert proof is not None
    world.head = "8" * 40
    assert control.resolve_thread(world, ct.CONFIG, proof, "unused") is None
    assert world.replies == [] and world.resolved == [] and world.mutations == 0


def test_a_current_thread_reopened_after_manual_proof_blocks_mutation(
    store: state.GitLedgerStore,
) -> None:
    """Fresh equivalent-current-thread evidence wins over a proof minted one read earlier."""

    identity, view = manual_view(store)
    world = manual_world()
    proof = control.manual_adoption_proof(world, ct.CONFIG, view, identity)
    assert proof is not None
    repeat = dict(world.threads[0])
    repeat["id"] = "repeat-thread-node"
    repeat["isResolved"] = False
    repeat["isOutdated"] = False
    first = dict(repeat["comments"]["nodes"][0])
    first["databaseId"] = 7778
    repeat["comments"] = {"nodes": [first]}
    world.threads.append(repeat)

    assert control.resolve_thread(world, ct.CONFIG, proof, "unused") is None
    assert world.replies == [] and world.resolved == [] and world.mutations == 0


# --- RED-to-GREEN: missing, stale, ambiguous and unauthorized evidence fails closed ------------------------


@pytest.mark.parametrize(
    "setup",
    [
        pytest.param(lambda w, s: manual_view(s, receipt=False)[1], id="no-signed-receipt"),
        pytest.param(lambda w, s: manual_view(s, head="8" * 40)[1], id="stale-receipt-head"),
        pytest.param(
            lambda w, s: manual_view(s, outcome="pending-adjudication")[1],
            id="no-family-in-receipt",
        ),
        pytest.param(lambda w, s: manual_view(s, tests=["tests/x.py::test_wrong"])[1], id="wrong-tests"),
    ],
)
def test_invalid_receipt_evidence_is_never_adopted(store: state.GitLedgerStore, setup: Any) -> None:
    world = manual_world()
    bad_view = setup(world, store)
    identity = next(iter(bad_view.findings))
    assert control.manual_adoption_proof(world, ct.CONFIG, bad_view, identity) is None


@pytest.mark.parametrize(
    "comments",
    [
        pytest.param([], id="no-owner-reply"),
        pytest.param([owner_reply(login="someone-else")], id="reply-by-non-owner"),
        pytest.param([owner_reply(body=owner_reply_body(family="DFF-999"))], id="wrong-family"),
        pytest.param([owner_reply(body=owner_reply_body(tests=["tests/x.py::test_wrong"]))], id="wrong-tests"),
        pytest.param([owner_reply(body=owner_reply_body(head="8" * 40))], id="stale-reply-head"),
        pytest.param([owner_reply(body="Looks good to me.")], id="no-disposition"),
    ],
)
def test_unauthorized_or_mismatched_owner_replies_are_never_adopted(
    store: state.GitLedgerStore, comments: list[dict[str, Any]]
) -> None:
    identity, view = manual_view(store)
    world = manual_world()
    world.comments = comments
    assert control.manual_adoption_proof(world, ct.CONFIG, view, identity) is None


def test_a_full_owner_reply_page_followed_by_an_empty_page_proves_absence(
    store: state.GitLedgerStore,
) -> None:
    identity, view = manual_view(store)
    world = manual_world()
    world.comments = [
        owner_reply(comment_id=8000 + index, body="unrelated review note")
        for index in range(control.COMMENTS_PAGE_SIZE)
    ]

    assert control.manual_adoption_proof(world, ct.CONFIG, view, identity) is None


def test_valid_owner_reply_on_page_two_after_100_unrelated_comments(
    store: state.GitLedgerStore,
) -> None:
    identity, view = manual_view(store)
    world = manual_world()
    world.comments = [
        owner_reply(comment_id=8000 + index, body="unrelated review note")
        for index in range(control.COMMENTS_PAGE_SIZE + 12)
    ]
    world.comments.append(owner_reply(comment_id=9001, body=owner_reply_body(head=HEAD, family=FAMILY, tests=TESTS)))

    proof = control.manual_adoption_proof(world, ct.CONFIG, view, identity)
    assert proof is not None
    assert proof.existing_reply_id == 9001


def test_short_owner_reply_page_proves_absence(
    store: state.GitLedgerStore,
) -> None:
    identity, view = manual_view(store)
    world = manual_world()
    world.comments = [owner_reply(comment_id=9001, body="unrelated note")]

    assert control.manual_adoption_proof(world, ct.CONFIG, view, identity) is None


def test_unavailable_owner_reply_page_raises_facts_unavailable(
    store: state.GitLedgerStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    identity, view = manual_view(store)
    world = manual_world()
    world.comments = [
        owner_reply(comment_id=8000 + index, body="unrelated note") for index in range(control.COMMENTS_PAGE_SIZE)
    ]
    get = world.get

    def missing_second_page(path: str) -> control.Read:
        if path.endswith(f"/pulls/{rr.PULL_REQUEST}/comments?per_page={control.COMMENTS_PAGE_SIZE}&page=2"):
            return control.Read("absent", None)
        return get(path)

    monkeypatch.setattr(world, "get", missing_second_page)
    with pytest.raises(control.FactsUnavailable, match="review comments are not observable"):
        control.manual_adoption_proof(world, ct.CONFIG, view, identity)


def test_pagination_limit_exhaustion_raises_facts_unavailable(
    store: state.GitLedgerStore,
) -> None:
    identity, view = manual_view(store)
    world = manual_world()
    world.comments = [
        owner_reply(comment_id=8000 + index, body="unrelated note") for index in range(control.COMMENTS_PAGE_SIZE * 100)
    ]

    with pytest.raises(control.FactsUnavailable, match="pagination limit"):
        control.manual_adoption_proof(world, ct.CONFIG, view, identity)


def test_invalid_owner_head_family_selectors_on_later_pages(
    store: state.GitLedgerStore,
) -> None:
    identity, view = manual_view(store)
    world = manual_world()
    world.comments = [
        owner_reply(comment_id=8000 + index, body="unrelated note") for index in range(control.COMMENTS_PAGE_SIZE)
    ]
    world.comments.append(
        owner_reply(comment_id=9001, body=owner_reply_body(head="0" * 40, family=FAMILY, tests=TESTS))
    )

    assert control.manual_adoption_proof(world, ct.CONFIG, view, identity) is None


def test_a_current_thread_repeating_the_claim_blocks_adoption(
    store: state.GitLedgerStore,
) -> None:
    identity, view = manual_view(store)
    world = ManualWorld()
    world.thread(resolved=False, outdated=False, comment=7777)
    world.comments = [owner_reply()]
    assert control.manual_adoption_proof(world, ct.CONFIG, view, identity) is None


def test_a_missing_or_failed_exact_head_preflight_blocks_adoption(
    store: state.GitLedgerStore,
) -> None:
    identity, view = manual_view(store)
    world = manual_world()
    world.preflight = None
    assert control.manual_adoption_proof(world, ct.CONFIG, view, identity) is None
    world.preflight = "failure"
    assert control.manual_adoption_proof(world, ct.CONFIG, view, identity) is None


def test_an_indefinite_thread_read_never_becomes_adoption(
    store: state.GitLedgerStore,
) -> None:
    identity, view = manual_view(store)
    world = manual_world()
    world.graphql_fails = True
    with pytest.raises(control.FactsUnavailable):
        control.manual_adoption_proof(world, ct.CONFIG, view, identity)


def test_a_resolution_record_requires_the_signed_receipt_digest(
    store: state.GitLedgerStore,
) -> None:
    identity, view = manual_view(store)
    digest = view.keys[("knowledge_receipt", identity)]
    assert (
        remediation.resolution_writes(
            view, identity, remediated_head_sha=HEAD, reply_comment_id=9001, adoption_receipt_sha256="0" * 64
        )
        == []
    )
    assert remediation.resolution_writes(view, identity, remediated_head_sha=HEAD, reply_comment_id=9001) == []
    writes = remediation.resolution_writes(
        view, identity, remediated_head_sha=HEAD, reply_comment_id=9001, adoption_receipt_sha256=digest
    )
    assert [item.kind for item in writes] == ["thread_resolved"]
    assert writes[0].evidence["adoption_receipt_sha256"] == digest


# --- RED-to-GREEN: the resolver's control flow, not only its proof helpers ----------------------------------


def _proof(finding_id: str, number: int, *, manual: bool = False) -> control.ResolutionProof:
    return control.ResolutionProof(
        finding_id=finding_id,
        pull_request_number=number,
        thread=control.ReviewThread("thread-" + finding_id[:8], False, True, 9001, "src/x.py", None),
        remediated_head_sha=HEAD,
        preflight_run_id=555,
        authorization_id="" if manual else "auth-" + finding_id[:8],
        receipt_sha256="1" * 64,
        regression_tests=(TESTS[0],),
        family_id=FAMILY,
        adoption_receipt_sha256="2" * 64 if manual else None,
        existing_reply_id=9001 if manual else None,
    )


def _resolve_harness(
    monkeypatch: pytest.MonkeyPatch,
    *,
    active_issues: list[int],
    ledger_failures: set[int],
    governed_findings: set[str],
    manual_findings: set[str],
    conflict_appends: set[int] | None = None,
    unavailable_reads: set[int] | None = None,
    numbers: dict[str, int] | None = None,
) -> tuple[list[str], list[tuple[str, list[Any]]], dict[str, int]]:
    findings = {
        identity: SimpleNamespace(
            open=True,
            classifications={},
            proven=None,
            resolved=None,
            receipt={"family_id": FAMILY} if identity in governed_findings else None,
            ingested={},
        )
        for identity in sorted(governed_findings | manual_findings)
    }
    view = SimpleNamespace(findings=findings)
    outputs: list[str] = []
    appends: list[tuple[str, list[Any]]] = []
    calls = {"governed": 0, "manual": 0, "ledger": 0, "resolve": 0, "append": 0, "read": 0}
    conflicts = set() if conflict_appends is None else conflict_appends
    unavailable = set() if unavailable_reads is None else unavailable_reads
    pr_numbers = {} if numbers is None else numbers

    monkeypatch.setenv("GITHUB_RUN_ID", "300")
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "1")
    monkeypatch.setenv("GITHUB_SHA", rt.CONTROL)
    monkeypatch.setattr(lifecycle, "_github", lambda _configuration: object())
    monkeypatch.setattr(lifecycle, "_store", lambda *_a, **_k: object())
    monkeypatch.setattr(lifecycle, "_knowledge_view", lambda *_a, **_k: view)
    monkeypatch.setattr(lifecycle, "_active_issues", lambda _configuration: list(active_issues))
    monkeypatch.setattr(
        lifecycle,
        "_writer",
        lambda *_a, **_k: SimpleNamespace(recorded_by=lambda: {"job": "resolve-finding"}),
    )
    monkeypatch.setattr(lifecycle, "_ed25519", lambda *_a, **_k: b"0" * 64)
    monkeypatch.setattr(lifecycle, "_output", lambda **values: outputs.extend(f"{k}={v}\n" for k, v in values.items()))
    monkeypatch.setattr(control, "require_anchor", lambda *_a, **_k: None)
    monkeypatch.setattr(control, "run_provenance", lambda *_a, **_k: (lambda *_x, **_y: True))

    def load_ledger(_store: Any, _configuration: Any, _provenance: Any, issue: int) -> tuple[str, Any]:
        calls["ledger"] += 1
        if issue in ledger_failures:
            raise control.FactsUnavailable("no ledger for this manual PR")
        return "head", SimpleNamespace(authorizations={})

    monkeypatch.setattr(control, "load_ledger", load_ledger)

    def governed(_github: Any, _configuration: Any, _known: Any, _ledger: Any, finding_id: str) -> Any:
        calls["governed"] += 1
        return _proof(finding_id, pr_numbers.get(finding_id, 788)) if finding_id in governed_findings else None

    def manual(_github: Any, _configuration: Any, _known: Any, finding_id: str) -> Any:
        calls["manual"] += 1
        return (
            _proof(finding_id, pr_numbers.get(finding_id, 789), manual=True) if finding_id in manual_findings else None
        )

    monkeypatch.setattr(control, "exact_head_proof", governed)
    monkeypatch.setattr(control, "manual_adoption_proof", manual)

    def resolve_thread(*_args: Any, **_kwargs: Any) -> int:
        calls["resolve"] += 1
        return 9001

    monkeypatch.setattr(control, "resolve_thread", resolve_thread)
    monkeypatch.setattr(remediation, "evidence_reply", lambda *_a, **_k: "evidence reply")
    monkeypatch.setattr(
        remediation,
        "proven_writes",
        lambda _view, finding_id, **_k: [SimpleNamespace(kind="finding_proven", finding_id=finding_id)],
    )
    monkeypatch.setattr(
        remediation,
        "resolution_writes",
        lambda _view, finding_id, **_k: [SimpleNamespace(kind="thread_resolved", finding_id=finding_id)],
    )

    def read(_store: Any, *_args: Any, **_kwargs: Any) -> tuple[str, Any]:
        index = calls["read"]
        calls["read"] += 1
        if index in unavailable:
            raise control.FactsUnavailable("Actions provenance is unavailable")
        return "head", view

    calls["read"] = 0
    monkeypatch.setattr(knowledge, "read", read)
    monkeypatch.setattr(knowledge, "proven_receipt_writes", lambda *_a, **_k: [])
    monkeypatch.setattr(knowledge, "verified_receipt_at_head", lambda *_a, **_k: True)
    monkeypatch.setattr(
        knowledge,
        "verified_manual_adoption_at_head",
        lambda _view, finding_id, **_k: "2" * 64 if finding_id in manual_findings else None,
    )

    def append(_store: Any, writes: list[Any], **_kwargs: Any) -> tuple[str, Any, int]:
        index = calls["append"]
        calls["append"] += 1
        if index in conflicts:
            raise state.LedgerConflictError("concurrent knowledge writer")
        appends.append(("head", list(writes)))
        return "head", view, len(writes)

    monkeypatch.setattr(knowledge, "append", append)
    return outputs, appends, calls


def test_manual_adoption_runs_without_any_active_issue_ledger(monkeypatch: pytest.MonkeyPatch) -> None:
    """A manually created PR has no Issue ledger at all; its adoption is still evaluated."""

    outputs, appends, calls = _resolve_harness(
        monkeypatch,
        active_issues=[],
        ledger_failures=set(),
        governed_findings=set(),
        manual_findings={"b" * 64},
    )
    code = lifecycle.cmd_resolve(ct.CONFIG, argparse.Namespace(issue=None))
    assert code == 0
    assert calls["ledger"] == 0
    assert calls["manual"] == 1
    assert [kind for _head, writes in appends for kind in (item.kind for item in writes)] == ["thread_resolved"]
    assert "resolved_pr_numbers=789\n" in outputs


def test_manual_adoption_runs_with_multiple_and_mixed_ledgers(monkeypatch: pytest.MonkeyPatch) -> None:
    """Governed and manual evidence are each evaluated once, even with several active ledgers."""

    outputs, appends, calls = _resolve_harness(
        monkeypatch,
        active_issues=[575, 576, 577],
        ledger_failures={575, 577},
        governed_findings={"a" * 64},
        manual_findings={"b" * 64},
    )
    code = lifecycle.cmd_resolve(ct.CONFIG, argparse.Namespace(issue=None))
    assert code == 0
    assert calls["ledger"] == 3
    assert calls["governed"] == 2  # the one readable ledger's two findings
    assert calls["manual"] == 1  # never re-evaluated merely because another ledger exists
    assert [kind for _head, writes in appends for kind in (item.kind for item in writes)] == [
        "finding_proven",
        "thread_resolved",
        "thread_resolved",
    ]
    assert "resolved_pr_numbers=788\n789\n" in outputs


def test_ledger_conflict_during_governed_proof_defers_only_that_finding(monkeypatch: pytest.MonkeyPatch) -> None:
    """A conflicting governed append must not abort other findings or the manual pass."""

    conflicted = "a" * 64
    unaffected = "c" * 64
    manual = "b" * 64
    conflicts = {0}
    outputs, appends, calls = _resolve_harness(
        monkeypatch,
        active_issues=[575],
        ledger_failures=set(),
        governed_findings={conflicted, unaffected},
        manual_findings={manual},
        conflict_appends=conflicts,
    )
    code = lifecycle.cmd_resolve(ct.CONFIG, argparse.Namespace(issue=None))
    assert code == 0
    assert calls["governed"] == 3  # every governed finding is re-decided; only the conflict is deferred
    assert calls["manual"] == 1
    assert calls["resolve"] == 2  # the conflicting finding never reaches a GitHub mutation
    resolved_ids = [item.finding_id for _head, writes in appends for item in writes]
    assert conflicted not in resolved_ids
    assert unaffected in resolved_ids
    assert manual in resolved_ids
    assert "resolved_pr_numbers=788\n789\n" in outputs

    # A later trusted pass with a quiet ledger remains valid for the deferred finding.
    conflicts.clear()
    assert lifecycle.cmd_resolve(ct.CONFIG, argparse.Namespace(issue=None)) == 0
    assert conflicted in [item.finding_id for _head, writes in appends for item in writes]


def test_ledger_conflict_during_manual_adoption_does_not_stop_unrelated_findings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Manual adoption is independently isolated per finding under a concurrent append."""

    conflicted = "a" * 64
    unaffected = "b" * 64
    conflicts = {0}
    outputs, appends, calls = _resolve_harness(
        monkeypatch,
        active_issues=[],
        ledger_failures=set(),
        governed_findings=set(),
        manual_findings={conflicted, unaffected},
        conflict_appends=conflicts,
    )
    code = lifecycle.cmd_resolve(ct.CONFIG, argparse.Namespace(issue=None))
    assert code == 0
    assert calls["manual"] == 2
    assert calls["resolve"] == 2  # one GitHub mutation per evaluated finding, never a duplicate retry
    resolved_ids = [item.finding_id for _head, writes in appends for item in writes]
    assert resolved_ids == [unaffected]
    assert "resolved_pr_numbers=789\n" in outputs

    conflicts.clear()
    assert lifecycle.cmd_resolve(ct.CONFIG, argparse.Namespace(issue=None)) == 0
    assert conflicted in [item.finding_id for _head, writes in appends for item in writes]


def test_governed_proof_unavailable_defers_only_that_finding(monkeypatch: pytest.MonkeyPatch) -> None:
    """An unavailable governed proof must not suppress independent manual adoption or artifact publication."""

    affected = "a" * 64
    unaffected = "c" * 64
    manual = "b" * 64
    outputs, appends, calls = _resolve_harness(
        monkeypatch,
        active_issues=[575],
        ledger_failures=set(),
        governed_findings={affected, unaffected},
        manual_findings={manual},
        unavailable_reads={0},
        numbers={affected: 787, unaffected: 788, manual: 789},
    )
    assert lifecycle.cmd_resolve(ct.CONFIG, argparse.Namespace(issue=None)) == 0
    assert calls["governed"] == 3  # every known finding is offered governed proof first
    assert calls["manual"] == 1
    assert calls["resolve"] == 2  # the unavailable finding never reaches a GitHub mutation
    resolved_ids = [item.finding_id for _head, writes in appends for item in writes]
    assert affected not in resolved_ids
    assert unaffected in resolved_ids
    assert manual in resolved_ids
    assert "resolved_pr_numbers=787\n" not in outputs
    assert "resolved_pr_numbers=788\n789\n" in outputs


def test_manual_proof_unavailable_defers_only_that_finding(monkeypatch: pytest.MonkeyPatch) -> None:
    """An unavailable manual proof must be deferred before mutation while other manual findings continue."""

    affected = "a" * 64
    unaffected = "b" * 64
    outputs, appends, calls = _resolve_harness(
        monkeypatch,
        active_issues=[],
        ledger_failures=set(),
        governed_findings=set(),
        manual_findings={affected, unaffected},
        unavailable_reads={0},
        numbers={affected: 787, unaffected: 789},
    )
    assert lifecycle.cmd_resolve(ct.CONFIG, argparse.Namespace(issue=None)) == 0
    assert calls["manual"] == 2
    assert calls["resolve"] == 1  # the affected proof is checked before any reply or resolve
    resolved_ids = [item.finding_id for _head, writes in appends for item in writes]
    assert resolved_ids == [unaffected]
    assert "resolved_pr_numbers=787\n" not in outputs
    assert "resolved_pr_numbers=789\n" in outputs


def test_original_non_outdated_thread_can_be_adopted_at_corrected_head(
    store: state.GitLedgerStore,
) -> None:
    identity, view = manual_view(store)
    world = ManualWorld()
    original = world.thread()
    original["comments"]["nodes"][0]["originalCommit"] = {"oid": res.HEAD}
    world.comments = [owner_reply()]
    proof = control.manual_adoption_proof(world, ct.CONFIG, view, identity)
    assert proof is not None
    assert control.resolve_thread(world, ct.CONFIG, proof, "") == 9001


def test_new_equivalent_thread_blocks_mutation_after_adoption_proof(
    store: state.GitLedgerStore,
) -> None:
    identity, view = manual_view(store)
    world = manual_world()
    proof = control.manual_adoption_proof(world, ct.CONFIG, view, identity)
    assert proof is not None
    repeat = world.thread(comment=7777)
    repeat["comments"]["nodes"][0]["originalCommit"] = {"oid": HEAD}
    assert control.resolve_thread(world, ct.CONFIG, proof, "") is None
    assert not world.resolved


@pytest.fixture
def scoped_resolution(store: state.GitLedgerStore, tmp_path: Path) -> Any:
    """The actual signed v2 receipt reader, with an isolated hypothetical open PR."""
    import test_issue_agent_knowledge as kt
    from test_hunter_knowledge_learning_workflow import _fixture_registry_commit
    from test_incremental_knowledge_learning import scoped_dff099_observation

    raw = scoped_dff099_observation()
    registry, writer_head = _fixture_registry_commit(tmp_path)
    _, view = knowledge.read(store, trust=kt.TRUST, provenance=kt.trusted)

    def applies(family: str, path: str) -> bool:
        return family == "DFF-099" and path == raw["path"]

    ingest, refused = knowledge.ingestion_writes(
        view, [raw], repository_id=1, trusted_reviewers=kt.REVIEWERS, applicability=applies
    )
    assert not refused
    receipts, refused = knowledge.receipt_writes(
        view,
        [raw],
        repository_id=1,
        trusted_reviewers=kt.REVIEWERS,
        applicability=applies,
        exact_head=raw["reviewed_head_sha"],
        scoped_registry=registry,
        repository="fafa33/Project-Hunter",
        owner_login="fafa33",
    )
    assert not refused
    _, restored, _ = knowledge.append(
        store,
        [*ingest, *receipts],
        trust=kt.TRUST,
        provenance=kt.trusted,
        signing_key=kt.KEY,
        recorded_by={**kt.recorded_by(), "role": "knowledge-ingest", "head_sha": writer_head},
        recorded_at="2026-10-04T12:00:00Z",
        v2_registry=registry,
        repository="fafa33/Project-Hunter",
        owner_login="fafa33",
    )
    source = raw["owner_adjudication"]
    identity = knowledge.finding_id(1, source["source_pr"], source["opening_comment_id"])
    return source, identity, restored


class ScopedWorld(res.World):
    """Authenticated GitHub observations only; no real repository mutation."""

    def __init__(self, source: dict[str, Any]) -> None:
        super().__init__(head=source["reviewed_head_sha"])
        self.source = source
        self.base = source["reviewed_base_sha"]
        self.pr_state = "open"
        self.owner = {"id": source["owner_id"], "login": source["owner_login"]}
        self.repo = {"id": 1, "full_name": source["repository"], "owner": self.owner}
        self.reply_item = {
            "id": source["reply_comment_id"],
            "user": dict(self.owner),
            "in_reply_to_id": source["opening_comment_id"],
            "pull_request_url": f"https://api.github.com/repos/{source['repository']}/pulls/{source['source_pr']}",
            "path": source["affected_path"],
            "body": source["reply_body"],
        }
        self.comments = [self.reply_item]
        self.thread(outdated=True, comment=source["opening_comment_id"], path=source["affected_path"])
        self.change_after_write = False

    def get(self, path: str) -> control.Read:
        prefix = f"/repos/{self.source['repository']}/pulls"
        if path == f"{prefix}/{self.source['source_pr']}":
            return control.Read(
                "ok",
                {
                    "number": self.source["source_pr"],
                    "state": self.pr_state,
                    "merged": self.pr_state != "open",
                    "head": {"sha": self.head},
                    "base": {"sha": self.base, "repo": self.repo},
                },
            )
        if path == f"{prefix}/comments/{self.source['reply_comment_id']}":
            return control.Read("ok", self.reply_item) if self.reply_item in self.comments else control.Read("unknown")
        if path.startswith(f"{prefix}/{self.source['source_pr']}/comments?"):
            return control.Read("ok", self.comments)
        return super().get(path)

    def graphql(self, query: str, variables: Any) -> control.Read:
        result = super().graphql(query, variables)
        if "resolveReviewThread(input" in query and self.resolved:
            self.threads[0]["isResolved"] = True
            if self.change_after_write:
                self.reply_item["body"] += " changed"
        return result


def test_a1_scoped_signed_receipt_resolves_and_folds_exact_owner_reply(
    scoped_resolution: Any,
    store: state.GitLedgerStore,
) -> None:
    import test_issue_agent_knowledge as kt

    source, identity, view = scoped_resolution
    world = ScopedWorld(source)
    proof = control.manual_adoption_proof(world, ct.CONFIG, view, identity)
    assert proof is not None
    reply_id = control.resolve_thread(world, ct.CONFIG, proof, "")
    assert reply_id == source["reply_comment_id"]
    assert world.resolved and not world.replies
    # After an interrupted acknowledgement, exact live evidence is re-read and
    # no second GitHub mutation is needed.
    assert control.resolve_thread(world, ct.CONFIG, proof, "") == reply_id
    assert len(world.resolved) == 1
    writes = remediation.resolution_writes(
        view,
        identity,
        remediated_head_sha=source["reviewed_head_sha"],
        reply_comment_id=reply_id,
        adoption_receipt_sha256=proof.adoption_receipt_sha256,
        owner_adjudication=proof.owner_adjudication,
    )
    assert len(writes) == 1
    assert writes[0].evidence["owner_reply_sha256"] == source["reply_sha256"]
    assert writes[0].evidence["reviewed_base_sha"] == source["reviewed_base_sha"]
    knowledge.append(
        store,
        writes,
        trust=kt.TRUST,
        provenance=kt.trusted,
        signing_key=kt.KEY,
        recorded_by={
            **kt.recorded_by(),
            "workflow_path": control.RECONCILE_WORKFLOW,
            "job": "resolve-finding",
            "role": "reconcile",
        },
        recorded_at="2026-10-04T12:01:00Z",
    )
    _, closed = knowledge.read(store, trust=kt.TRUST, provenance=kt.trusted)
    assert closed.findings[identity].resolved == writes[0].evidence


@pytest.mark.parametrize(
    "attack", ["edit", "delete", "owner-id", "foreign-pr", "base", "head", "closed", "contradiction", "duplicate"]
)
def test_a1_scoped_owner_reply_rechecked_before_mutation(scoped_resolution: Any, attack: str) -> None:
    source, identity, view = scoped_resolution
    world = ScopedWorld(source)
    proof = control.manual_adoption_proof(world, ct.CONFIG, view, identity)
    assert proof is not None
    if attack == "edit":
        world.reply_item["body"] += " changed"
    elif attack == "delete":
        world.comments.clear()
    elif attack == "owner-id":
        world.reply_item["user"]["id"] += 1
    elif attack == "foreign-pr":
        world.reply_item["pull_request_url"] += "0"
    elif attack == "base":
        world.base = "b" * 40
    elif attack == "head":
        world.head = "c" * 40
    elif attack == "closed":
        world.pr_state = "closed"
    elif attack == "contradiction":
        world.comments.append({**world.reply_item, "id": 99999, "body": "False positive: finding disputed."})
    elif attack == "duplicate":
        world.comments.append({**world.reply_item, "id": 99999})
    assert control.resolve_thread(world, ct.CONFIG, proof, "") is None
    assert not world.resolved and not world.replies
    assert control.manual_adoption_proof(world, ct.CONFIG, view, identity) is None


def test_a1_scoped_reply_changed_during_mutation_is_not_durable_success(scoped_resolution: Any) -> None:
    source, identity, view = scoped_resolution
    world = ScopedWorld(source)
    proof = control.manual_adoption_proof(world, ct.CONFIG, view, identity)
    assert proof is not None
    world.change_after_write = True
    assert control.resolve_thread(world, ct.CONFIG, proof, "") is None
    assert world.resolved  # GitHub mutation happened; cannot claim safe terminal proof.
    assert control.manual_adoption_proof(world, ct.CONFIG, view, identity) is None


def test_a1_lifecycle_carries_scoped_proof_to_signed_fold(
    scoped_resolution: Any,
    store: state.GitLedgerStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from dataclasses import replace

    import test_issue_agent_knowledge as kt

    source, identity, view = scoped_resolution
    world = ScopedWorld(source)
    cfg = replace(ct.CONFIG, state_keys=kt.TRUST.state_keys)
    monkeypatch.setattr(lifecycle, "_github", lambda _cfg: world)
    monkeypatch.setattr(lifecycle, "_store", lambda *_a, **_kw: store)
    monkeypatch.setattr(lifecycle, "_knowledge_view", lambda *_a, **_kw: view)
    monkeypatch.setattr(lifecycle, "_active_issues", lambda _cfg: [])
    monkeypatch.setattr(lifecycle, "_ed25519", lambda *_a: kt.KEY)
    writer = {
        **kt.recorded_by(),
        "workflow_path": control.RECONCILE_WORKFLOW,
        "job": "resolve-finding",
        "role": "reconcile",
    }
    monkeypatch.setattr(lifecycle, "_writer", lambda *_a: SimpleNamespace(recorded_by=lambda: writer))
    monkeypatch.setattr(lifecycle, "_timestamp", lambda: "2026-10-04T12:01:00Z")
    monkeypatch.setattr(control, "require_anchor", lambda *_a: None)
    monkeypatch.setattr(control, "run_provenance", lambda *_a: kt.trusted)
    outputs: list[Any] = []
    monkeypatch.setattr(lifecycle, "_output", lambda **kw: outputs.append(kw))
    monkeypatch.delenv("HUNTER_RESOLUTION_EVIDENCE_PATH", raising=False)
    assert lifecycle.cmd_resolve(cfg, argparse.Namespace(issue=None)) == 0
    _, closed = knowledge.read(store, trust=kt.TRUST, provenance=kt.trusted)
    record = closed.findings[identity].resolved
    assert record is not None and record["owner_reply_sha256"] == source["reply_sha256"]
    assert record["reviewed_base_sha"] == source["reviewed_base_sha"]
    assert record["reply_comment_id"] == source["reply_comment_id"]
    assert len(world.resolved) == 1 and not world.replies
    assert outputs == [{"resolved_pr_numbers": str(source["source_pr"])}]


@pytest.mark.parametrize("attack", ["missing-digest", "changed-digest", "wrong-base", "wrong-reply"])
def test_a1_signed_fold_refuses_forged_scoped_resolution(
    scoped_resolution: Any,
    store: state.GitLedgerStore,
    attack: str,
) -> None:
    import test_issue_agent_knowledge as kt

    source, identity, view = scoped_resolution
    before = store.ref_head(knowledge.KNOWLEDGE_LEDGER_REF)
    digest = view.findings[identity].receipt_digest
    evidence = {
        "finding_id": identity,
        "remediated_head_sha": source["reviewed_head_sha"],
        "reply_comment_id": source["reply_comment_id"],
        "adoption_receipt_sha256": digest,
        "owner_reply_sha256": source["reply_sha256"],
        "reviewed_base_sha": source["reviewed_base_sha"],
    }
    if attack == "missing-digest":
        del evidence["owner_reply_sha256"]
    elif attack == "changed-digest":
        evidence["owner_reply_sha256"] = "0" * 64
    elif attack == "wrong-base":
        evidence["reviewed_base_sha"] = "0" * 40
    else:
        evidence["reply_comment_id"] += 1
    with pytest.raises(state.LedgerCorruptError, match="exact scoped owner reply"):
        knowledge.append(
            store,
            [knowledge.Write("thread_resolved", evidence)],
            trust=kt.TRUST,
            provenance=kt.trusted,
            signing_key=kt.KEY,
            recorded_by={
                **kt.recorded_by(),
                "workflow_path": control.RECONCILE_WORKFLOW,
                "job": "resolve-finding",
                "role": "reconcile",
            },
            recorded_at="2026-10-04T12:01:00Z",
        )
    assert store.ref_head(knowledge.KNOWLEDGE_LEDGER_REF) == before
