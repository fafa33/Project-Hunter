"""Control-domain recorder (S5): provenance (AT-44), anchor, facts, decisions, records -- on the real stack."""

from __future__ import annotations

import dataclasses
import hashlib
import json
import subprocess
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
import test_issue_agent_roles as rt

from hunter.automation import issue_agent_control as control
from hunter.automation import issue_agent_state as state

LIFECYCLE, RECONCILE = control.LIFECYCLE_WORKFLOW, control.RECONCILE_WORKFLOW
BRANCH = f"issue-{rt.ISSUE}-{'a' * 16}"
PIN = state.AnchorPin(ruleset_id=7, updated_at="2026-10-04T00:00:00Z")
NOW = datetime(2026, 10, 4, 13, 0, tzinfo=UTC)
CONFIG = control.Configuration(
    repository=rt.REPOSITORY,
    repository_id=1,
    owner_login="fafa33",
    state_keys=rt.TRUST.state_keys,
    anchor=PIN,
    handoff_recipient=rt.HANDOFF_KEY.public_key(),
    result_recipient=rt.RESULT_KEY.public_key(),
    writer=rt.WRITER,
    authorization_verifying_key="ab" * 32,
    prompt_verifying_key="cd" * 32,
    source_handling=control.SourceHandlingRoot(
        "ef" * 32, hashlib.sha256(bytes.fromhex("ef" * 32)).hexdigest(), "01" * 32
    ),
)


def run(run_id: int, path: str = LIFECYCLE, event: str = "issues", **overrides: Any) -> dict[str, Any]:
    value = {
        "id": run_id,
        "run_attempt": 1,
        "path": path,
        "event": event,
        "head_branch": "main",
        "head_sha": rt.CONTROL,
        "repository": {"id": 1},
        "head_repository": {"id": 1},
        "status": "completed",
    }
    value.update(overrides)
    return value


class FakeGitHub:
    """Definitive facts by path. Unlisted paths are indefinite, so a forgotten fact can never pass silently."""

    def __init__(self) -> None:
        R = rt.REPOSITORY
        self.routes: dict[str, Any] = {
            f"/repos/{R}/rulesets/7": {
                "id": 7,
                "enforcement": "active",
                "updated_at": PIN.updated_at,
                "rules": [{"type": "deletion"}, {"type": "non_fast_forward"}],
            },
            f"/repos/{R}/rules/branches/hunter-state/v1/issue-{rt.ISSUE}": [
                {"type": "deletion", "ruleset_id": 7},
                {"type": "non_fast_forward", "ruleset_id": 7},
            ],
            f"/repos/{R}/actions/runs/100/attempts/1": run(100),
            f"/repos/{R}/actions/runs/300/attempts/1": run(300, RECONCILE, "schedule"),
            f"/repos/{R}/actions/runs/100": run(100, status="in_progress"),
            f"/repos/{R}/actions/runs/100/jobs": {"total_count": 1, "jobs": [self.job("execute", 9)]},
            f"/repos/{R}/git/ref/heads/{BRANCH}": None,
            f"/repos/{R}/pulls": [],
            f"/repos/{R}/actions/runs/100/artifacts": [],
        }
        self.blobs: dict[int, bytes | None] = {}
        self.dispatched: list[tuple[str, dict[str, str]]] = []
        self.reads: list[str] = []

    @staticmethod
    def job(name: str, job_id: int, conclusion: str = "success", status: str = "completed") -> dict[str, Any]:
        return {"id": job_id, "name": name, "status": status, "conclusion": conclusion}

    def artifact(self, artifact_id: int, name: str, content: bytes | None, **extra: Any) -> dict[str, Any]:
        self.blobs[artifact_id] = content
        item = {"id": artifact_id, "name": name, "digest": "sha256:" + "e" * 64, "size_in_bytes": 10, "expired": False}
        item.update(extra)
        self.routes[f"/repos/{rt.REPOSITORY}/actions/artifacts/{artifact_id}"] = item
        return item

    def get(self, path: str) -> control.Read:
        self.reads.append(path)
        parts = urlsplit(path)
        if parts.path not in self.routes:
            return control.Read("unknown")
        value = self.routes[parts.path]
        if isinstance(value, control.Read):
            return value
        if value is None:
            return control.Read("absent")
        if parts.path.endswith("/artifacts") and isinstance(value, list):
            name = parse_qs(parts.query).get("name", [""])[0]
            items = [item for item in value if item["name"] == name]
            return control.Read("ok", {"total_count": len(items), "artifacts": items})
        return control.Read("ok", value)

    def download_artifact(self, artifact_id: int) -> control.Read:
        if artifact_id not in self.blobs:
            return control.Read("unknown")
        return control.Read("ok", self.blobs[artifact_id])

    def dispatch(self, workflow_file: str, inputs: Mapping[str, str]) -> bool:
        self.dispatched.append((workflow_file, dict(inputs)))
        return True


@pytest.fixture(autouse=True)
def _prompt_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HUNTER_PROMPT_AUTOMATION_SIGNING_KEY", "11" * 32)
    monkeypatch.setenv(
        "HUNTER_PROMPT_AUTOMATION_VERIFYING_KEY", "d04ab232742bb4ab3a1368bd4615e4e6d0224ab71a016baf8520a332c9778737"
    )


@pytest.fixture
def repos(tmp_path: Path) -> dict[str, Any]:
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--quiet", "--bare", "--initial-branch=main", str(remote)], check=True)
    seed = tmp_path / "seed"
    subprocess.run(["git", "init", "--quiet", "--initial-branch=main", str(seed)], check=True)
    (seed / "README.md").write_text("base\n")
    rt.git(seed, "add", "README.md")
    rt.git(seed, "-c", "user.name=s", "-c", "user.email=s@s", "-c", "commit.gpgsign=false", "commit", "-qm", "base")
    rt.git(seed, "push", "-q", str(remote), "HEAD:refs/heads/main")
    trusted_repo = tmp_path / "trusted"
    subprocess.run(["git", "clone", "--quiet", str(remote), str(trusted_repo)], check=True)
    return {"tmp": tmp_path, "remote": str(remote), "base": rt.git(seed, "rev-parse", "HEAD"), "trusted": trusted_repo}


@pytest.fixture
def signing_key(tmp_path: Path) -> str:
    path = tmp_path / "signing" / "id"
    path.parent.mkdir()
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(path)], check=True)
    return str(path)


def writer(role: str = "bind", job: str | None = None, workflow: str = LIFECYCLE, run_id: int = 100) -> control.Writer:
    return control.Writer(workflow, job or role, role, run_id, 1, rt.CONTROL)


def step(
    repos: dict[str, Any],
    github: FakeGitHub,
    role: str = "bind",
    configuration: control.Configuration = CONFIG,
    **kw: Any,
) -> state.Decision:
    who = writer("reconcile", workflow=RECONCILE, run_id=300) if role == "reconcile" else writer(role)
    return control.step(
        github=github,
        configuration=configuration,
        store=state.GitLedgerStore(repos["remote"], workdir=repos["tmp"] / f"ctl-{len(github.reads)}-{role}"),
        signing_key=rt.KEY,
        writer=who,
        issue=rt.ISSUE,
        clock=lambda: NOW,
        new_nonce=kw.pop("new_nonce", lambda: "f" * 64),
        **kw,
    )


def ledger_state(repos: dict[str, Any]) -> state.AuthorizationView:
    _, entries = state.GitLedgerStore(repos["remote"], workdir=repos["tmp"] / "check").read(rt.ISSUE)
    view = state.verify_chain(
        [e.record for e in entries], repository_id=1, issue_number=rt.ISSUE, trust=rt.TRUST, provenance=rt.trusted
    )
    return view.authorizations[rt.AUTH]


def executed(repos: dict[str, Any]) -> tuple[rt.Ledger, bytes]:
    ledger, envelope = rt.authorize(repos)
    outcome = rt.execute(repos, ledger, envelope, rt.RecordingIsolation(rt.CANARY))
    assert outcome.sealed_result is not None
    return ledger, outcome.sealed_result


# --- configuration (MISSING_CONFIGURATION is the inert S5 state) --------------------------------------


def test_the_committed_s6_trust_roots_are_provisioned_and_loadable() -> None:
    configuration = control.load_configuration(Path(__file__).resolve().parents[1])
    assert configuration.repository == "fafa33/Project-Hunter"
    assert configuration.repository_id == 1292945327
    assert configuration.owner_login == "fafa33"
    assert configuration.anchor.ruleset_id == 24526712


def provisioned(**overrides: Any) -> dict[str, Any]:
    document = {
        "schema_version": control.TRUST_ROOTS_SCHEMA_VERSION,
        "provisioned": True,
        "repository": rt.REPOSITORY,
        "repository_id": 1,
        "owner_login": "fafa33",
        "state_keys": [rt.KEY.public_key().public_bytes_raw().hex()],
        "anchor": {"ruleset_id": 7, "updated_at": PIN.updated_at},
        "handoff_recipient": rt.HANDOFF_KEY.public_key().public_bytes_raw().hex(),
        "result_recipient": rt.RESULT_KEY.public_key().public_bytes_raw().hex(),
        "writer": {"login": "fafa33", "name": "Farhad5778", "email": "34549283+fafa33@users.noreply.github.com"},
        "authorization_verifying_key": rt.KEY.public_key().public_bytes_raw().hex(),
        "prompt_verifying_key": rt.KEY.public_key().public_bytes_raw().hex(),
        "source_handling": {
            "verification_key": rt.KEY.public_key().public_bytes_raw().hex(),
            "verification_key_sha256": hashlib.sha256(rt.KEY.public_key().public_bytes_raw()).hexdigest(),
            "genesis_rule_sha256": "01" * 32,
        },
    }
    document.update(overrides)
    return document


def write_roots(tmp_path: Path, document: object) -> Path:
    path = tmp_path / control.TRUST_ROOTS_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(document))
    return tmp_path


def test_provisioned_trust_roots_load_exactly(tmp_path: Path) -> None:
    configuration = control.load_configuration(write_roots(tmp_path, provisioned()))
    assert configuration.trust.state_keys.keys() == rt.TRUST.state_keys.keys()
    assert configuration.anchor == PIN and configuration.writer == rt.WRITER


def test_workspace_grant_verifier_is_pinned_in_trust_roots(tmp_path: Path) -> None:
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    issuer_key = Ed25519PrivateKey.generate()
    public = issuer_key.public_key().public_bytes_raw().hex()
    configuration = control.load_configuration(write_roots(tmp_path, provisioned(workspace_grant_verifying_key=public)))
    assert configuration.workspace_grant_verifying_key is not None
    assert configuration.workspace_grant_verifying_key.public_bytes_raw().hex() == public
    assert control.load_configuration(write_roots(tmp_path, provisioned())).workspace_grant_verifying_key is None
    with pytest.raises(control.ControlRefused, match="MISSING_CONFIGURATION"):
        control.load_configuration(write_roots(tmp_path, provisioned(workspace_grant_verifying_key="00" * 31)))


@pytest.mark.parametrize(
    "document",
    [
        provisioned(provisioned=False),
        provisioned(provisioned="true"),
        provisioned(schema_version="v0"),
        provisioned(extra=1),
        provisioned(state_keys=[]),
        provisioned(state_keys=["00" * 31]),
        provisioned(repository_id=0),
        provisioned(repository="not a repository"),
        provisioned(anchor={"ruleset_id": 7}),
        provisioned(writer={"login": "fafa33", "name": "x"}),
        provisioned(prompt_verifying_key="zz"),
        provisioned(source_handling={"verification_key": "ab" * 32}),
        provisioned(
            source_handling={
                "verification_key": "ab" * 32,
                "verification_key_sha256": "00" * 32,
                "genesis_rule_sha256": "01" * 32,
            }
        ),
        [],
    ],
)
def test_any_incomplete_trust_root_is_missing_configuration(tmp_path: Path, document: object) -> None:
    with pytest.raises(control.ControlRefused, match="MISSING_CONFIGURATION"):
        control.load_configuration(write_roots(tmp_path, document))


# --- provenance (AT-44) and anchor ---------------------------------------------------------------------


def recorded_claim() -> dict[str, Any]:
    return {
        "workflow_path": LIFECYCLE,
        "job": "bind",
        "role": "bind",
        "run_id": 100,
        "run_attempt": 1,
        "head_sha": rt.CONTROL,
    }


def test_a_record_from_a_trusted_lifecycle_run_is_valid() -> None:
    assert control.run_provenance(FakeGitHub(), CONFIG)(recorded_claim(), {}) is True


@pytest.mark.parametrize(
    ("recorded", "run_overrides"),
    [
        ({"workflow_path": ".github/workflows/ci.yml"}, {}),
        ({"job": "publish"}, {}),
        ({"role": "finalize"}, {}),
        ({"run_attempt": 2}, {}),
        ({}, {"head_branch": "issue-1-attack"}),
        ({}, {"head_sha": "d" * 40}),
        ({}, {"path": ".github/workflows/ci.yml"}),
        ({}, {"event": "pull_request_target"}),
        ({}, {"run_attempt": 2}),
        ({}, {"repository": {"id": 2}}),
        ({}, {"head_repository": {"id": 2}}),
        ({}, {"id": 101}),
    ],
)
def test_a_record_from_any_other_run_is_invalid(recorded: dict[str, Any], run_overrides: dict[str, Any]) -> None:
    github = FakeGitHub()
    github.routes[f"/repos/{rt.REPOSITORY}/actions/runs/100/attempts/1"] = run(100, **run_overrides)
    assert control.run_provenance(github, CONFIG)({**recorded_claim(), **recorded}, {}) is False


def test_a_deleted_run_is_invalid_but_an_outage_is_never_a_verdict() -> None:
    github = FakeGitHub()
    github.routes[f"/repos/{rt.REPOSITORY}/actions/runs/100/attempts/1"] = None
    assert control.run_provenance(github, CONFIG)(recorded_claim(), {}) is False
    github.routes[f"/repos/{rt.REPOSITORY}/actions/runs/100/attempts/1"] = control.Read("unknown")
    with pytest.raises(control.FactsUnavailable):
        control.run_provenance(github, CONFIG)(recorded_claim(), {})


def test_an_anchor_mismatch_is_the_global_freeze_and_an_outage_is_a_noop() -> None:
    github = FakeGitHub()
    control.require_anchor(github, CONFIG, state.ledger_ref(rt.ISSUE))
    github.routes[f"/repos/{rt.REPOSITORY}/rulesets/7"]["updated_at"] = "2026-10-05T00:00:00Z"
    with pytest.raises(control.Frozen, match="ANCHOR_INTEGRITY_FAILED"):
        control.require_anchor(github, CONFIG, state.ledger_ref(rt.ISSUE))
    github.routes[f"/repos/{rt.REPOSITORY}/rulesets/7"] = control.Read("unknown")
    with pytest.raises(control.FactsUnavailable):
        control.require_anchor(github, CONFIG, state.ledger_ref(rt.ISSUE))


# --- T2 bind ----------------------------------------------------------------------------------------


def test_bind_records_the_single_result_artifact_from_its_sealed_header(repos: dict[str, Any]) -> None:
    _, sealed = executed(repos)
    github = FakeGitHub()
    github.routes[f"/repos/{rt.REPOSITORY}/actions/runs/100/artifacts"] = [
        github.artifact(22, state.result_artifact_name(rt.AUTH), sealed)
    ]
    assert step(repos, github).target_state == state.RESULT_BOUND
    view = ledger_state(repos)
    evidence = view.evidence[state.RESULT_BOUND]
    assert view.state == state.RESULT_BOUND
    assert evidence["result_artifact"]["artifact_id"] == 22 and evidence["executor_job_id"] == 9
    assert evidence["result_artifact"]["ciphertext_sha256"] == state.sha256_hex(sealed)
    assert evidence["result_artifact"]["recipient_key_id"] == rt.recipient_key_id(rt.RESULT_KEY.public_key())


@pytest.mark.parametrize("tamper", ["foreign recipient", "not an envelope", "duplicate"])
def test_bind_refuses_a_result_that_is_not_the_expected_artifact(repos: dict[str, Any], tamper: str) -> None:
    _, sealed = executed(repos)
    github = FakeGitHub()
    name = state.result_artifact_name(rt.AUTH)
    items = [github.artifact(22, name, b"{}" if tamper == "not an envelope" else sealed)]
    if tamper == "duplicate":
        items.append(github.artifact(23, name, sealed))
    github.routes[f"/repos/{rt.REPOSITORY}/actions/runs/100/artifacts"] = items
    configuration = (
        dataclasses.replace(CONFIG, result_recipient=rt.HANDOFF_KEY.public_key())
        if tamper == "foreign recipient"
        else CONFIG
    )
    assert step(repos, github, configuration=configuration).code == "TRANSPORT_INTEGRITY_FAILED"
    view = ledger_state(repos)
    assert view.state == state.FAILED and view.evidence[state.FAILED]["code"] == "TRANSPORT_INTEGRITY_FAILED"


@pytest.mark.parametrize(
    ("conclusion", "advisory", "code"),
    [
        ("skipped", None, "EXECUTION_NOT_STARTED"),
        ("failure", None, "EXECUTION_NOT_COMPLETED"),
        ("success", "SECRET_IN_RESULT", "SECRET_IN_RESULT"),
        ("failure", "MODEL_TIMEOUT", "EXECUTOR_RESULT_TIMEOUT"),
        ("failure", "NOT_A_CODE", "EXECUTION_NOT_COMPLETED"),
    ],
)
def test_no_result_fails_closed_and_never_redispatches_the_model(
    repos: dict[str, Any], conclusion: str, advisory: str | None, code: str
) -> None:
    rt.authorize(repos)
    github = FakeGitHub()
    github.routes[f"/repos/{rt.REPOSITORY}/actions/runs/100/jobs"] = {
        "total_count": 1,
        "jobs": [github.job("execute", 9, conclusion)],
    }
    assert step(repos, github, executor_advisory_code=advisory).code == code
    assert ledger_state(repos).evidence[state.FAILED]["code"] == code
    assert github.dispatched == []


def test_an_indefinite_fact_writes_nothing(repos: dict[str, Any]) -> None:
    rt.authorize(repos)
    github = FakeGitHub()
    github.routes[f"/repos/{rt.REPOSITORY}/actions/runs/100/artifacts"] = control.Read("unknown")
    with pytest.raises(control.FactsUnavailable):
        step(repos, github)
    assert ledger_state(repos).state == state.AUTHORIZED


def test_a_still_running_executor_is_a_noop(repos: dict[str, Any]) -> None:
    rt.authorize(repos)
    github = FakeGitHub()
    github.routes[f"/repos/{rt.REPOSITORY}/actions/runs/100/jobs"] = {
        "total_count": 1,
        "jobs": [github.job("execute", 9, None, "in_progress")],  # type: ignore[arg-type]
    }
    assert step(repos, github).action == "noop"
    assert ledger_state(repos).state == state.AUTHORIZED


def test_a_branch_before_validation_freezes_without_any_write(repos: dict[str, Any]) -> None:
    rt.authorize(repos)
    github = FakeGitHub()
    github.routes[f"/repos/{rt.REPOSITORY}/git/ref/heads/{BRANCH}"] = {"object": {"sha": "d" * 40}}
    with pytest.raises(control.Frozen, match="STATE_ROLLBACK_SUSPECTED"):
        step(repos, github)
    assert ledger_state(repos).state == state.AUTHORIZED


def test_a_forged_ledger_record_freezes(repos: dict[str, Any]) -> None:
    rt.authorize(repos)
    github = FakeGitHub()
    github.routes[f"/repos/{rt.REPOSITORY}/actions/runs/100/attempts/1"] = run(100, head_branch="attacker")
    with pytest.raises(control.Frozen, match="STATE_CORRUPT"):
        step(repos, github)


# --- T3 record-validation -----------------------------------------------------------------------------


def validation_world(repos: dict[str, Any], receipt: dict[str, Any] | None) -> FakeGitHub:
    github = FakeGitHub()
    github.routes[f"/repos/{rt.REPOSITORY}/actions/runs/100/jobs"] = {
        "total_count": 2,
        "jobs": [github.job("execute", 9), github.job("validate", 10)],
    }
    github.artifact(22, state.result_artifact_name(rt.AUTH), b"sealed")
    name = control.outcome_artifact_name(rt.AUTH, "validation", 1)
    items = [] if receipt is None else [github.artifact(31, name, json.dumps(receipt).encode())]
    github.routes[f"/repos/{rt.REPOSITORY}/actions/runs/100/artifacts"] = items
    return github


def test_a_matching_pass_receipt_records_validated(repos: dict[str, Any]) -> None:
    ledger, result = rt.bound_result(repos)
    receipt = rt.validate(repos, ledger, result)
    assert step(repos, validation_world(repos, receipt), role="record-validation").target_state == state.VALIDATED
    evidence = ledger_state(repos).evidence[state.VALIDATED]
    assert evidence["unsigned_commit_sha"] == receipt["unsigned_commit_sha"]
    assert evidence["validator_run_id"] == 100 and evidence["validation_attempts"] == 1


def _ruff_refusal(repos: dict[str, Any]) -> tuple[dict[str, Any], FakeGitHub]:
    ledger, _result = rt.bound_result(repos)
    bound = ledger.view.authorizations[rt.AUTH].evidence
    diagnostics = [{"path": "src/a.py", "code": "F401", "row": 1, "column": 8}]
    refusal = {
        "schema_version": "hunter-issue-agent-validation-receipt-v2",
        "authorization_id": rt.AUTH,
        "execution_id": bound[state.AUTHORIZED]["execution_id"],
        "ciphertext_sha256": bound[state.RESULT_BOUND]["result_artifact"]["ciphertext_sha256"],
        "verdict": "REFUSED",
        "code": "PRE_PUSH_RUFF_FAILED",
        "ruff_failure": {
            "result_sha256": bound[state.RESULT_BOUND]["result_plaintext_sha256"],
            "diagnostics_sha256": state.ruff_diagnostics_digest(diagnostics),
            "diagnostics": diagnostics,
        },
    }
    return refusal, validation_world(repos, refusal)


def test_a_ruff_refusal_is_signed_with_the_job_that_produced_it(repos: dict[str, Any]) -> None:
    refusal, github = _ruff_refusal(repos)
    job = {"id": 10, "name": "validate", "status": "completed", "conclusion": "success", "run_attempt": 3}
    github.routes[f"/repos/{rt.REPOSITORY}/actions/runs/100/jobs"] = {"total_count": 1, "jobs": [job]}
    assert step(repos, github, role="record-validation").code == "PRE_PUSH_RUFF_FAILED"
    failure = ledger_state(repos).evidence[state.FAILED]["ruff_failure"]
    assert (failure["validator_run_id"], failure["validator_run_attempt"], failure["validator_job_id"]) == (100, 3, 10)
    assert failure["diagnostics"] == refusal["ruff_failure"]["diagnostics"]


def test_a_ruff_refusal_from_an_unprovable_job_stays_generic(repos: dict[str, Any]) -> None:
    _refusal, github = _ruff_refusal(repos)
    job = {"id": 10, "name": "validate", "status": "completed", "conclusion": "failure", "run_attempt": 1}
    github.routes[f"/repos/{rt.REPOSITORY}/actions/runs/100/jobs"] = {"total_count": 1, "jobs": [job]}
    assert step(repos, github, role="record-validation").code == "PRE_PUSH_SAFETY_FAILED"
    assert ledger_state(repos).evidence[state.FAILED] == {
        "code": "PRE_PUSH_SAFETY_FAILED",
        "failed_from_state": state.RESULT_BOUND,
    }


@pytest.mark.parametrize("code", sorted(state.VALIDATION_REFUSAL_CODES - {state.VALIDATOR_RECOVERY_TRIGGER}))
def test_a_trusted_validator_refusal_is_terminal(repos: dict[str, Any], code: str) -> None:
    ledger, result = rt.bound_result(repos)
    bound = ledger.view.authorizations[rt.AUTH].evidence
    refusal = {
        "schema_version": "hunter-issue-agent-validation-receipt-v2",
        "authorization_id": rt.AUTH,
        "execution_id": bound[state.AUTHORIZED]["execution_id"],
        "ciphertext_sha256": bound[state.RESULT_BOUND]["result_artifact"]["ciphertext_sha256"],
        "verdict": "REFUSED",
        "code": code,
    }
    assert step(repos, validation_world(repos, refusal), role="record-validation").code == code


@pytest.mark.parametrize(
    "mutation",
    [
        {"result_sha256": "0" * 64},
        {"execution_id": "0" * 64},
        {"ciphertext_sha256": "0" * 64},
        {"base_sha": "0" * 40},
        {"verdict": "REFUSED", "code": "VALIDATION_UNAVAILABLE"},
        {"smuggled": "field"},
    ],
)
def test_a_receipt_not_bound_to_the_ledger_is_ignored_and_validation_resumes(
    repos: dict[str, Any], mutation: dict[str, Any]
) -> None:
    ledger, result = rt.bound_result(repos)
    receipt = {**rt.validate(repos, ledger, result), **mutation}
    decision = step(repos, validation_world(repos, receipt), role="record-validation")
    assert decision.action == "resume"
    view = ledger_state(repos)
    assert view.state == state.RESULT_BOUND and view.pending_resume is not None


def test_a_resume_is_recorded_before_its_nonce_is_dispatched(repos: dict[str, Any]) -> None:
    rt.bound_result(repos)
    github = validation_world(repos, None)
    assert step(repos, github, role="record-validation").action == "resume"
    pending = ledger_state(repos).pending_resume
    assert pending == {
        "stage": "validation",
        "nonce": "f" * 64,
        "attempt": 1,
        "dispatched_at": "2026-10-04T13:00:00Z",
        "bound_run_id": None,
    }
    assert github.dispatched == [
        (
            "hunter-issue-agent-trigger.yml",
            {"issue": str(rt.ISSUE), "authorization_id": rt.AUTH, "stage": "validation", "nonce": "f" * 64},
        )
    ]


def test_bind_role_cannot_write_validation(repos: dict[str, Any]) -> None:
    ledger, result = rt.bound_result(repos)
    receipt = rt.validate(repos, ledger, result)
    assert step(repos, validation_world(repos, receipt), role="bind").action == "noop"
    assert ledger_state(repos).state == state.RESULT_BOUND


# --- resume binding ---------------------------------------------------------------------------------


def resume_world(repos: dict[str, Any]) -> FakeGitHub:
    rt.bound_result(repos)
    github = validation_world(repos, None)
    step(repos, github, role="record-validation")
    github.routes[f"/repos/{rt.REPOSITORY}/actions/runs/400/attempts/1"] = run(400, event="workflow_dispatch")
    github.routes[f"/repos/{rt.REPOSITORY}/compare/{rt.CONTROL}...main"] = {"status": "ahead"}
    return github


def bind_resume(repos: dict[str, Any], github: FakeGitHub, nonce: str = "f" * 64, stage: str = "validation") -> str:
    return control.bind_resume(
        github=github,
        configuration=CONFIG,
        store=state.GitLedgerStore(repos["remote"], workdir=repos["tmp"] / f"bind-{len(github.reads)}"),
        signing_key=rt.KEY,
        writer=writer("bind", job="resume-bind", run_id=400),
        issue=rt.ISSUE,
        authorization_id=rt.AUTH,
        stage=stage,
        nonce=nonce,
        clock=lambda: NOW,
    )


def test_a_resume_run_binds_its_nonce_once(repos: dict[str, Any]) -> None:
    github = resume_world(repos)
    assert bind_resume(repos, github) == rt.CONTROL
    assert ledger_state(repos).pending_resume["bound_run_id"] == 400  # type: ignore[index]
    with pytest.raises(control.ControlRefused, match="RERUN_REFUSED"):
        bind_resume(repos, github)


@pytest.mark.parametrize(("nonce", "stage"), [("e" * 64, "validation"), ("f" * 64, "publication")])
def test_a_stale_or_foreign_resume_is_refused_without_writing(repos: dict[str, Any], nonce: str, stage: str) -> None:
    github = resume_world(repos)
    with pytest.raises(control.ControlRefused, match="RERUN_REFUSED"):
        bind_resume(repos, github, nonce, stage)
    assert ledger_state(repos).pending_resume["bound_run_id"] is None  # type: ignore[index]


def test_a_control_commit_no_longer_on_main_fails_the_authorization(repos: dict[str, Any]) -> None:
    github = resume_world(repos)
    github.routes[f"/repos/{rt.REPOSITORY}/compare/{rt.CONTROL}...main"] = {"status": "diverged"}
    with pytest.raises(control.ControlRefused, match="CONTROL_SHA_NOT_ON_MAIN"):
        bind_resume(repos, github)
    assert ledger_state(repos).evidence[state.FAILED]["code"] == "CONTROL_SHA_NOT_ON_MAIN"


# --- T4 finalize ---------------------------------------------------------------------------------------


def commit_json(repos: dict[str, Any], sha: str, *, verified: bool = True, login: str = "fafa33") -> dict[str, Any]:
    raw = rt.git(repos["trusted"], "cat-file", "commit", sha) + "\n"
    lines, payload, skipping = raw.split("\n"), [], False
    for line in lines:
        if line.startswith("gpgsig "):
            skipping = True
            continue
        if skipping and line.startswith(" "):
            continue
        skipping = False
        payload.append(line)
    return {
        "sha": sha,
        "parents": [{"sha": p} for p in rt.git(repos["trusted"], "rev-list", "--parents", "-n", "1", sha).split()[1:]],
        "author": {"login": login},
        "committer": {"login": login},
        "commit": {
            "tree": {"sha": rt.git(repos["trusted"], "rev-parse", f"{sha}^{{tree}}")},
            "verification": {
                "verified": verified,
                "reason": "valid" if verified else "unsigned",
                "payload": "\n".join(payload),
            },
        },
    }


def published_world(repos: dict[str, Any], signing_key: str) -> tuple[FakeGitHub, str]:
    ledger, result, _ = rt.validated_ledger(repos)
    head = rt.publish(repos, ledger, result, signing_key).head_sha
    rt.git(repos["trusted"], "fetch", "-q", repos["remote"], f"refs/heads/{BRANCH}")
    github = FakeGitHub()
    github.routes[f"/repos/{rt.REPOSITORY}/actions/runs/100/jobs"] = {
        "total_count": 3,
        "jobs": [github.job("execute", 9), github.job("validate", 10), github.job("publish", 11)],
    }
    github.artifact(22, state.result_artifact_name(rt.AUTH), b"sealed")
    github.routes[f"/repos/{rt.REPOSITORY}/git/ref/heads/{BRANCH}"] = {"object": {"sha": head}}
    github.routes[f"/repos/{rt.REPOSITORY}/commits/{head}"] = commit_json(repos, head)
    return github, head


def test_a_conforming_published_head_records_published(repos: dict[str, Any], signing_key: str) -> None:
    github, head = published_world(repos, signing_key)
    assert step(repos, github, role="finalize").target_state == state.PUBLISHED
    evidence = ledger_state(repos).evidence[state.PUBLISHED]
    assert evidence["head_sha"] == head and evidence["commit_verified"] is True
    assert evidence["deadline_completed_at"] == "2026-10-05T13:00:00Z"


@pytest.mark.parametrize(
    "tamper",
    [
        {"verified": False},
        {"login": "someone-else"},
        "payload",
        "tree",
        "parent",
    ],
)
def test_a_non_conforming_head_is_a_conflict_never_published(
    repos: dict[str, Any], signing_key: str, tamper: Any
) -> None:
    github, head = published_world(repos, signing_key)
    path = f"/repos/{rt.REPOSITORY}/commits/{head}"
    if isinstance(tamper, dict):
        github.routes[path] = commit_json(repos, head, **tamper)
    elif tamper == "payload":
        github.routes[path]["commit"]["verification"]["payload"] += "x"
    elif tamper == "tree":
        github.routes[path]["commit"]["tree"]["sha"] = "0" * 40
    else:
        github.routes[path]["parents"] = [{"sha": "0" * 40}]
    assert step(repos, github, role="finalize").code == "REMOTE_BRANCH_CONFLICT"


@pytest.mark.parametrize("code", sorted(state.PUBLICATION_REFUSAL_CODES))
def test_a_trusted_publisher_refusal_is_terminal(repos: dict[str, Any], code: str) -> None:
    rt.validated_ledger(repos)
    github = FakeGitHub()
    github.routes[f"/repos/{rt.REPOSITORY}/actions/runs/100/jobs"] = {
        "total_count": 1,
        "jobs": [github.job("publish", 11)],
    }
    github.artifact(22, state.result_artifact_name(rt.AUTH), b"sealed")
    outcome = {
        "schema_version": control.OUTCOME_SCHEMA_VERSION,
        "authorization_id": rt.AUTH,
        "verdict": "REFUSED",
        "code": code,
    }
    name = control.outcome_artifact_name(rt.AUTH, "publication", 1)
    github.routes[f"/repos/{rt.REPOSITORY}/actions/runs/100/artifacts"] = [
        github.artifact(41, name, json.dumps(outcome).encode())
    ]
    assert step(repos, github, role="finalize").code == code


# --- T5 completion -------------------------------------------------------------------------------------


def completion_world(repos: dict[str, Any], signing_key: str, conclusion: str | None) -> tuple[FakeGitHub, str]:
    github, head = published_world(repos, signing_key)
    step(repos, github, role="finalize")
    github.routes[f"/repos/{rt.REPOSITORY}/pulls"] = [
        {
            "number": 600,
            "node_id": "PR_x",
            "draft": True,
            "base": {"ref": "main", "repo": {"id": 1}},
            "head": {"ref": BRANCH, "sha": head, "repo": {"id": 1}},
        }
    ]
    runs = (
        []
        if conclusion is None
        else [
            {
                "id": 77,
                "run_number": 5,
                "head_sha": head,
                "head_branch": BRANCH,
                "event": "push",
                "run_attempt": 1,
                "status": "completed",
                "conclusion": conclusion,
                "repository": {"id": 1},
                "head_repository": {"id": 1},
            }
        ]
    )
    github.routes[f"/repos/{rt.REPOSITORY}/actions/workflows/{control.PREFLIGHT_WORKFLOW_FILE}/runs"] = {
        "workflow_runs": runs
    }
    return github, head


def test_completed_requires_the_draft_pr_and_a_successful_exact_head_preflight(
    repos: dict[str, Any], signing_key: str
) -> None:
    github, head = completion_world(repos, signing_key, "success")
    assert step(repos, github, role="reconcile").target_state == state.COMPLETED
    evidence = ledger_state(repos).evidence[state.COMPLETED]
    assert evidence["pull_request_head_sha"] == head and evidence["preflight_run_id"] == 77


@pytest.mark.parametrize("tamper", [{"event": "workflow_dispatch"}, {"run_attempt": 2}, {"event": None}])
def test_completion_refuses_untrusted_preflight_run_metadata(
    repos: dict[str, Any], signing_key: str, tamper: dict[str, object]
) -> None:
    github, _ = completion_world(repos, signing_key, "success")
    key = f"/repos/{rt.REPOSITORY}/actions/workflows/{control.PREFLIGHT_WORKFLOW_FILE}/runs"
    github.routes[key]["workflow_runs"][0].update(tamper)
    assert step(repos, github, role="reconcile").action == "noop"
    assert ledger_state(repos).state == state.PUBLISHED


def test_a_failed_preflight_fails_even_with_a_pr(repos: dict[str, Any], signing_key: str) -> None:
    github, _ = completion_world(repos, signing_key, "failure")
    assert step(repos, github, role="reconcile").code == "CANDIDATE_PREFLIGHT_FAILED"


def test_no_preflight_yet_is_a_noop(repos: dict[str, Any], signing_key: str) -> None:
    github, _ = completion_world(repos, signing_key, None)
    assert step(repos, github, role="reconcile").action == "noop"
    assert ledger_state(repos).state == state.PUBLISHED


def test_a_non_draft_pr_never_completes(repos: dict[str, Any], signing_key: str) -> None:
    github, _ = completion_world(repos, signing_key, "success")
    github.routes[f"/repos/{rt.REPOSITORY}/pulls"][0]["draft"] = False
    assert step(repos, github, role="reconcile").action == "noop"


def test_completion_refuses_preflight_run_with_foreign_repository_id(repos: dict[str, Any], signing_key: str) -> None:
    github, _ = completion_world(repos, signing_key, "success")
    github.routes[f"/repos/{rt.REPOSITORY}/actions/workflows/{control.PREFLIGHT_WORKFLOW_FILE}/runs"]["workflow_runs"][
        0
    ]["repository"] = {"id": 999}
    assert step(repos, github, role="reconcile").action == "noop"
    assert ledger_state(repos).state == state.PUBLISHED


def test_completion_refuses_preflight_run_with_foreign_head_repository_id(
    repos: dict[str, Any], signing_key: str
) -> None:
    github, _ = completion_world(repos, signing_key, "success")
    github.routes[f"/repos/{rt.REPOSITORY}/actions/workflows/{control.PREFLIGHT_WORKFLOW_FILE}/runs"]["workflow_runs"][
        0
    ]["head_repository"] = {"id": 999}
    assert step(repos, github, role="reconcile").action == "noop"
    assert ledger_state(repos).state == state.PUBLISHED


def test_completion_refuses_preflight_run_missing_repository_id(repos: dict[str, Any], signing_key: str) -> None:
    github, _ = completion_world(repos, signing_key, "success")
    github.routes[f"/repos/{rt.REPOSITORY}/actions/workflows/{control.PREFLIGHT_WORKFLOW_FILE}/runs"]["workflow_runs"][
        0
    ].pop("repository", None)
    assert step(repos, github, role="reconcile").action == "noop"
    assert ledger_state(repos).state == state.PUBLISHED


def test_completion_refuses_preflight_run_missing_head_repository_id(repos: dict[str, Any], signing_key: str) -> None:
    github, _ = completion_world(repos, signing_key, "success")
    github.routes[f"/repos/{rt.REPOSITORY}/actions/workflows/{control.PREFLIGHT_WORKFLOW_FILE}/runs"]["workflow_runs"][
        0
    ].pop("head_repository", None)
    assert step(repos, github, role="reconcile").action == "noop"
    assert ledger_state(repos).state == state.PUBLISHED


def test_completion_refuses_pr_with_foreign_head_repo_id(repos: dict[str, Any], signing_key: str) -> None:
    github, _ = completion_world(repos, signing_key, "success")
    github.routes[f"/repos/{rt.REPOSITORY}/pulls"][0]["head"]["repo"] = {"id": 999}
    assert step(repos, github, role="reconcile").action == "noop"
    assert ledger_state(repos).state == state.PUBLISHED


def test_completion_refuses_pr_with_foreign_base_repo_id(repos: dict[str, Any], signing_key: str) -> None:
    github, _ = completion_world(repos, signing_key, "success")
    github.routes[f"/repos/{rt.REPOSITORY}/pulls"][0]["base"]["repo"] = {"id": 999}
    assert step(repos, github, role="reconcile").action == "noop"
    assert ledger_state(repos).state == state.PUBLISHED


def test_completion_refuses_pr_missing_head_repo_id(repos: dict[str, Any], signing_key: str) -> None:
    github, _ = completion_world(repos, signing_key, "success")
    github.routes[f"/repos/{rt.REPOSITORY}/pulls"][0]["head"].pop("repo", None)
    assert step(repos, github, role="reconcile").action == "noop"
    assert ledger_state(repos).state == state.PUBLISHED


def test_completion_refuses_pr_missing_base_repo_id(repos: dict[str, Any], signing_key: str) -> None:
    github, _ = completion_world(repos, signing_key, "success")
    github.routes[f"/repos/{rt.REPOSITORY}/pulls"][0]["base"].pop("repo", None)
    assert step(repos, github, role="reconcile").action == "noop"
    assert ledger_state(repos).state == state.PUBLISHED


# --- REST client --------------------------------------------------------------------------------------


class Response:
    def __init__(self, status: int, body: bytes) -> None:
        self.status, self._body = status, body

    def read(self, _limit: int) -> bytes:
        return self._body

    def __enter__(self) -> Response:
        return self

    def __exit__(self, *_: object) -> None:
        return None


def opener(responses: dict[str, Callable[[Any], Any]], seen: list[Any]) -> Callable[[Any, float], Any]:
    def open_(request: Any, _timeout: float) -> Any:
        seen.append(request)
        return responses[request.full_url](request)

    return open_


def test_the_rest_client_maps_only_200_and_404_to_definitive_facts() -> None:
    import urllib.error

    def fail(code: int) -> Callable[[Any], Any]:
        def raise_(request: Any) -> Any:
            raise urllib.error.HTTPError(request.full_url, code, "x", {}, None)  # type: ignore[arg-type]

        return raise_

    base = "https://api.github.com/repos/fafa33/Project-Hunter"
    seen: list[Any] = []
    client = control.GitHubRest(
        rt.REPOSITORY,
        "tok",
        opener=opener(
            {
                f"{base}/a": lambda _r: Response(200, b'{"ok": 1}'),
                f"{base}/b": fail(404),
                f"{base}/c": fail(502),
                f"{base}/d": fail(429),
                f"{base}/e": lambda _r: Response(200, b"not json"),
                f"{base}/f": lambda _r: Response(202, b'{"computing": true}'),
                f"{base}/g": lambda _r: Response(200, b"[" + b"0," * control.MAX_ARTIFACT_BYTES + b"0]"),
            },
            seen,
        ),
        sleep=lambda _seconds: None,
    )
    assert client.get("/repos/fafa33/Project-Hunter/a") == control.Read("ok", {"ok": 1})
    assert client.get("/repos/fafa33/Project-Hunter/b").status == "absent"
    assert {client.get(f"/repos/fafa33/Project-Hunter/{p}").status for p in "cdefg"} == {"unknown"}
    assert all(r.get_header("Authorization") == "Bearer tok" for r in seen)
    with pytest.raises(ValueError):
        client.get("/user")


def test_an_anonymous_client_sends_no_authorization_header() -> None:
    seen: list[Any] = []
    base = "https://api.github.com/repos/fafa33/Project-Hunter"
    client = control.GitHubRest(
        rt.REPOSITORY, None, opener=opener({f"{base}/a": lambda _r: Response(200, b"{}")}, seen)
    )
    assert client.get("/repos/fafa33/Project-Hunter/a").status == "ok"
    assert seen[0].get_header("Authorization") is None
    with pytest.raises(control.ControlRefused, match="MISSING_CONFIGURATION"):
        control.GitHubRest(rt.REPOSITORY, "")


def test_the_artifact_blob_redirect_never_receives_the_token() -> None:
    import io
    import urllib.error
    import zipfile

    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as z:
        z.writestr("result", b"sealed")
    blob = "https://blob.example/signed?sig=x"

    def redirect(request: Any) -> Any:
        raise urllib.error.HTTPError(request.full_url, 302, "Found", {"Location": blob}, None)  # type: ignore[arg-type]

    seen: list[Any] = []
    client = control.GitHubRest(
        rt.REPOSITORY,
        "tok",
        opener=opener(
            {
                "https://api.github.com/repos/fafa33/Project-Hunter/actions/artifacts/5/zip": redirect,
                blob: lambda _r: Response(200, archive.getvalue()),
            },
            seen,
        ),
    )
    assert client.download_artifact(5) == control.Read("ok", b"sealed")
    assert seen[0].get_header("Authorization") == "Bearer tok"
    assert seen[1].get_header("Authorization") is None


def _scripted_client(
    responses: list[Any], *, token: str | None = "tok", sleeps: list[float] | None = None
) -> tuple[control.GitHubRest, list[Any]]:
    """A client whose successive replies are scripted: an int is an HTTP error, a dict is ``(code, headers)``."""

    import urllib.error

    seen: list[Any] = []
    queue = list(responses)

    def open_(request: Any, _timeout: float) -> Any:
        seen.append(request)
        item = queue.pop(0)
        if item == "ok":
            return Response(200, b'{"id": 7}')
        if item == "transport":
            raise urllib.error.URLError("boom")
        code, headers = item if isinstance(item, tuple) else (item, {})
        raise urllib.error.HTTPError(request.full_url, code, "x", headers, None)  # type: ignore[arg-type]

    client = control.GitHubRest(
        rt.REPOSITORY, token, opener=open_, sleep=(sleeps.append if sleeps is not None else lambda _s: None)
    )
    return client, seen


RUN_PATH = f"/repos/{rt.REPOSITORY}/actions/runs/40387832190/attempts/1"


def test_a_transient_failure_recovers_within_a_bounded_number_of_attempts() -> None:
    sleeps: list[float] = []
    client, seen = _scripted_client([502, "transport", "ok"], sleeps=sleeps)
    assert client.get(RUN_PATH) == control.Read("ok", {"id": 7})
    assert len(seen) == 3 and sleeps == [1.0, 2.0]


def test_a_persistent_transient_failure_stays_indefinite_with_a_sanitized_diagnostic() -> None:
    client, seen = _scripted_client([503, 503, 503, "ok"])
    read = client.get(RUN_PATH + "?token=hunter2")
    assert read.status == "unknown" and len(seen) == control.GET_MAX_ATTEMPTS
    assert read.diagnostic is not None
    for expected in ("category=server_error", "http=503", "retryable=true", f"attempts={control.GET_MAX_ATTEMPTS}"):
        assert expected in read.diagnostic
    assert f"endpoint={RUN_PATH}" in read.diagnostic
    assert "hunter2" not in read.diagnostic and "Bearer" not in read.diagnostic
    with pytest.raises(control.FactsUnavailable, match=r"an observation was indefinite \[operation=github_get"):
        control.definitive(read)


def test_a_transport_failure_is_classified_and_never_read_as_absence() -> None:
    client, _ = _scripted_client(["transport"] * 3)
    read = client.get(RUN_PATH)
    assert read.status == "unknown" and read.diagnostic is not None
    assert "category=transport_failure" in read.diagnostic and "http=none" in read.diagnostic


@pytest.mark.parametrize("code", [401, 403, 410, 422, 400])
def test_a_permanent_failure_is_not_retried(code: int) -> None:
    client, seen = _scripted_client([code, "ok"])
    read = client.get(RUN_PATH)
    assert read.status == "unknown" and len(seen) == 1
    assert read.diagnostic is not None and "retryable=false" in read.diagnostic and f"http={code}" in read.diagnostic


def test_a_rate_limit_with_a_short_wait_is_retried_once_the_wait_has_elapsed() -> None:
    sleeps: list[float] = []
    headers = {"Retry-After": "7", "X-RateLimit-Remaining": "0", "X-RateLimit-Limit": "60"}
    client, seen = _scripted_client([(429, headers), "ok"], sleeps=sleeps)
    assert client.get(RUN_PATH).status == "ok"
    assert len(seen) == 2 and sleeps == [7.0]


def test_an_exhausted_anonymous_rate_limit_with_a_distant_reset_stops_without_sleeping() -> None:
    import time as _time

    sleeps: list[float] = []
    headers = {
        "X-RateLimit-Remaining": "0",
        "X-RateLimit-Limit": "60",
        "X-RateLimit-Reset": str(int(_time.time()) + 3000),
        "Set-Cookie": "secret=1",
    }
    client, seen = _scripted_client([(403, headers)], token=None, sleeps=sleeps)
    read = client.get(RUN_PATH)
    assert read.status == "unknown" and len(seen) == 1 and sleeps == []
    assert read.diagnostic is not None
    assert "category=rate_limited" in read.diagnostic and "ratelimit-remaining=0" in read.diagnostic
    assert "ratelimit-limit=60" in read.diagnostic and "secret" not in read.diagnostic
    assert seen[0].get_header("Authorization") is None


def test_a_malformed_success_body_is_classified_and_not_retried() -> None:
    client = control.GitHubRest(
        rt.REPOSITORY,
        "tok",
        opener=opener({f"https://api.github.com{RUN_PATH}": lambda _r: Response(200, b"<html>")}, []),
    )
    read = client.get(RUN_PATH)
    assert read.status == "unknown" and read.diagnostic is not None and "category=malformed_response" in read.diagnostic


def test_an_absent_run_remains_a_definitive_negative_and_is_never_retried() -> None:
    client, seen = _scripted_client([404, "ok"])
    assert client.get(RUN_PATH).status == "absent" and len(seen) == 1


def test_the_diagnostic_never_changes_read_equality() -> None:
    assert control.Read("unknown", diagnostic="x") == control.Read("unknown")
    assert control.Read("unknown", diagnostic="x") != control.Read("absent")


# --- prompt terminalization of a stopped authorization (no fixed-hour wait) ---------------------------------

TRIGGER_RUNS = f"/repos/{rt.REPOSITORY}/actions/workflows/hunter-issue-agent-trigger.yml/runs"


def full_view(repos: dict[str, Any]) -> state.LedgerView:
    _, entries = state.GitLedgerStore(repos["remote"], workdir=repos["tmp"] / "full").read(rt.ISSUE)
    return state.verify_chain(
        [e.record for e in entries], repository_id=1, issue_number=rt.ISSUE, trust=rt.TRUST, provenance=rt.trusted
    )


def nonces(*values: str) -> Callable[[], str]:
    queue = list(values)
    return lambda: queue.pop(0)


def resume_run(
    github: FakeGitHub,
    run_id: int,
    publish: tuple[str, str] | None,
    *,
    outcome: str | None = None,
    view: state.AuthorizationView | None = None,
) -> None:
    """A publication resume run in flight: only its finalize job (the observer itself) is still running."""

    base = f"/repos/{rt.REPOSITORY}/actions/runs/{run_id}"
    github.routes[f"{base}/attempts/1"] = run(run_id, event="workflow_dispatch")
    github.routes[base] = run(run_id, event="workflow_dispatch", status="in_progress")
    jobs = [github.job("finalize", run_id * 10, conclusion="", status="in_progress")]
    if publish is not None:
        jobs.insert(0, github.job("publish", run_id * 10 + 1, conclusion=publish[1], status=publish[0]))
    github.routes[f"{base}/jobs"] = {"total_count": len(jobs), "jobs": jobs}
    github.routes[f"{base}/artifacts"] = []
    if outcome is not None:
        assert view is not None, "refusal must use its own exact authorization view"
        name = control.outcome_artifact_name(rt.AUTH, "publication", control._attempt(view, "publication"))
        document = {
            "schema_version": control.OUTCOME_SCHEMA_VERSION,
            "authorization_id": rt.AUTH,
            "verdict": "REFUSED",
            "code": outcome,
        }
        github.routes[f"{base}/artifacts"] = [github.artifact(run_id, name, json.dumps(document).encode())]


def publication_world(repos: dict[str, Any]) -> FakeGitHub:
    """VALIDATED; the first publish run crashed without an outcome and finalize requested resume attempt 1."""

    rt.validated_ledger(repos)
    github = FakeGitHub()
    github.routes[f"/repos/{rt.REPOSITORY}/actions/runs/100/jobs"] = {
        "total_count": 1,
        "jobs": [github.job("publish", 11, conclusion="failure")],
    }
    github.artifact(22, state.result_artifact_name(rt.AUTH), b"sealed")
    github.routes[TRIGGER_RUNS] = {"workflow_runs": []}
    github.routes[f"/repos/{rt.REPOSITORY}/compare/{rt.CONTROL}...main"] = {"status": "ahead"}
    return github


def finalize_in(repos: dict[str, Any], github: FakeGitHub, run_id: int, *generated: str) -> state.Decision:
    return control.step(
        github=github,
        configuration=CONFIG,
        store=state.GitLedgerStore(repos["remote"], workdir=repos["tmp"] / f"fin-{run_id}-{len(github.reads)}"),
        signing_key=rt.KEY,
        writer=writer("finalize", run_id=run_id),
        issue=rt.ISSUE,
        clock=lambda: NOW,
        new_nonce=nonces(*generated),
    )


def bind_publication(repos: dict[str, Any], github: FakeGitHub, nonce: str, run_id: int) -> None:
    github.routes[f"/repos/{rt.REPOSITORY}/actions/runs/{run_id}/attempts/1"] = run(run_id, event="workflow_dispatch")
    control.bind_resume(
        github=github,
        configuration=CONFIG,
        store=state.GitLedgerStore(repos["remote"], workdir=repos["tmp"] / f"bp-{run_id}"),
        signing_key=rt.KEY,
        writer=writer("bind", job="resume-bind", run_id=run_id),
        issue=rt.ISSUE,
        authorization_id=rt.AUTH,
        stage="publication",
        nonce=nonce,
        clock=lambda: NOW,
    )


def started_resume(repos: dict[str, Any], run_id: int = 400, nonce: str = "a" * 64) -> FakeGitHub:
    github = publication_world(repos)
    assert finalize_in(repos, github, 100, nonce).action == "resume"
    bind_publication(repos, github, nonce, run_id)
    return github


def test_a_definitive_publisher_refusal_in_a_resume_run_terminalizes_in_that_same_run(repos: dict[str, Any]) -> None:
    github = started_resume(repos)
    resume_run(
        github,
        400,
        ("completed", "success"),
        outcome="PUBLICATION_CONTRACT_REFUSED",
        view=full_view(repos).authorizations[rt.AUTH],
    )
    before = len(github.dispatched)
    decision = finalize_in(repos, github, 400, "b" * 64)
    assert (decision.action, decision.code) == ("fail", "PUBLICATION_CONTRACT_REFUSED")
    view = full_view(repos)
    assert view.active is None, "the Issue's authorization lock is released only by the signed terminal record"
    final = view.authorizations[rt.AUTH]
    assert final.state == state.FAILED and final.evidence[state.FAILED]["code"] == "PUBLICATION_CONTRACT_REFUSED"
    assert len(github.dispatched) == before, "a permanently impossible operation is never dispatched again"
    # Replay (a concurrent or later observer) finds no active authorization and writes nothing.
    assert finalize_in(repos, github, 400).action == "noop"


def test_a_crashed_resume_run_is_abandoned_and_the_next_bounded_attempt_starts_without_waiting(
    repos: dict[str, Any],
) -> None:
    github = started_resume(repos)
    resume_run(github, 400, ("completed", "failure"))
    decision = finalize_in(repos, github, 400, "b" * 64)
    assert decision.action == "resume"
    kinds = [r["kind"] for r in full_view(repos).authorizations[rt.AUTH].records][-3:]
    assert kinds == ["resume_bound", "resume_abandoned", "resume_requested"]
    pending = full_view(repos).authorizations[rt.AUTH].pending_resume
    assert pending is not None and pending["nonce"] == "b" * 64 and pending["attempt"] == 2
    assert [stage for _wf, inputs in github.dispatched for stage in [inputs["stage"]]] == ["publication"] * 2
    assert github.dispatched[-1][1]["nonce"] == "b" * 64


def test_the_exhausted_budget_terminalizes_promptly_with_no_further_dispatch(repos: dict[str, Any]) -> None:
    github = started_resume(repos)
    resume_run(github, 400, ("completed", "failure"))
    assert finalize_in(repos, github, 400, "b" * 64).action == "resume"
    bind_publication(repos, github, "b" * 64, 401)
    resume_run(github, 401, ("completed", "failure"))
    dispatched = len(github.dispatched)
    decision = finalize_in(repos, github, 401)
    assert (decision.action, decision.code) == ("fail", "PUBLICATION_UNAVAILABLE")
    view = full_view(repos)
    assert view.active is None and view.authorizations[rt.AUTH].state == state.FAILED
    assert len(github.dispatched) == dispatched


def test_a_resume_whose_publish_job_is_still_running_is_never_interrupted(repos: dict[str, Any]) -> None:
    github = started_resume(repos)
    resume_run(github, 400, ("in_progress", ""))
    records = len(full_view(repos).authorizations[rt.AUTH].records)
    dispatched = len(github.dispatched)
    assert finalize_in(repos, github, 400).action == "noop"
    assert len(full_view(repos).authorizations[rt.AUTH].records) == records
    assert len(github.dispatched) == dispatched


def test_a_resume_run_whose_publish_job_has_not_started_is_not_concluded(repos: dict[str, Any]) -> None:
    github = started_resume(repos)
    resume_run(github, 400, None)
    assert finalize_in(repos, github, 400).action == "noop"
    assert full_view(repos).authorizations[rt.AUTH].pending_resume is not None


def test_unknown_remote_state_writes_nothing_and_never_terminalizes(repos: dict[str, Any]) -> None:
    github = started_resume(repos)
    resume_run(github, 400, ("completed", "failure"))
    del github.routes[f"/repos/{rt.REPOSITORY}/git/ref/heads/{BRANCH}"]  # the branch read is indefinite
    records = len(full_view(repos).authorizations[rt.AUTH].records)
    with pytest.raises(control.FactsUnavailable):
        finalize_in(repos, github, 400, "b" * 64)
    assert len(full_view(repos).authorizations[rt.AUTH].records) == records
    assert full_view(repos).active == rt.AUTH


def test_a_foreign_remote_branch_head_is_a_conflict_not_a_retry(repos: dict[str, Any]) -> None:
    github = started_resume(repos)
    resume_run(github, 400, ("completed", "failure"))
    foreign = "9" * 40
    github.routes[f"/repos/{rt.REPOSITORY}/git/ref/heads/{BRANCH}"] = {"object": {"sha": foreign}}
    github.routes[f"/repos/{rt.REPOSITORY}/commits/{foreign}"] = {"sha": foreign, "parents": [], "commit": {}}
    decision = finalize_in(repos, github, 400, "b" * 64)
    assert (decision.action, decision.code) == ("fail", "REMOTE_BRANCH_CONFLICT")
    assert full_view(repos).active is None


def test_a_concurrent_observer_after_the_chained_step_dispatches_nothing_twice(repos: dict[str, Any]) -> None:
    github = started_resume(repos)
    resume_run(github, 400, ("completed", "failure"))
    assert finalize_in(repos, github, 400, "b" * 64).action == "resume"
    dispatched = len(github.dispatched)
    records = len(full_view(repos).authorizations[rt.AUTH].records)
    # The same observation from a second observer: the new nonce is pending and unbound, within its grace.
    github.routes[f"/repos/{rt.REPOSITORY}/actions/runs/300/attempts/1"] = run(300, RECONCILE, "schedule")
    second = control.step(
        github=github,
        configuration=CONFIG,
        store=state.GitLedgerStore(repos["remote"], workdir=repos["tmp"] / "second"),
        signing_key=rt.KEY,
        writer=writer("reconcile", workflow=RECONCILE, run_id=300),
        issue=rt.ISSUE,
        clock=lambda: NOW,
        new_nonce=nonces("c" * 64),
    )
    assert second.action == "noop"
    assert len(github.dispatched) == dispatched
    assert len(full_view(repos).authorizations[rt.AUTH].records) == records


def test_recovery_only_ever_dispatches_the_model_free_resume_never_the_model(repos: dict[str, Any]) -> None:
    github = started_resume(repos)
    resume_run(github, 400, ("completed", "failure"))
    finalize_in(repos, github, 400, "b" * 64)
    for workflow, inputs in github.dispatched:
        assert workflow == "hunter-issue-agent-trigger.yml"
        assert set(inputs) == {"issue", "authorization_id", "stage", "nonce"}
        assert inputs["stage"] == "publication" and "remediation_authorization" not in inputs


def test_a_stale_control_commit_still_fails_the_authorization_for_a_publication_resume(repos: dict[str, Any]) -> None:
    github = publication_world(repos)
    assert finalize_in(repos, github, 100, "a" * 64).action == "resume"
    github.routes[f"/repos/{rt.REPOSITORY}/compare/{rt.CONTROL}...main"] = {"status": "diverged"}
    with pytest.raises(control.ControlRefused, match="CONTROL_SHA_NOT_ON_MAIN"):
        bind_publication(repos, github, "a" * 64, 400)
    assert full_view(repos).active is None


def test_the_contract_refusal_code_is_a_closed_publication_and_failure_code() -> None:
    assert "PUBLICATION_CONTRACT_REFUSED" in state.PUBLICATION_REFUSAL_CODES
    assert "PUBLICATION_CONTRACT_REFUSED" in state.FAILURE_CODES


def test_a2_workflow_run_writer_provenance_admits_only_existing_resolve_job():
    world = FakeGitHub()
    path = f"/repos/{CONFIG.repository}/actions/runs/300/attempts/1"
    world.routes[path] = run(300, RECONCILE, "workflow_run")
    verify = control.run_provenance(world, CONFIG)
    recorded = {
        "workflow_path": RECONCILE,
        "role": "reconcile",
        "job": "resolve-finding",
        "run_id": 300,
        "run_attempt": 1,
        "head_sha": rt.CONTROL,
    }
    assert verify(recorded, {})
    assert not verify({**recorded, "job": "reconcile"}, {})
    assert not verify({**recorded, "role": "remediate", "job": "reconcile"}, {})


class Facts:
    """Definitive GitHub facts by path; an unlisted path is indefinite, never a silent yes."""

    def __init__(self) -> None:
        self.routes: dict[str, Any] = {}
        self.dispatched: list[tuple[str, dict[str, str]]] = []
        self.reads: list[str] = []

    def open_pr(self, number: int = 600, branch: str = BRANCH, head: str = rt.CONTROL) -> Facts:
        self.routes[f"/repos/{rt.REPOSITORY}/pulls"] = [
            {"number": number, "draft": True, "head": {"ref": branch, "sha": head}, "base": {"ref": "main"}}
        ]
        return self

    def get(self, path: str) -> control.Read:
        self.reads.append(path)
        value = self.routes.get(path.split("?", 1)[0], False)
        if value is False:
            return control.Read("unknown")
        return control.Read("absent") if value is None else control.Read("ok", value)

    def dispatch(self, workflow_file: str, inputs: Mapping[str, str]) -> bool:
        self.dispatched.append((workflow_file, dict(inputs)))
        return True
