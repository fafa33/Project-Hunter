"""Issue #575 finding 3: a long-running issuer must resolve knowledge per authorization.

The service composes once at process startup, but authorizations are minted
against the currently verified DPM/SPM knowledge.  This suite holds one issuer
object alive while knowledge changes, then proves that a later signed
authorization compiles and verifies against its own matching context.  A stale,
missing or mismatched context is refused; the signed lineage checks remain the
only authority.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import hunter_issue_agent_issuer as issuer
import pytest
import test_issue_agent_issuer as tii

from hunter.automation import issue_agent_state as state
from hunter.automation.issue_agent_execution import (
    IssueAgentExecutionError,
    SignedIssueAgentAuthorization,
)
from hunter.evidence_intelligence.engineering_context_authority import EngineeringContextAuthority


class FakeContext:
    """A minimal ECA stand-in whose canonical bytes identify one knowledge state."""

    def __init__(self, marker: str) -> None:
        self.marker = marker

    def canonical_json(self, key: str, *, scope: Any) -> str:
        return json.dumps({"key": key, "marker": self.marker}, sort_keys=True)


class FakeMachine:
    def __init__(self, *, engineering_context_authority: FakeContext, **_kwargs: Any) -> None:
        self.context = engineering_context_authority


class FakeIngress:
    def __init__(self, *, machine: FakeMachine, routes: Any, profiles: Any) -> None:
        self.machine = machine

    def compile(self, _request: Any, *, implementation_scope: Any) -> Any:
        marker = self.machine.context.marker
        content = f"prompt-{marker}"
        build_id = f"build-{marker}"
        return SimpleNamespace(
            envelope=SimpleNamespace(
                verify_issuer_signature=lambda _verifier: None,
                build_record_id=build_id,
                envelope_id=f"envelope-{marker}",
            ),
            compilation=SimpleNamespace(
                manifest=SimpleNamespace(build_record_id=build_id),
                orchestration=SimpleNamespace(
                    build_result=SimpleNamespace(prompt_artifact=SimpleNamespace(content=content))
                ),
            ),
        )


class NoOpBoundary:
    def preflight(self, *_args: Any, **_kwargs: Any) -> None:
        return None

    def ingest(self, *_args: Any, **_kwargs: Any) -> None:
        return None


class NoOpLedger:
    def claim(self, *_args: Any, **_kwargs: Any) -> None:
        return None

    def record_dispatch(self, *_args: Any, **_kwargs: Any) -> None:
        return None

    def fail(self, *_args: Any, **_kwargs: Any) -> None:
        return None


def _scope_digest(signed: SignedIssueAgentAuthorization) -> str:
    scope = signed.implementation_scope
    return hashlib.sha256(
        state.canonical_json(
            {
                "task_id": scope.task_id,
                "branch_pattern": scope.branch_pattern,
                "base_ref": scope.base_ref,
                "base_sha": scope.base_sha,
                "allowed_paths": list(scope.allowed_paths),
                "prohibited_paths": list(scope.prohibited_paths),
            }
        )
    ).hexdigest()


def _evidence(document: str, signed: SignedIssueAgentAuthorization, marker: str) -> dict[str, Any]:
    context = FakeContext(marker)
    prompt = hashlib.sha256(f"prompt-{marker}".encode()).hexdigest()
    dpm = hashlib.sha256(
        context.canonical_json("engineering.implement", scope=signed.implementation_scope).encode()
    ).hexdigest()
    return {
        "authorization_envelope_sha256": hashlib.sha256(document.encode("utf-8")).hexdigest(),
        "task_scope_sha256": _scope_digest(signed),
        "lineage": {"prompt_sha256": prompt, "dpm_context_sha256": dpm},
    }


def _services(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    marker_by_authorization: dict[str, str | None],
    documents: dict[str, str],
    *,
    initial_ingress_marker: str = "old",
    signed_marker_by_authorization: dict[str, str] | None = None,
) -> Any:
    monkeypatch.setattr(issuer, "SmartPromptMachine", FakeMachine)
    monkeypatch.setattr(issuer, "GovernedEngineeringTaskIngress", FakeIngress)
    monkeypatch.setattr(issuer, "serialize_prompt_automation_handoff", lambda _envelope: "handoff")
    for name in (
        "HUNTER_WORKSPACE_API_URL",
        "HUNTER_WORKSPACE_REGISTRY_PATH",
        "HUNTER_WORKSPACE_AUTHORITY_KEY_HEX",
        "HUNTER_WORKSPACE_CHECKPOINT",
        "HUNTER_WORKSPACE_LEASE_TOKEN",
    ):
        monkeypatch.delenv(name, raising=False)
    deployment = tii.Deployment(tmp_path)
    signed_markers = signed_marker_by_authorization or marker_by_authorization
    evidence = {
        identity: _evidence(document, SignedIssueAgentAuthorization.from_json(document), signed_markers[identity])
        for identity, (document, marker) in {
            identity: (documents[identity], marker)
            for identity, marker in marker_by_authorization.items()
            if marker is not None
        }.items()
    }
    binding = issuer.LineageBinding(
        knowledge_overlay=(),
        engineering_context_authority=FakeContext(initial_ingress_marker),
        verify_dispatch=issuer.bind_dispatch_to_lineage(lambda authorization: evidence[authorization.authorization_id]),
        resolve_context=lambda authorization: (
            cast(EngineeringContextAuthority, FakeContext(marker))
            if (marker := marker_by_authorization[authorization.authorization_id])
            else None
        ),
    )
    frozen_ingress = FakeIngress(
        machine=FakeMachine(engineering_context_authority=FakeContext(initial_ingress_marker)),
        routes=(),
        profiles=(),
    )
    services = deployment.services()
    return dataclasses.replace(
        services,
        ingress=frozen_ingress,
        boundary=NoOpBoundary(),
        ledger=NoOpLedger(),
        lineage_binding=binding,
    )


def test_a_live_issuer_accepts_authorization_minted_after_knowledge_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first_document = tii._authorization_document()
    second_document = tii._authorization_document(title="A later authorization after knowledge changed")
    first = SignedIssueAgentAuthorization.from_json(first_document)
    second = SignedIssueAgentAuthorization.from_json(second_document)
    services = _services(
        tmp_path,
        monkeypatch,
        {
            first.authorization.authorization_id: "old",
            second.authorization.authorization_id: "new",
        },
        {
            first.authorization.authorization_id: first_document,
            second.authorization.authorization_id: second_document,
        },
    )

    assert (
        issuer.prepare_authorization(services, first).authorization.authorization_id
        == first.authorization.authorization_id
    )
    # No restart, no recomposition: the same services object resolves the new context.
    assert (
        issuer.prepare_authorization(services, second).authorization.authorization_id
        == second.authorization.authorization_id
    )


def test_a_mismatched_knowledge_context_is_refused_without_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    document = tii._authorization_document()
    signed = SignedIssueAgentAuthorization.from_json(document)
    services = _services(
        tmp_path,
        monkeypatch,
        {signed.authorization.authorization_id: "new"},
        {signed.authorization.authorization_id: document},
        signed_marker_by_authorization={signed.authorization.authorization_id: "old"},
    )
    with pytest.raises(IssueAgentExecutionError):
        issuer.prepare_authorization(services, signed)


def test_an_unavailable_knowledge_context_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    document = tii._authorization_document()
    signed = SignedIssueAgentAuthorization.from_json(document)
    services = _services(
        tmp_path,
        monkeypatch,
        {signed.authorization.authorization_id: None},
        {signed.authorization.authorization_id: document},
    )
    with pytest.raises(IssueAgentExecutionError):
        issuer.prepare_authorization(services, signed)


def test_configured_issuer_cannot_issue_grant_with_only_checkpoint_reference(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    document = tii._authorization_document()
    signed = SignedIssueAgentAuthorization.from_json(document)
    services = _services(
        tmp_path,
        monkeypatch,
        {signed.authorization.authorization_id: "new"},
        {signed.authorization.authorization_id: document},
    )
    registry = tmp_path / "must-not-be-created.json"
    monkeypatch.setenv("HUNTER_WORKSPACE_REGISTRY_PATH", str(registry))
    monkeypatch.setenv("HUNTER_WORKSPACE_AUTHORITY_KEY_HEX", "11" * 32)
    monkeypatch.setenv("HUNTER_WORKSPACE_CHECKPOINT", "unverified-reference")
    monkeypatch.setenv("HUNTER_WORKSPACE_LEASE_TOKEN", "test-token")
    monkeypatch.delenv("HUNTER_WORKSPACE_CHECKPOINT_PROOF", raising=False)

    with pytest.raises(issuer.WorkspaceAuthorityMismatch, match="initial checkpoint provenance missing"):
        issuer.prepare_authorization(services, signed)
    assert not registry.exists()


def test_initial_checkpoint_prepared_before_label_is_accepted_for_signed_scope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from hunter_issue_agent_trigger import implementation_scope_from_issue_body

    from hunter.automation import workspace_provisioning

    # Compile the approved policy with a placeholder before the GitHub label exists.
    pending = implementation_scope_from_issue_body(tii._event()["issue"]["body"], task_id="pre-event")
    scope = dataclasses.asdict(pending)
    del scope["task_id"]
    signed = SignedIssueAgentAuthorization.from_json(tii._authorization_document())
    assert signed.implementation_scope.task_id != pending.task_id
    document = signed.to_json()
    authorization = signed.authorization
    services = _services(
        tmp_path,
        monkeypatch,
        {authorization.authorization_id: "new"},
        {authorization.authorization_id: document},
    )
    now = services.configuration.clock.now()
    # Test key only. Production is pinned to the existing owner public root.
    from datetime import timedelta

    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    owner = Ed25519PrivateKey.generate()
    monkeypatch.setattr(workspace_provisioning, "load_workspace_owner_verifying_key", owner.public_key)

    def canonical(value):
        return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")

    body = {
        "version": 1,
        "repository": authorization.repository,
        "issue": authorization.issue_number,
        "base_sha": pending.base_sha,
        "head_sha": pending.base_sha,
        "task_scope_sha256": hashlib.sha256(canonical(scope)).hexdigest(),
        "issued_at": (now - timedelta(minutes=1)).isoformat(),
        "expires_at": (now + timedelta(minutes=5)).isoformat(),
    }
    encoded = b"hunter-workspace-initial-checkpoint-v1\x00" + canonical(body)
    reference = hashlib.sha256(encoded).hexdigest()
    import base64

    registry = tmp_path / "authorized.json"
    monkeypatch.setenv("HUNTER_WORKSPACE_REGISTRY_PATH", str(registry))
    monkeypatch.setenv("HUNTER_WORKSPACE_AUTHORITY_KEY_HEX", "11" * 32)
    monkeypatch.setenv("HUNTER_WORKSPACE_CHECKPOINT", reference)
    monkeypatch.setenv(
        "HUNTER_WORKSPACE_CHECKPOINT_PROOF",
        json.dumps({**body, "signature": base64.b64encode(owner.sign(encoded)).decode("ascii")}),
    )
    monkeypatch.setenv("HUNTER_WORKSPACE_LEASE_TOKEN", "test-token")
    monkeypatch.delenv("GITHUB_RUN_ID", raising=False)
    prepared = issuer.prepare_authorization(services, signed)
    assert prepared.authorization.authorization_id == authorization.authorization_id
    stored = issuer.WorkspaceRegistry(registry, authority_key=bytes.fromhex("11" * 32)).read()
    assert stored["grants"][str(authorization.issue_number)]["checkpoint"] == reference


def test_588_app_token_purposes_never_share_privileged_permissions():
    import hunter_issue_agent_issuer as issuer

    assert issuer.app_purpose_permissions("candidate-admission") == {"contents": "write", "pull_requests": "write"}
    assert issuer.app_purpose_permissions("readiness") == {"statuses": "write"}
    with pytest.raises(ValueError):
        issuer.app_purpose_permissions("caller-selected-admin")


def _app_oidc_fixture_588():
    import base64
    import json
    import time

    import hunter_issue_agent_issuer as issuer
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import padding, rsa

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)

    def encoded(value):
        return base64.urlsafe_b64encode(value).decode().rstrip("=")

    numbers = key.public_key().public_numbers()
    jwks = {
        "keys": [
            {
                "kty": "RSA",
                "kid": "fixture",
                "alg": "RS256",
                "n": encoded(numbers.n.to_bytes(256, "big")),
                "e": encoded(numbers.e.to_bytes(3, "big")),
            }
        ]
    }
    now = int(time.time())
    claims = {
        "iss": "https://token.actions.githubusercontent.com",
        "aud": issuer.APP_TOKEN_AUDIENCE,
        "repository": "fafa33/Project-Hunter",
        "repository_id": "123",
        "ref": "refs/heads/main",
        "workflow_ref": "fafa33/Project-Hunter/.github/workflows/hunter-candidate-admission.yml@refs/heads/main",
        "workflow_sha": "a" * 40,
        "runner_environment": "self-hosted",
        "run_id": "91",
        "run_attempt": "1",
        "iat": now,
        "nbf": now,
        "exp": now + 300,
        "jti": "fixture-oidc",
    }

    def signed(overrides=None, algorithm="RS256"):
        body = (
            encoded(json.dumps({"alg": algorithm, "kid": "fixture", "typ": "JWT"}).encode())
            + "."
            + encoded(json.dumps({**claims, **(overrides or {})}).encode())
        )
        return body + "." + encoded(key.sign(body.encode(), padding.PKCS1v15(), hashes.SHA256()))

    return jwks, claims, signed, now


@pytest.fixture
def app_oidc_588():
    return _app_oidc_fixture_588()


def test_588_existing_github_oidc_binds_exact_workflow_role(app_oidc_588):
    import hunter_issue_agent_issuer as issuer

    jwks, claims, signed, now = app_oidc_588
    actual = issuer.verify_app_caller(
        signed(), "candidate-admission", repository_id=123, control_sha="a" * 40, jwks=jwks, now=now
    )
    assert actual == claims


@pytest.mark.parametrize(
    "overrides",
    [
        {"aud": "foreign"},
        {"repository": "attacker/fork"},
        {"repository_id": "124"},
        {"ref": "refs/heads/candidate"},
        {"workflow_sha": "b" * 40},
        {"runner_environment": "github-hosted"},
        {"workflow_ref": "fafa33/Project-Hunter/.github/workflows/hunter-merge-readiness.yml@refs/heads/main"},
        {"exp": 1},
        {"run_attempt": "0"},
        {"run_id": "not-an-id"},
    ],
)
def test_588_oidc_substitution_refuses_before_app_mint(app_oidc_588, overrides):
    import hunter_issue_agent_issuer as issuer

    jwks, _, signed, now = app_oidc_588
    with pytest.raises(ValueError):
        issuer.verify_app_caller(
            signed(overrides), "candidate-admission", repository_id=123, control_sha="a" * 40, jwks=jwks, now=now
        )


def test_588_oidc_algorithm_and_invalid_signature_are_never_authority(app_oidc_588):
    import hunter_issue_agent_issuer as issuer

    jwks, _, signed, now = app_oidc_588
    for token in [signed(algorithm="none"), signed()[:-12] + "AAAAAAAAAAAA"]:
        with pytest.raises(ValueError):
            issuer.verify_app_caller(
                token, "candidate-admission", repository_id=123, control_sha="a" * 40, jwks=jwks, now=now
            )
