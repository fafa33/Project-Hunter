"""Regression for the live ``authorize`` failure (runs 37660344935 / 37660702621, Issue #574).

``cmd_authorize_prepare`` handed ``authorize.prepare`` ``document.encode()`` although ``document`` is already bytes on
both inputs, so every real authorization died with ``AttributeError: 'bytes' object has no attribute 'encode'`` before
any Source Handling, SPM or DPM work. The entry-point tests only exercised argv, so the body never ran. These tests run
the real body for both authorization sources and stop only at the heavy ``authorize.prepare`` composition, replacing it
with a recorder that applies the real first step of that function: parsing the document it was given.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import hunter_issue_agent_lifecycle as lifecycle
import hunter_issue_agent_trigger as trigger
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from issue_agent_wire import issue_body_with_scope

from hunter.automation import issue_agent_remediation as remediation
from hunter.automation.issue_agent_execution import SignedIssueAgentAuthorization

REPOSITORY, OWNER = "fafa33/Project-Hunter", "fafa33"
ISSUER_KEY_HEX = "11" * 32
ISSUER_KEY = Ed25519PrivateKey.from_private_bytes(bytes.fromhex(ISSUER_KEY_HEX))
UPDATED_AT = "2026-10-08T07:00:00Z"
ISSUE = 389


class _Prepared:
    authorization_id = "hunter-issue-agent-authorization:" + "a" * 64
    issue_number = ISSUE

    def to_json(self) -> str:
        return '{"recorded":"prepared"}'


def _issue() -> dict[str, Any]:
    return {
        "number": ISSUE,
        "html_url": f"https://github.com/{REPOSITORY}/issues/{ISSUE}",
        "title": "Create the canary",
        "body": issue_body_with_scope("Create docs/ISSUE_AGENT_CANARY.md."),
        "state": "open",
        "updated_at": UPDATED_AT,
        "labels": [{"name": trigger.DEFAULT_LABEL}],
    }


def _label_event() -> dict[str, Any]:
    return {
        "action": "labeled",
        "repository": {"full_name": REPOSITORY},
        "sender": {"login": OWNER},
        "label": {"name": trigger.DEFAULT_LABEL},
        "issue": _issue(),
    }


def _remediation_document() -> bytes:
    group = remediation.remediation_group(
        parent_authorization_id="hunter-issue-agent-authorization:" + "b" * 64,
        issue_number=ISSUE,
        pull_request_number=600,
        bound_head_sha="c" * 40,
        attempt=1,
        findings=[
            {"finding_id": "f" * 64, "path": "docs/ISSUE_AGENT_CANARY.md", "claim": "the canary must say canary."}
        ],
    )
    authorization = remediation.remediation_authorization(
        _issue(), repository=REPOSITORY, owner_login=OWNER, remediation=group
    )
    parent_scope = {
        "task_id": "hunter-issue-agent-authorization:" + "b" * 64,
        "branch_pattern": "issue-*",
        "base_ref": "main",
        "base_sha": "a" * 40,
        "allowed_paths": ["src/", "scripts/", "tests/", "docs/"],
        "prohibited_paths": [],
    }
    scope = remediation.remediation_scope(authorization, parent_scope)
    return remediation.sign_remediation(authorization, scope, signing_key=ISSUER_KEY).to_json().encode()


class _Harness:
    """Real ``cmd_authorize_prepare`` with only the network, ledger and heavy composition replaced."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        self.received: list[object] = []
        self.parsed: list[SignedIssueAgentAuthorization] = []
        self.anchored: list[int] = []
        self.tmp = tmp_path
        monkeypatch.setenv(trigger.SIGNING_KEY_ENV, ISSUER_KEY_HEX)
        monkeypatch.setattr(lifecycle.fallback_policy, "hosted_issue_primary_is_permitted", lambda: True)
        monkeypatch.setenv("HUNTER_WORKSPACE_CHECKPOINT", "test-checkpoint-575")
        monkeypatch.setattr(lifecycle, "_run_context", lambda: (100, 1, "c" * 40))
        monkeypatch.setattr(lifecycle, "_export_public_trust", lambda _configuration: None)
        monkeypatch.setattr(lifecycle, "_github", lambda _configuration, **_kw: object())
        monkeypatch.setattr(lifecycle, "_require_anchors", lambda _c, _g, issue: self.anchored.append(issue))
        monkeypatch.setattr(lifecycle, "_authorize_dependencies", lambda _c, _g, **_kw: object())
        monkeypatch.setattr(lifecycle, "_store", lambda _c, **_kw: object())
        monkeypatch.setattr(lifecycle.authorize, "prepare", self._prepare)
        self.configuration = SimpleNamespace(repository=REPOSITORY, owner_login=OWNER)

    def _prepare(self, document: object, **_kw: object) -> tuple[_Prepared, bytes]:
        self.received.append(document)
        # The real first step of authorize.prepare; it accepts bytes and would raise on any other shape.
        self.parsed.append(SignedIssueAgentAuthorization.from_json(document))  # type: ignore[arg-type]
        return _Prepared(), b"sealed-handoff"

    def run(self, **source: str | None) -> Path:
        out = self.tmp / "out"
        arguments = argparse.Namespace(**{"event": None, "document": None, "out_dir": str(out), **source})
        assert lifecycle.cmd_authorize_prepare(self.configuration, arguments) == 0  # type: ignore[arg-type]
        return out


@pytest.fixture
def harness(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> _Harness:
    return _Harness(monkeypatch, tmp_path)


def _assert_outputs(out: Path) -> None:
    assert (out / "handoff.sealed").read_bytes() == b"sealed-handoff"
    assert json.loads((out / "prepared.json").read_text()) == {"recorded": "prepared"}
    assert (out / "recorded_at").read_text()


def test_label_event_reaches_prepare_as_bytes_and_writes_its_outputs(harness: _Harness, tmp_path: Path) -> None:
    event = tmp_path / "event.json"
    event.write_text(json.dumps(_label_event()))

    out = harness.run(event=str(event))

    (received,) = harness.received
    assert isinstance(received, bytes)  # the defect: this was str.encode() on bytes, an AttributeError
    (signed,) = harness.parsed
    assert signed.authorization.issue_number == ISSUE
    assert signed.authorization.repository == REPOSITORY
    assert harness.anchored == [ISSUE]
    _assert_outputs(out)


def test_remediation_document_reaches_prepare_byte_for_byte_and_is_never_re_minted(
    harness: _Harness, tmp_path: Path
) -> None:
    document = _remediation_document()
    path = tmp_path / "remediation.json"
    path.write_bytes(document)

    out = harness.run(document=str(path))

    (received,) = harness.received
    assert received == document  # the K_AUTH-signed bytes the reconcile job minted, unchanged
    (signed,) = harness.parsed
    assert signed.authorization.issue_number == ISSUE
    assert harness.anchored == [ISSUE]
    _assert_outputs(out)


@pytest.mark.parametrize("source", ["event", "document"])
def test_retired_executor_refuses_dispatch_before_sealing_or_durable_write(
    harness: _Harness, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str
) -> None:
    monkeypatch.setattr(lifecycle.fallback_policy, "hosted_issue_primary_is_permitted", lambda: False)
    path = tmp_path / "source.json"
    path.write_bytes(json.dumps(_label_event()).encode() if source == "event" else _remediation_document())
    monkeypatch.setattr(trigger, "sign_authorization", lambda *a, **k: pytest.fail("retired executor signed"))
    out = tmp_path / "refused"
    args = argparse.Namespace(event=None, document=None, out_dir=str(out))
    setattr(args, source, str(path))
    with pytest.raises(lifecycle.LifecycleRefused, match="EXECUTOR_RETIRED"):
        lifecycle.cmd_authorize_prepare(harness.configuration, args)  # type: ignore[arg-type]
    assert not out.exists() and not harness.received and not harness.anchored


def test_exactly_one_authorization_source_is_required(harness: _Harness, tmp_path: Path) -> None:
    both = tmp_path / "x.json"
    both.write_text("{}")
    for source in ({}, {"event": str(both), "document": str(both)}):
        arguments = argparse.Namespace(**{"event": None, "document": None, "out_dir": str(tmp_path / "o"), **source})
        with pytest.raises(lifecycle.LifecycleRefused):
            lifecycle.cmd_authorize_prepare(harness.configuration, arguments)  # type: ignore[arg-type]
    assert harness.received == []


def test_532_lifecycle_authorizer_accepts_only_current_owner_signed_runtime_evidence(monkeypatch):
    from dataclasses import replace
    from datetime import UTC, datetime, timedelta

    from hunter.automation import issue_agent_control as control
    from hunter.automation import issue_agent_state as state
    from hunter.evidence_intelligence.smart_prompt_routing import VerifiedRuntimeCapacity, runtime_invocation_digest

    root = Path(__file__).resolve().parents[1]
    configuration = replace(
        control.load_configuration(root), authorization_verifying_key=ISSUER_KEY.public_key().public_bytes_raw().hex()
    )
    now = datetime.now(UTC)
    argv = ("test-runtime", "--model", "exact-model")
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
        invocation_sha256=runtime_invocation_digest(argv),
        observed_at=(now - timedelta(minutes=2)).isoformat(),
        valid_until=(now + timedelta(minutes=2)).isoformat(),
    )
    claims = {
        "schema_version": "hunter-issue-agent-runtime-capacity-v1",
        "repository": configuration.repository,
        "repository_id": configuration.repository_id,
        "capacity": capacity.document(),
    }
    envelope = {
        **claims,
        "issuer_signature": ISSUER_KEY.sign(
            b"hunter-issue-agent-runtime-capacity-v1:" + state.canonical_json(claims)
        ).hex(),
    }
    monkeypatch.setenv(lifecycle.RUNTIME_CAPACITY_EVIDENCE_ENV, state.canonical_json(envelope).decode())
    monkeypatch.setenv("HUNTER_ISSUE_AGENT_AUTHORIZATION_VERIFYING_KEY", configuration.authorization_verifying_key)
    monkeypatch.setenv("HUNTER_PROMPT_AUTOMATION_VERIFYING_KEY", configuration.prompt_verifying_key)
    monkeypatch.setenv(lifecycle.STATE_SIGNING_KEY_ENV, "ff" * 32)
    monkeypatch.setattr(lifecycle, "_run_context", lambda: (100, 1, "c" * 40))
    monkeypatch.setattr(lifecycle, "_knowledge_overlay", lambda *_: [])
    github = control.GitHubRest(
        configuration.repository, "fixture-reader", opener=lambda *_a, **_k: pytest.fail("unexpected API")
    )
    deps = lifecycle._authorize_dependencies(configuration, github, repository_checkout=root)
    assert deps.runtime_capacity == capacity
    assert lifecycle._runtime_capacity_evidence(configuration, argv=argv) == capacity
    with pytest.raises(lifecycle.LifecycleRefused):
        lifecycle._runtime_capacity_evidence(configuration, argv=argv[:-1] + ("substitute",))
    monkeypatch.setenv(
        lifecycle.RUNTIME_CAPACITY_EVIDENCE_ENV,
        state.canonical_json({**envelope, "capacity": {**capacity.document(), "overhead_tokens": 1}}).decode(),
    )
    with pytest.raises(lifecycle.LifecycleRefused):
        lifecycle._runtime_capacity_evidence(configuration)
    # Contract-only fixture: this is not a real provider qualification.
    native = replace(
        capacity,
        tokenizer_identity=None,
        context_tokens=None,
        effective_context_tokens=None,
        overhead_tokens=None,
        response_tokens=None,
        tokens_per_utf8_byte_upper_bound=None,
        native_admission_identity="trusted-native-pre-dispatch@fixture",
        native_prompt_bytes=65_000,
        native_response_reserve_bytes=20_000,
    )
    native_claims = {
        **claims,
        "schema_version": "hunter-issue-agent-runtime-capacity-v2",
        "capacity": native.document(),
    }
    native_envelope = {
        **native_claims,
        "issuer_signature": ISSUER_KEY.sign(
            b"hunter-issue-agent-runtime-capacity-v2:" + state.canonical_json(native_claims)
        ).hex(),
    }
    monkeypatch.setenv(lifecycle.RUNTIME_CAPACITY_EVIDENCE_ENV, state.canonical_json(native_envelope).decode())
    assert lifecycle._runtime_capacity_evidence(configuration, argv=argv) == native
    with pytest.raises(lifecycle.LifecycleRefused):
        lifecycle._runtime_capacity_evidence(configuration, argv=argv[:-1] + ("substitute",))
    # Neither a legacy domain nor a tampered signed bound is an authorization.
    legacy_native = {**native_claims, "schema_version": "hunter-issue-agent-runtime-capacity-v1"}
    monkeypatch.setenv(
        lifecycle.RUNTIME_CAPACITY_EVIDENCE_ENV,
        state.canonical_json(
            {
                **legacy_native,
                "issuer_signature": ISSUER_KEY.sign(
                    b"hunter-issue-agent-runtime-capacity-v1:" + state.canonical_json(legacy_native)
                ).hex(),
            }
        ).decode(),
    )
    with pytest.raises(lifecycle.LifecycleRefused):
        lifecycle._runtime_capacity_evidence(configuration, argv=argv)
    monkeypatch.setenv(
        lifecycle.RUNTIME_CAPACITY_EVIDENCE_ENV,
        state.canonical_json(
            {**native_envelope, "capacity": {**native.document(), "native_prompt_bytes": 100_000}}
        ).decode(),
    )
    with pytest.raises(lifecycle.LifecycleRefused):
        lifecycle._runtime_capacity_evidence(configuration, argv=argv)
    monkeypatch.delenv(lifecycle.RUNTIME_CAPACITY_EVIDENCE_ENV)
    assert lifecycle._runtime_capacity_evidence(configuration) is None
