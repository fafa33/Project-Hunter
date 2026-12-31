"""ADR 0037 Slice 3b: the canonical authorize composition over the anchored ledgers (T1, D4, D7)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import hunter_issue_agent_provisioner as provisioner
import hunter_issue_agent_trigger as trigger
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
from issue_agent_wire import issue_body_with_scope
from test_issue_agent_source_handling_store import (  # shared real-SH helpers
    OWNER,
    REPOSITORY,
    STATE_KEY,
    TRUST,
    UPDATED_AT,
    bootstrap_ledger,
    build_world,
    store,
    trusted,
)

from hunter.automation import issue_agent_authorize as authorize
from hunter.automation import issue_agent_state as state
from hunter.automation import issue_agent_transport as transport
from hunter.automation.issue_agent_execution import (
    EVIDENCE_DATABASE_ENV,
    ISSUE_AGENT_AUTHORIZATION_LABEL,
    IssueAgentAuthorizationError,
    IssueAgentAuthorizationVerifier,
)
from hunter.evidence_intelligence import source_handling_provenance
from hunter.evidence_intelligence.smart_prompt_routing import PromptAutomationVerifier, PromptTaskAuthorityError
from hunter.evidence_intelligence.source_handling_provenance import production_provenance_resolver

ROOT = Path(__file__).resolve().parents[1]
ISSUER_KEY = Ed25519PrivateKey.from_private_bytes(bytes.fromhex("33" * 32))
RECIPIENT = X25519PrivateKey.generate()
CONTROL = "c" * 40


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    return build_world(tmp_path, monkeypatch)


@pytest.fixture(autouse=True)
def _prompt_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HUNTER_PROMPT_AUTOMATION_SIGNING_KEY", "11" * 32)
    monkeypatch.setenv(
        "HUNTER_PROMPT_AUTOMATION_VERIFYING_KEY", "d04ab232742bb4ab3a1368bd4615e4e6d0224ab71a016baf8520a332c9778737"
    )


def document(
    number: int = 520, body: str = "Create docs/ISSUE_AGENT_CANARY.md.", signing_key: Any = ISSUER_KEY
) -> bytes:
    event = {
        "action": "labeled",
        "repository": {"full_name": REPOSITORY},
        "sender": {"login": OWNER},
        "label": {"name": ISSUE_AGENT_AUTHORIZATION_LABEL},
        "issue": {
            "number": number,
            "state": "open",
            "html_url": f"https://github.com/{REPOSITORY}/issues/{number}",
            "title": "Canary",
            "body": issue_body_with_scope(body),
            "updated_at": UPDATED_AT,
        },
    }
    authorization = trigger.authorize_event(
        event, expected_repository=REPOSITORY, owner_login=OWNER, authorization_label=ISSUE_AGENT_AUTHORIZATION_LABEL
    )
    return trigger.sign_authorization(authorization, signing_key=signing_key).to_json().encode()


def context(attempt: int = 1, run_id: int = 100) -> authorize.RunContext:
    return authorize.RunContext(
        workflow_path=".github/workflows/hunter-issue-agent-trigger.yml",
        run_id=run_id,
        run_attempt=attempt,
        control_sha=CONTROL,
        recorded_at="2026-10-04T12:00:00Z",
    )


def dependencies(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch, **overrides: Any
) -> authorize.AuthorizeDependencies:
    def provision(signed: Any, database: Path) -> object:
        monkeypatch.setenv(EVIDENCE_DATABASE_ENV, str(database))
        monkeypatch.setattr(source_handling_provenance, "_production_view", None)
        return provisioner.provision_issue_authority(provisioner.ProvisionerConfiguration.from_environment(), signed)

    from datetime import UTC, datetime, timedelta

    from hunter.evidence_intelligence.smart_prompt_routing import VerifiedRuntimeCapacity, runtime_invocation_digest

    now = datetime.now(UTC)
    fixture_capacity = VerifiedRuntimeCapacity(
        model_identity="fixture-model@version",
        runtime_identity="fixture-runtime@version",
        tokenizer_identity="fixture-tokenizer@version",
        context_tokens=100_000,
        effective_context_tokens=95_000,
        overhead_tokens=10_000,
        response_tokens=20_000,
        tokens_per_utf8_byte_upper_bound=1,
        evidence_sha256="1" * 64,
        invocation_sha256=runtime_invocation_digest(("fixture-runtime", "--model", "fixture-model")),
        observed_at=(now - timedelta(hours=1)).isoformat(),
        valid_until=(now + timedelta(hours=1)).isoformat(),
    )
    options: dict[str, Any] = dict(
        runtime_capacity=fixture_capacity,
        repository=REPOSITORY,
        repository_id=1,
        owner_login=OWNER,
        issuer_verifier=IssueAgentAuthorizationVerifier.from_environment(),
        prompt_verifier=PromptAutomationVerifier.from_environment(),
        source_handling_verification_key=world["verification_key"],
        source_handling_operator_root=world["operator_root"],
        provenance_resolver=production_provenance_resolver,
        provision=provision,
        trust=TRUST,
        ledger_provenance=trusted,
        state_signing_key=STATE_KEY,
        handoff_recipient=RECIPIENT.public_key(),
        open_issue_agent_pull_request=lambda _issue: False,
        active_lifecycles=lambda: 0,
        compiler_identity_sha256=authorize.compiler_identity(control_sha=CONTROL, checkout=ROOT),
        repository_checkout=ROOT,
    )
    options.update(overrides)
    return authorize.AuthorizeDependencies(**options)


def run_prepare(world: dict[str, Any], monkeypatch: pytest.MonkeyPatch, name: str, doc: bytes | None = None, **kw: Any):
    deps = kw.pop("deps", None) or dependencies(world, monkeypatch)
    return (
        authorize.prepare(
            doc or document(),
            dependencies=deps,
            context=kw.pop("ctx", context()),
            state_store=store(world, f"{name}-state"),
            source_handling_store=store(world, f"{name}-sh"),
            workdir=world["tmp"] / f"work-{name}",
        ),
        deps,
    )


def uploaded(prepared: authorize.Prepared, **overrides: Any) -> authorize.UploadedArtifact:
    fields: dict[str, Any] = dict(
        run_id=100,
        artifact_id=55,
        name=state.handoff_artifact_name(prepared.authorization_id),
        artifact_digest="sha256:" + "e" * 64,
    )
    fields.update(overrides)
    return authorize.UploadedArtifact(**fields)


def heads(world: dict[str, Any], issue: int = 520) -> tuple[Any, Any]:
    reader = store(world, "heads")
    return reader.remote_head(issue), reader.ref_head("refs/heads/hunter-state/v1/source-handling")


def test_authorize_composes_the_canonical_path_and_releases_the_model_atomically(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    bootstrap_ledger(world)
    (prepared, sealed), deps = run_prepare(world, monkeypatch, "ok")
    before = heads(world)
    assert before[0] is None, "prepare writes nothing durable"

    binding = transport.TransportBinding(**prepared.handoff_binding)
    bundle = json.loads(transport.open_sealed(sealed, recipient=RECIPIENT, expected=binding))
    assert bundle["prompt"] and bundle["handoff_document"] and bundle["authorization_id"] == prepared.authorization_id
    lineage = prepared.unsigned_authorized["lineage"]
    assert lineage["prompt_sha256"] == state.sha256_hex(bundle["prompt"].encode())
    assert lineage["reconstruction"] == "EXACT_RECONSTRUCTION_UNAVAILABLE"
    assert lineage["source_handling_record_ids"], "Source Handling records are bound before model release"
    assert b"ISSUE_AGENT_CANARY" not in sealed, "the public envelope carries no plaintext"

    head = authorize.commit(
        prepared,
        uploaded=uploaded(prepared),
        dependencies=deps,
        context=context(),
        state_store=store(world, "ok-commit"),
        source_handling_store=store(world, "ok-commit-sh"),
    )
    _, entries = store(world, "verify").read(520)
    view = state.verify_chain(
        [e.record for e in entries],
        repository_id=1,
        issue_number=520,
        trust=TRUST,
        provenance=trusted,
        indexes=[e.index for e in entries],
    )
    assert head and view.active == prepared.authorization_id
    assert view.authorizations[prepared.authorization_id].state == state.AUTHORIZED
    assert heads(world)[1] != before[1], "the captured Source Handling transactions were appended first"


def test_a_rerun_never_authorizes(world: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    bootstrap_ledger(world)
    with pytest.raises(authorize.AuthorizeRefused, match="RERUN_REFUSED"):
        run_prepare(world, monkeypatch, "rerun", ctx=context(attempt=2))


def test_a_foreign_issuer_cannot_authorize(world: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    bootstrap_ledger(world)
    with pytest.raises(IssueAgentAuthorizationError):
        run_prepare(world, monkeypatch, "forged", doc=document(signing_key=Ed25519PrivateKey.generate()))
    assert heads(world)[0] is None


def _authorize_once(world: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> authorize.Prepared:
    (prepared, _), deps = run_prepare(world, monkeypatch, "first")
    authorize.commit(
        prepared,
        uploaded=uploaded(prepared),
        dependencies=deps,
        context=context(),
        state_store=store(world, "first-commit"),
        source_handling_store=store(world, "first-commit-sh"),
    )
    return prepared


def test_replays_and_concurrent_authorizations_are_refused_before_any_write(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    bootstrap_ledger(world)
    _authorize_once(world, monkeypatch)
    before = heads(world)
    with pytest.raises(authorize.AuthorizeRefused, match="DUPLICATE_AUTHORIZATION"):
        run_prepare(world, monkeypatch, "replay")
    with pytest.raises(authorize.AuthorizeRefused, match="ISSUE_EXECUTION_ACTIVE"):
        run_prepare(world, monkeypatch, "second", doc=document(body="A different request."))
    assert heads(world) == before


@pytest.mark.parametrize(
    ("override", "code"),
    [
        ({"open_issue_agent_pull_request": lambda _issue: True}, "ISSUE_HAS_ACTIVE_DRAFT_PR"),
        ({"open_issue_agent_pull_request": lambda _issue: 1 / 0}, "ISSUE_HAS_ACTIVE_DRAFT_PR"),  # indefinite
        ({"active_lifecycles": lambda: 2}, "ADMISSION_CAP_REACHED"),
        ({"active_lifecycles": lambda: (_ for _ in ()).throw(TimeoutError())}, "ADMISSION_CAP_REACHED"),
    ],
)
def test_admission_preconditions_fail_closed(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch, override: dict[str, Any], code: str
) -> None:
    bootstrap_ledger(world)
    with pytest.raises(authorize.AuthorizeRefused, match=code):
        run_prepare(world, monkeypatch, "pre", deps=dependencies(world, monkeypatch, **override))
    assert heads(world)[0] is None


def test_an_unbootstrapped_source_handling_ledger_blocks(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    with pytest.raises(authorize.AuthorizeRefused, match="SOURCE_HANDLING_BLOCKED"):
        run_prepare(world, monkeypatch, "noboot")


@pytest.mark.parametrize(
    "override",
    [{"run_id": 999}, {"name": "hunter-ia-handoff-" + "0" * 64}, {"artifact_digest": "md5:abc"}, {"expired": True}],
)
def test_commit_refuses_an_artifact_that_does_not_bind_this_run(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch, override: dict[str, Any]
) -> None:
    bootstrap_ledger(world)
    (prepared, _), deps = run_prepare(world, monkeypatch, "art")
    before = heads(world)
    with pytest.raises(authorize.AuthorizeRefused, match="TRANSPORT_INTEGRITY_FAILED"):
        authorize.commit(
            prepared,
            uploaded=uploaded(prepared, **override),
            dependencies=deps,
            context=context(),
            state_store=store(world, "art-c"),
            source_handling_store=store(world, "art-c-sh"),
        )
    assert heads(world) == before


def test_commit_loses_the_cas_when_the_issue_ledger_moved(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    bootstrap_ledger(world)
    (stale, _), deps = run_prepare(world, monkeypatch, "stale")
    (winner, _), _ = run_prepare(world, monkeypatch, "winner", doc=document(body="Winner request."))
    authorize.commit(
        winner,
        uploaded=uploaded(winner),
        dependencies=deps,
        context=context(),
        state_store=store(world, "w-c"),
        source_handling_store=store(world, "w-c-sh"),
    )
    with pytest.raises(state.LedgerConflictError):
        authorize.commit(
            stale,
            uploaded=uploaded(stale),
            dependencies=deps,
            context=context(),
            state_store=store(world, "s-c"),
            source_handling_store=store(world, "s-c-sh"),
        )


def test_a_handoff_not_signed_by_the_pinned_prompt_issuer_is_refused(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    bootstrap_ledger(world)
    monkeypatch.setenv("HUNTER_PROMPT_AUTOMATION_VERIFYING_KEY", "77" * 32)
    foreign_verifier = PromptAutomationVerifier.from_environment()
    monkeypatch.setenv(
        "HUNTER_PROMPT_AUTOMATION_VERIFYING_KEY", "d04ab232742bb4ab3a1368bd4615e4e6d0224ab71a016baf8520a332c9778737"
    )
    with pytest.raises(PromptTaskAuthorityError, match="issuer signature mismatch"):
        run_prepare(world, monkeypatch, "spm", deps=dependencies(world, monkeypatch, prompt_verifier=foreign_verifier))
    assert heads(world)[0] is None


def test_commit_refuses_when_only_the_issue_ledger_moved(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Isolates the Issue-ledger CAS from the Source Handling CAS."""

    from test_issue_agent_state import authorized_evidence

    bootstrap_ledger(world)
    (prepared, _), deps = run_prepare(world, monkeypatch, "iso")
    other = "hunter-issue-agent-authorization:" + "b" * 64
    evidence = authorized_evidence(other, 102)
    by_other = {
        "workflow_path": ".github/workflows/hunter-issue-agent-trigger.yml",
        "job": "authorize",
        "role": "authorize",
        "run_id": 102,
        "run_attempt": 1,
        "head_sha": "c" * 40,
    }
    record = state.sign_record(
        {
            "schema_version": state.RECORD_SCHEMA_VERSION,
            "kind": "transition",
            "record_seq": 0,
            "prev_record_sha256": None,
            "recorded_at": "2026-10-04T12:00:00Z",
            "recorded_by": by_other,
            "repository_id": 1,
            "issue_number": 520,
            "authorization_id": other,
            "state": state.AUTHORIZED,
            "evidence": evidence,
        },
        STATE_KEY,
    )
    view = state.empty_view(1, 520)
    state.apply_record(view, record, trust=TRUST, provenance=trusted)
    store(world, "mover").append(520, None, record, view.index())
    with pytest.raises(state.LedgerConflictError, match="moved since prepare"):
        authorize.commit(
            prepared,
            uploaded=uploaded(prepared),
            dependencies=deps,
            context=context(),
            state_store=store(world, "iso-c"),
            source_handling_store=store(world, "iso-c-sh"),
        )


# --- ADR 0039 L4: finding-driven remediation through the same composition ------------------------------


def _append(
    world: dict[str, Any], prepared: authorize.Prepared, target: str, evidence: dict[str, Any], role: str
) -> None:
    reader = store(world, f"append-{target}")
    head, entries = reader.read(520)
    view = state.verify_chain(
        [e.record for e in entries], repository_id=1, issue_number=520, trust=TRUST, provenance=trusted,
        indexes=[e.index for e in entries],
    )  # fmt: skip
    record = state.sign_record(
        {
            "schema_version": state.RECORD_SCHEMA_VERSION,
            "kind": "transition",
            "record_seq": view.next_seq,
            "prev_record_sha256": view.head_record_digest,
            "recorded_at": "2026-10-04T12:00:00Z",
            "recorded_by": {**context().recorded_by(), "job": role, "role": role},
            "repository_id": 1,
            "issue_number": 520,
            "authorization_id": prepared.authorization_id,
            "state": target,
            "evidence": evidence,
        },
        STATE_KEY,
    )
    state.apply_record(view, record, trust=TRUST, provenance=trusted)
    reader.append(520, head, record, view.index())


def _complete(world: dict[str, Any], prepared: authorize.Prepared, published_head: str) -> None:
    bound = prepared.unsigned_authorized
    artifact = {"run_id": 100, "artifact_id": 22, "artifact_digest": "sha256:" + "e" * 64,
                "ciphertext_sha256": "1" * 64, "aad_sha256": "2" * 64, "recipient_key_id": "3" * 64}  # fmt: skip
    _append(world, prepared, state.RESULT_BOUND, {"result_artifact": artifact, "result_plaintext_sha256": "4" * 64,
            "executor_job_id": 9, "executor_conclusion": "success", "executor_advisory_code": None}, "bind")  # fmt: skip
    validated = {"receipt_sha256": "5" * 64, "result_sha256": "4" * 64, "tree_sha": "6" * 40,
                 "unsigned_commit_sha": "7" * 40, "validation_definition": "8" * 64, "toolchain_sha256": "9" * 64,
                 "validator_run_id": 100, "validation_attempts": 1}  # fmt: skip
    _append(world, prepared, state.VALIDATED, validated, "record-validation")
    identity = state.publication_identity(
        repository_id=1, issue_number=520, authorization_id=prepared.authorization_id, base_sha=bound["base_sha"],
        task_scope_sha256=bound["task_scope_sha256"], execution_id=bound["execution_id"], result_sha256="4" * 64,
        tree_sha="6" * 40, unsigned_commit_sha="7" * 40, control_sha=bound["control_sha"], writer_login=OWNER,
    )  # fmt: skip
    _append(world, prepared, state.PUBLISHED, {"writer_login": OWNER, "publication_identity": identity,
            "head_sha": published_head, "commit_verified": True, "publish_attempts": 1,
            "deadline_completed_at": "2026-10-05T12:00:00Z"}, "finalize")  # fmt: skip
    _append(world, prepared, state.COMPLETED, {"pull_request_number": 600, "pull_request_node_id": "PR_x",
            "pull_request_head_sha": published_head, "draft": True, "preflight_run_id": 77,
            "preflight_conclusion": "success"}, "reconcile")  # fmt: skip


def _remediation_document(prepared: authorize.Prepared, bound_head: str, signing_key: Any = ISSUER_KEY) -> bytes:
    from hunter.automation import issue_agent_remediation as remediation

    issue = {
        "number": 520, "state": "open", "html_url": f"https://github.com/{REPOSITORY}/issues/520", "title": "Canary",
        "body": issue_body_with_scope("Create docs/ISSUE_AGENT_CANARY.md."), "updated_at": UPDATED_AT,
        "labels": [{"name": ISSUE_AGENT_AUTHORIZATION_LABEL}],
    }  # fmt: skip
    group = remediation.remediation_group(
        parent_authorization_id=prepared.authorization_id, issue_number=520, pull_request_number=600,
        bound_head_sha=bound_head, attempt=1,
        findings=[{"finding_id": "f" * 64, "path": "docs/ISSUE_AGENT_CANARY.md", "claim": "the canary must say canary."}],
    )  # fmt: skip
    authorization = remediation.remediation_authorization(
        issue, repository=REPOSITORY, owner_login=OWNER, remediation=group
    )
    scope = remediation.remediation_scope(authorization, prepared.unsigned_authorized["task_scope"])
    return remediation.sign_remediation(authorization, scope, signing_key=signing_key).to_json().encode()


def test_a_finding_remediation_authorizes_on_the_completed_parents_open_pr(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    bootstrap_ledger(world)
    parent = _authorize_once(world, monkeypatch)
    published = "a1" * 20
    _complete(world, parent, published)
    deps = dependencies(world, monkeypatch, open_issue_agent_pull_request=lambda _issue: True)  # the PR is open
    (prepared, sealed), _ = run_prepare(
        world, monkeypatch, "remediate", doc=_remediation_document(parent, published), deps=deps
    )
    evidence = prepared.unsigned_authorized
    assert evidence["execution_branch"] == parent.unsigned_authorized["execution_branch"]
    assert evidence["base_sha"] == published and evidence["task_scope"]["base_sha"] == published
    assert evidence["remediation"] == {
        "parent_authorization_id": parent.authorization_id, "pull_request_number": 600, "bound_head_sha": published,
        "finding_ids": ["f" * 64], "attempt": 1,
    }  # fmt: skip
    bundle = json.loads(
        transport.open_sealed(
            sealed, recipient=RECIPIENT, expected=transport.TransportBinding(**prepared.handoff_binding)
        )
    )
    assert "the canary must say canary." in bundle["prompt"], "the bounded task carries the finding"
    authorize.commit(
        prepared, uploaded=uploaded(prepared), dependencies=deps, context=context(),
        state_store=store(world, "remediate-commit"), source_handling_store=store(world, "remediate-commit-sh"),
    )  # fmt: skip
    _, entries = store(world, "remediate-verify").read(520)
    view = state.verify_chain(
        [e.record for e in entries], repository_id=1, issue_number=520, trust=TRUST, provenance=trusted,
        indexes=[e.index for e in entries],
    )  # fmt: skip
    assert view.active == prepared.authorization_id
    assert view.authorizations[parent.authorization_id].state == state.COMPLETED


def test_a_remediation_of_an_unfinished_parent_is_refused(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    bootstrap_ledger(world)
    parent = _authorize_once(world, monkeypatch)
    with pytest.raises(authorize.AuthorizeRefused, match="ISSUE_EXECUTION_ACTIVE|NOT_ELIGIBLE"):
        run_prepare(world, monkeypatch, "early", doc=_remediation_document(parent, "a1" * 20))


@pytest.mark.parametrize(
    ("reason", "expected"),
    [
        ("PREVENTION_CONTEXT_BUDGET_EXCEEDED", "PREVENTION_CONTEXT_BUDGET_EXCEEDED"),
        ("DUPLICATE_DEFECT_FAMILY", "DUPLICATE_DEFECT_FAMILY"),
        ("INVALID_KNOWLEDGE_OVERLAY_NAMESPACE", "INVALID_KNOWLEDGE_OVERLAY_NAMESPACE"),
        ("DEFECT_REGISTRY_INVALID", "DEFECT_REGISTRY_INVALID"),
        ("INVALID_SCOPE_CONTRACT", "INVALID_SCOPE_CONTRACT"),
        ("INVALID_ENGINEERING_CONTEXT_RECORD", "INVALID_ENGINEERING_CONTEXT_RECORD"),
    ],
)
def test_authorize_diagnostic_is_stable_and_never_leaks_raw_authority_detail(reason: str, expected: str) -> None:
    from hunter.evidence_intelligence.engineering_context_authority import EngineeringContextAuthorityError

    private_detail = "secret-record-id defect registry duplicate defect family"
    error = EngineeringContextAuthorityError(private_detail, reason_code=reason)
    refusal = authorize._engineering_context_refusal(error)
    assert str(refusal) == f"COMPILATION_REFUSED: EngineeringContextAuthorityError/{expected}"
    assert private_detail not in str(refusal)


def test_prepare_reads_configured_checkout_registry_not_ambient_cwd(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    bootstrap_ledger(world)
    checkout = tmp_path / "trusted-control"
    registry = checkout / "docs" / "DEFECT_REGISTRY.json"
    registry.parent.mkdir(parents=True)
    registry.write_bytes((ROOT / "docs" / "DEFECT_REGISTRY.json").read_bytes())
    ambient = tmp_path / "untrusted-ambient"
    ambient.mkdir()
    monkeypatch.chdir(ambient)
    deps = dependencies(world, monkeypatch, repository_checkout=checkout)
    (prepared, _sealed), _deps = run_prepare(world, monkeypatch, "trusted-registry", deps=deps)
    assert prepared.issue_number == 520


def test_prepare_missing_configured_checkout_registry_fails_closed(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    bootstrap_ledger(world)
    checkout = tmp_path / "missing-registry"
    checkout.mkdir()
    deps = dependencies(world, monkeypatch, repository_checkout=checkout)
    with pytest.raises(authorize.AuthorizeRefused, match="EngineeringContextAuthorityError/DEFECT_REGISTRY_INVALID"):
        run_prepare(world, monkeypatch, "missing-registry", deps=deps)


@pytest.mark.parametrize("runtime_bound", [False, True])
def test_c1_related_contract_real_authorizer_and_signed_adaptive_ledger(world, monkeypatch, tmp_path, runtime_bound):
    import hashlib

    from preventive_test_support import _family

    bootstrap_ledger(world)
    paths = ["docs/c1_first.md", "docs/c1_second.md"]
    checkout = tmp_path / "trusted-c1"
    registry = checkout / "docs/DEFECT_REGISTRY.json"
    registry.parent.mkdir(parents=True)
    families = [
        _family("DFF-C1-A", paths[0], invariant="a" * 16500),
        _family("DFF-C1-B", paths[1], invariant="ب" * 8000),
    ]
    registry.write_text(
        json.dumps(
            {
                "version": 1,
                "families": families,
                "preventive_obligations": [
                    {
                        "id": "PO-C1-A",
                        "families": ["DFF-C1-A"],
                        "changed_paths": [paths[0]],
                        "selectors": ["tests/test_a.py::test_a"],
                    },
                    {
                        "id": "PO-C1-B",
                        "families": ["DFF-C1-B"],
                        "changed_paths": [paths[1]],
                        "selectors": ["tests/test_b.py::test_b"],
                    },
                ],
            }
        )
    )
    scope = {
        "branch_pattern": "issue-*",
        "base_ref": "main",
        "base_sha": "a" * 40,
        "allowed_paths": paths,
        "prohibited_paths": [],
    }
    chunks = [
        ("## Mission\nExact current task.\n## Acceptance Criteria\n- Preserve every rule.\n", "REQUIRED"),
        ("## Required implementation\nCorrect the first file to preserve its mandatory rule.\n", "REQUIRED"),
        ("## Historical source\n" + "x" * 45380 + "\n", "HISTORY"),
        ("<!-- hunter-task-scope-v1\n" + json.dumps(scope) + "\n-->\n", "SCOPE"),
    ]
    source = "".join(text for text, _ in chunks)
    cursor = 0
    ranges = []
    for text, kind in chunks:
        raw = text.encode()
        ranges.append(
            {
                "start": cursor,
                "end": cursor + len(raw),
                "kind": kind,
                "sha256": hashlib.sha256(raw).hexdigest(),
                "reason": "owner fixture classification",
            }
        )
        if text.startswith("## Required implementation"):
            ranges[-1]["paths"] = [paths[0]]
            ranges[-1]["reason"] = "Fix the first file to uphold its mandatory invariant; the second remains read-only."
        cursor += len(raw)
    contract = json.dumps(
        {
            "schema_version": "hunter-execution-contract-v1",
            "source_sha256": hashlib.sha256(source.encode()).hexdigest(),
            "ranges": ranges,
            "objective": "Execute only the first scoped work path and read-only evaluate the inherited second path.",
            "editable_paths": [paths[0]],
        },
        ensure_ascii=False,
    )
    ref = {
        "schema_version": "hunter-execution-contract-ref-v1",
        "comment_id": 9001,
        "owner_id": 123,
        "source_sha256": hashlib.sha256(source.encode()).hexdigest(),
        "contract_sha256": hashlib.sha256(contract.encode()).hexdigest(),
    }
    body = source + "<!-- hunter-execution-contract-ref-v1\n" + json.dumps(ref) + "\n-->"
    event = {
        "action": "labeled",
        "repository": {"full_name": REPOSITORY},
        "sender": {"login": OWNER},
        "label": {"name": ISSUE_AGENT_AUTHORIZATION_LABEL},
        "issue": {
            "number": 520,
            "state": "open",
            "html_url": f"https://github.com/{REPOSITORY}/issues/520",
            "title": "C1 related owner fixture",
            "body": body,
            "updated_at": UPDATED_AT,
        },
    }
    signed = trigger.sign_authorization(
        trigger.authorize_event(
            event,
            expected_repository=REPOSITORY,
            owner_login=OWNER,
            authorization_label=ISSUE_AGENT_AUTHORIZATION_LABEL,
        ),
        signing_key=ISSUER_KEY,
    )
    comment = {
        "id": 9001,
        "issue_url": f"https://api.github.com/repos/{REPOSITORY}/issues/520",
        "user": {"login": OWNER, "id": 123},
        "body": contract,
    }
    reads = []

    def read_comment(comment_id):
        reads.append(comment_id)
        return comment

    from datetime import UTC, datetime, timedelta

    from hunter.evidence_intelligence.smart_prompt_routing import (
        VerifiedRuntimeCapacity,
        runtime_engineering_profile,
        runtime_invocation_digest,
    )

    capacity = None
    if runtime_bound:
        now = datetime.now(UTC)
        # Synthetic, explicitly injected verified-runtime fixture, not a model/provider claim.
        capacity = VerifiedRuntimeCapacity(
            model_identity="model@version",
            runtime_identity="runtime@version",
            tokenizer_identity="tokenizer@version",
            context_tokens=100_000,
            effective_context_tokens=95_000,
            overhead_tokens=10_000,
            response_tokens=20_000,
            tokens_per_utf8_byte_upper_bound=1,
            evidence_sha256="1" * 64,
            invocation_sha256=runtime_invocation_digest(("fixture-runtime", "--model", "fixture-model")),
            observed_at=(now - timedelta(minutes=5)).isoformat(),
            valid_until=(now + timedelta(minutes=5)).isoformat(),
        )
    deps = dependencies(
        world,
        monkeypatch,
        repository_checkout=checkout,
        execution_contract_comment=read_comment,
        runtime_capacity=capacity,
    )
    if not runtime_bound:
        # Even a separately signed owner proposal inside TaskScope cannot create
        # an editable path without a positive REQUIRED-range necessity binding.
        # The real Authorizer must refuse before an authorization is committed.
        bad_contract = json.dumps({**json.loads(contract), "editable_paths": paths}, ensure_ascii=False)
        bad_ref = {**ref, "contract_sha256": hashlib.sha256(bad_contract.encode()).hexdigest()}
        bad_body = source + "<!-- hunter-execution-contract-ref-v1\n" + json.dumps(bad_ref) + "\n-->"
        bad_event = {**event, "issue": {**event["issue"], "body": bad_body}}
        bad_signed = trigger.sign_authorization(
            trigger.authorize_event(
                bad_event,
                expected_repository=REPOSITORY,
                owner_login=OWNER,
                authorization_label=ISSUE_AGENT_AUTHORIZATION_LABEL,
            ),
            signing_key=ISSUER_KEY,
        )
        comment["body"] = bad_contract
        before = heads(world)
        with pytest.raises(authorize.AuthorizeRefused, match="COMPILATION_REFUSED"):
            run_prepare(world, monkeypatch, "c1-necessity-refused", doc=bad_signed.to_json().encode(), deps=deps)
        assert heads(world) == before
        assert reads == [9001]
        reads.clear()
        comment["body"] = contract
    (prepared, sealed), _ = run_prepare(world, monkeypatch, "c1-related", doc=signed.to_json().encode(), deps=deps)
    assert reads == [9001]
    bundle = json.loads(
        transport.open_sealed(
            sealed, recipient=RECIPIENT, expected=transport.TransportBinding(**prepared.handoff_binding)
        )
    )
    assert bundle["schema_version"] == "hunter-issue-agent-handoff-bundle-v2"
    assert bundle["manifest"]["editable_paths"] == [paths[0]]
    assert all(u["prompt"] for u in bundle["units"])
    if capacity is None:
        assert "runtime_capacity" not in bundle["manifest"]
        assert bundle["manifest"]["schema_version"] == "hunter-adaptive-prompt-plan-v2"
        assert len(bundle["units"]) > 1
        assert prepared.unsigned_authorized["lineage"]["adaptive_execution"] == "staged-v1"
    else:
        assert bundle["manifest"]["runtime_capacity"] == capacity.document()
        assert bundle["manifest"]["schema_version"] == "hunter-adaptive-prompt-plan-v3"
        assert bundle["manifest"]["available_input_bytes"] == capacity.maximum_prompt_bytes
        assert len(bundle["units"]) == 1 and len(bundle["units"][0]["prompt"].encode()) > 28672
    from hunter.automation.n8n_handoff import PromptAutomationEnvelopeHandoff

    envelope = PromptAutomationEnvelopeHandoff.from_json(bundle["units"][0]["handoff_document"]).to_envelope()
    envelope.verify_issuer_signature(deps.prompt_verifier)
    from hunter.evidence_intelligence.smart_prompt_routing import validate_adaptive_manifest

    exact_scope = authorize.SignedIssueAgentAuthorization.from_json(signed.to_json()).implementation_scope
    if capacity is not None:
        assert envelope.profile_identity == runtime_engineering_profile(capacity).profile_identity
        missing = dict(bundle["manifest"])
        missing.pop("runtime_capacity")
        with pytest.raises(PromptTaskAuthorityError):
            validate_adaptive_manifest(missing, exact_scope)
        malformed = {**bundle["manifest"], "runtime_capacity": {**capacity.document(), "overhead_tokens": -1}}
        with pytest.raises(PromptTaskAuthorityError):
            validate_adaptive_manifest(malformed, exact_scope)
    else:
        validate_adaptive_manifest(bundle["manifest"], exact_scope)
    assert sorted(p for u in bundle["manifest"]["units"] for p in u["paths"]) == paths
    assert [p for u in bundle["manifest"]["units"] for p in u["write_paths"]] == [paths[0]]
    lineage = prepared.unsigned_authorized["lineage"]
    assert lineage["adaptive_unit_count"] == len(bundle["units"]) and "adaptive_plan" not in lineage
    head = authorize.commit(
        prepared,
        uploaded=uploaded(prepared),
        dependencies=deps,
        context=context(),
        state_store=store(world, "c1-related-commit"),
        source_handling_store=store(world, "c1-related-sh"),
    )
    assert head and heads(world)[0] == head


def test_532_direct_authorizer_binds_verified_runtime_and_rejects_expired(world, monkeypatch):
    from dataclasses import replace
    from datetime import UTC, datetime, timedelta

    from hunter.automation.n8n_handoff import PromptAutomationEnvelopeHandoff
    from hunter.evidence_intelligence.smart_prompt_routing import (
        VerifiedRuntimeCapacity,
        runtime_engineering_profile,
        runtime_invocation_digest,
    )

    bootstrap_ledger(world)
    now = datetime.now(UTC)
    capacity = VerifiedRuntimeCapacity(
        model_identity="model@version",
        runtime_identity="runtime@version",
        tokenizer_identity="tokenizer@version",
        context_tokens=100_000,
        effective_context_tokens=95_000,
        overhead_tokens=10_000,
        response_tokens=20_000,
        tokens_per_utf8_byte_upper_bound=1,
        evidence_sha256="1" * 64,
        invocation_sha256=runtime_invocation_digest(("fixture-runtime", "--model", "fixture-model")),
        observed_at=(now - timedelta(minutes=5)).isoformat(),
        valid_until=(now + timedelta(minutes=5)).isoformat(),
    )
    expired = replace(capacity, valid_until=(now - timedelta(minutes=1)).isoformat())
    with pytest.raises(authorize.AuthorizeRefused) as refused:
        run_prepare(
            world, monkeypatch, "expired-runtime", deps=dependencies(world, monkeypatch, runtime_capacity=expired)
        )
    assert refused.value.code == "COMPILATION_REFUSED"
    assert heads(world)[0] is None
    deps = dependencies(world, monkeypatch, runtime_capacity=capacity)
    (prepared, sealed), _ = run_prepare(world, monkeypatch, "runtime-bound", deps=deps)
    bundle = json.loads(
        transport.open_sealed(
            sealed, recipient=RECIPIENT, expected=transport.TransportBinding(**prepared.handoff_binding)
        )
    )
    assert bundle["runtime_capacity"] == capacity.document()
    envelope = PromptAutomationEnvelopeHandoff.from_json(bundle["handoff_document"]).to_envelope()
    envelope.verify_issuer_signature(deps.prompt_verifier)
    assert envelope.profile_identity == runtime_engineering_profile(capacity).profile_identity
    assert prepared.unsigned_authorized["lineage"]["handoff_sha256"] == state.sha256_hex(state.canonical_json(bundle))


def test_532_staged_execution_recovers_signed_prefix_and_validates_actual_chain(world, monkeypatch, tmp_path):
    """Real issuer/compiler/ledger/transport/Git; only the provider and hosted observations are fixtures."""
    import os
    import subprocess
    from types import SimpleNamespace

    from preventive_test_support import _family

    from hunter.automation import issue_agent_control as control
    from hunter.automation import issue_agent_replacement_executor as core
    from hunter.automation import issue_agent_roles as roles
    from hunter.automation.issue_agent_mac_fallback import MacCodexIsolation

    def git(cwd, *args):
        return subprocess.run(
            ["git", *args],
            cwd=cwd,
            check=True,
            capture_output=True,
            text=True,
            env={**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"},
        ).stdout.strip()

    remote = tmp_path / "source.git"
    git(tmp_path, "init", "--bare", "--initial-branch=main", str(remote))
    seed = tmp_path / "seed"
    git(tmp_path, "init", "--initial-branch=main", str(seed))
    (seed / "README.md").write_text("base\n")
    git(seed, "add", "README.md")
    git(
        seed,
        "-c",
        "user.name=fixture",
        "-c",
        "user.email=fixture@example.test",
        "-c",
        "commit.gpgsign=false",
        "commit",
        "-m",
        "base",
    )
    git(seed, "push", str(remote), "HEAD:refs/heads/main")
    base = git(seed, "rev-parse", "HEAD")
    paths = ["docs/stage-first.md", "docs/stage-second.md"]
    control_checkout = tmp_path / "control"
    registry = control_checkout / "docs" / "DEFECT_REGISTRY.json"
    registry.parent.mkdir(parents=True)
    families = [_family(f"DFF-STAGE-{i}", path, invariant=chr(97 + i) * 17500) for i, path in enumerate(paths)]
    registry.write_text(
        json.dumps(
            {
                "version": 1,
                "families": families,
                "preventive_obligations": [
                    {
                        "id": f"PO-STAGE-{i}",
                        "families": [family["id"]],
                        "changed_paths": [path],
                        "selectors": [f"tests/test_{i}.py::test_required"],
                    }
                    for i, (path, family) in enumerate(zip(paths, families, strict=True))
                ],
            }
        )
    )
    task_scope = {
        "branch_pattern": "issue-*",
        "base_ref": "main",
        "base_sha": base,
        "allowed_paths": paths,
        "prohibited_paths": [],
    }
    body = "Execute both scoped independent stages.\n<!-- hunter-task-scope-v1\n" + json.dumps(task_scope) + "\n-->\n"
    event = {
        "action": "labeled",
        "repository": {"full_name": REPOSITORY},
        "sender": {"login": OWNER},
        "label": {"name": ISSUE_AGENT_AUTHORIZATION_LABEL},
        "issue": {
            "number": 520,
            "state": "open",
            "html_url": f"https://github.com/{REPOSITORY}/issues/520",
            "title": "Staged fixture",
            "body": body,
            "updated_at": UPDATED_AT,
        },
    }
    signed = trigger.sign_authorization(
        trigger.authorize_event(
            event,
            expected_repository=REPOSITORY,
            owner_login=OWNER,
            authorization_label=ISSUE_AGENT_AUTHORIZATION_LABEL,
        ),
        signing_key=ISSUER_KEY,
    )
    bootstrap_ledger(world)
    fallback_key = X25519PrivateKey.generate()
    result_key = X25519PrivateKey.generate()
    fallback_seals = []
    deps = dependencies(
        world,
        monkeypatch,
        runtime_capacity=None,
        repository_checkout=control_checkout,
        fallback_handoff_recipient=fallback_key.public_key(),
    )
    prepared, _ = authorize.prepare(
        signed.to_json().encode(),
        dependencies=deps,
        context=context(),
        state_store=store(world, "stage-prepare"),
        source_handling_store=store(world, "stage-sh-prepare"),
        workdir=tmp_path / "stage-prepare",
        fallback_sink=fallback_seals.append,
    )
    assert prepared.unsigned_authorized["lineage"]["adaptive_unit_count"] == 2
    auth = prepared.authorization_id
    authorize.commit(
        prepared,
        uploaded=uploaded(prepared),
        dependencies=deps,
        context=context(),
        state_store=store(world, "stage-commit"),
        source_handling_store=store(world, "stage-sh-commit"),
        fallback_uploaded=uploaded(prepared, artifact_id=56, name=state.fallback_handoff_artifact_name(auth)),
    )
    ledger = store(world, "stage-ledger")

    def load():
        head, entries = ledger.read(520)
        view = state.verify_chain(
            [e.record for e in entries],
            repository_id=1,
            issue_number=520,
            trust=TRUST,
            provenance=trusted,
            indexes=[e.index for e in entries],
        )
        return head, view

    def append(kind, target, evidence, role, run_id):
        head, view = load()
        record = state.sign_record(
            {
                "schema_version": state.RECORD_SCHEMA_VERSION,
                "kind": kind,
                "record_seq": view.next_seq,
                "prev_record_sha256": view.head_record_digest,
                "recorded_at": "2026-10-04T12:00:00Z",
                "recorded_by": {
                    "workflow_path": ".github/workflows/hunter-issue-agent-trigger.yml",
                    "job": role,
                    "role": role,
                    "run_id": run_id,
                    "run_attempt": 1,
                    "head_sha": CONTROL,
                },
                "repository_id": 1,
                "issue_number": 520,
                "authorization_id": auth,
                "state": target,
                "evidence": evidence,
            },
            STATE_KEY,
        )
        state.apply_record(view, record, trust=TRUST, provenance=trusted)
        ledger.append(520, head, record, view.index())

    _, view = load()
    fallback_id = view.authorizations[auth].binding("fallback")["execution_id"]
    append(
        "transition",
        state.FALLBACK_AUTHORIZED,
        {
            "primary_executor_job_id": 5,
            "primary_executor_conclusion": "success",
            "primary_cause": "RATE_LIMIT",
            "stderr_category": "RATE_LIMIT",
            "probe_category": "RATE_LIMIT",
            "primary_result_artifacts": 0,
            "fallback_executor": "codex",
            "fallback_execution_id": fallback_id,
        },
        "bind",
        100,
    )
    calls = []

    def stage_run(run_id, stage, checkpoint=None):
        isolation = object.__new__(MacCodexIsolation)
        isolation.attested = True
        isolation.attestation_sha256 = str(stage) * 64
        isolation.session_secrets = ()
        isolation.prepare = lambda *paths: None
        isolation.stop = lambda: None

        def model(argv, *, cwd, public_env, secret_env, stdin, timeout):
            prompt = json.loads(stdin.decode().split("\nOBJECTIVE\n", 1)[1].split("\n\nAUTHORITY\n", 1)[0])
            context_data = prompt["governed_prevention_context"]
            assigned = context_data["scope_allowed_paths"]
            assert len(assigned) == 1
            if calls:
                assert (cwd / calls[0]).read_text() == "stage verified\n"
            calls.append(assigned[0])
            target = cwd / assigned[0]
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("stage verified\n")
            return 0

        isolation.run = model
        return roles.run_executor(
            issue=520,
            authorization_id=auth,
            context=roles.RoleContext(run_id, 1),
            ledger=roles.LedgerAccess(store(world, f"stage-read-{stage}-{len(calls)}"), TRUST, trusted),
            handoff_envelope=fallback_seals[0],
            checkpoint_envelope=checkpoint,
            config=roles.ExecutorConfig(
                remote=str(remote),
                model_argv=("codex", "exec", "--model", "fixture"),
                model_public_env={},
                model_secret_env={},
                handoff_key=fallback_key,
                result_recipient=result_key.public_key(),
                prompt_verifier=deps.prompt_verifier,
                repository=REPOSITORY,
                stage_attestation_sha256=isolation.attestation_sha256,
            ),
            isolation=isolation,
            workroot=tmp_path / f"work-{stage}-{len(calls)}",
        )

    def claim(stage, run_id):
        nonce = str(stage) * 64
        append(
            "resume_requested",
            state.FALLBACK_AUTHORIZED,
            {"stage": "fallback", "nonce": nonce, "attempt": stage, "dispatched_at": "2026-10-04T12:00:00Z"},
            "owner-decision" if stage == 1 else "bind",
            100 if stage == 1 else 101,
        )
        append("resume_bound", state.FALLBACK_AUTHORIZED, {"nonce": nonce, "run_id": run_id}, "bind", run_id)

    claim(1, 101)
    first = stage_run(101, 1)
    assert first.sealed_checkpoint and not first.sealed_result and len(calls) == 1
    _, verified = load()
    view = verified.authorizations[auth]
    artifact = state.ArtifactFact(
        57, state.stage_checkpoint_artifact_name(auth, 1), "sha256:" + "e" * 64, len(first.sealed_checkpoint), False
    )

    class ArtifactReader:
        def download_artifact(self, artifact_id):
            assert artifact_id == 57
            return control.Read("ok", first.sealed_checkpoint)

    evidence = control._bound_stage_checkpoint(
        ArtifactReader(),
        SimpleNamespace(repository_id=1, fallback_handoff_recipient=fallback_key.public_key()),
        view,
        artifact,
        6,
        None,
    )
    append("stage_checkpoint", state.FALLBACK_AUTHORIZED, evidence, "bind", 101)
    claim(2, 102)
    with pytest.raises(roles.RoleRefused, match="TRANSPORT_INTEGRITY_FAILED"):
        stage_run(102, 2, first.sealed_checkpoint + b"tampered")
    assert len(calls) == 1
    second = stage_run(102, 2, first.sealed_checkpoint)
    assert second.sealed_result and not second.sealed_checkpoint and len(calls) == 2 and len(set(calls)) == 2
    header = transport.header(second.sealed_result)
    append(
        "transition",
        state.RESULT_BOUND,
        {
            "result_artifact": {
                "run_id": 102,
                "artifact_id": 58,
                "artifact_digest": "sha256:" + "e" * 64,
                "ciphertext_sha256": state.sha256_hex(second.sealed_result),
                "aad_sha256": header.digest(),
                "recipient_key_id": header.recipient_key_id,
            },
            "result_plaintext_sha256": header.plaintext_sha256,
            "executor_job_id": 7,
            "executor_conclusion": "success",
            "executor_advisory_code": None,
            "fallback": {
                "execution_attempt": 2,
                "executor": "codex",
                "attestation_sha256": "2" * 64,
                "deadline_published_at": "2026-10-04T18:00:00Z",
            },
        },
        "bind",
        102,
    )

    def local_safety(repo, *, validated, isolation_user, identity):
        head = core.build_unsigned_candidate_commit(repo, validated=validated, identity=identity)
        return core.SafetyProof(head, core.candidate_tree(repo, head))

    receipt = roles.run_validator(
        issue=520,
        authorization_id=auth,
        repository=REPOSITORY,
        ledger=roles.LedgerAccess(store(world, "stage-validate"), TRUST, trusted),
        result_envelope=second.sealed_result,
        result_key=result_key,
        trusted_repo=seed,
        isolation_user="fixture",
        writer=roles.WriterIdentity(OWNER, "fixture", "fixture@example.test"),
        validation_definition="9" * 64,
        toolchain_sha256="8" * 64,
        safety=local_safety,
    )
    assert receipt["verdict"] == "PASS" and receipt["base_sha"] == base
    assert all(git(seed, "show", f"{receipt['unsigned_commit_sha']}:{path}") == "stage verified" for path in paths)
