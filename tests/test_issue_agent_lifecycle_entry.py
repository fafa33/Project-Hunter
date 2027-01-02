"""S5 inert state: every lifecycle job refuses ``MISSING_CONFIGURATION`` before any secret, ledger or network."""

from __future__ import annotations

import json
import subprocess
import urllib.request
from pathlib import Path
from typing import Any

import hunter_issue_agent_lifecycle as lifecycle
import pytest

ROOT = Path(__file__).resolve().parents[1]


def _pr737_replay_fixture():
    from types import SimpleNamespace

    config = SimpleNamespace(repository="fafa33/Project-Hunter", repository_id=1292945327)
    pull = {
        "number": 737,
        "state": "closed",
        "merged_at": "2026-11-12T18:29:55Z",
        "merge_commit_sha": "08f565fd14e9ded796a63c9fc45dce6f8997aeff",
        "head": {"sha": "2bb2bda4e183c89b139b85c349d8a3679a70b4ec", "repo": {"id": 1292945327}},
        "base": {"sha": "080fd56b2653a5ce209d372aad7da1c061794b34", "repo": {"id": 1292945327}},
    }
    paths = {
        4553826778: ".github/workflows/hunter-issue-agent-knowledge.yml",
        4553826901: "scripts/hunter_collect_learning_observations.py",
        4553826979: "scripts/hunter_issue_agent_lifecycle.py",
        4553827043: "scripts/hunter_merge_readiness_v2.py",
        4553827094: "scripts/hunter_merge_readiness_v2.py",
        4553827147: "scripts/hunter_merge_readiness_v2.py",
        4553827202: "src/hunter/automation/issue_agent_knowledge.py",
        4553827261: "src/hunter/automation/issue_agent_knowledge.py",
    }
    observations = [
        {
            "event_id": f"review-comment-{identity}",
            "source": "github-review",
            "source_pr": 737,
            "reviewed_head_sha": "2bb2bda4e183c89b139b85c349d8a3679a70b4ec",
            "reviewed_base_sha": "080fd56b2653a5ce209d372aad7da1c061794b34",
            "source_event_head_sha": "a16037419c0d067319c8edbb4f5ebfcbf3c4ae42",
            "reviewer": "Copilot",
            "path": path,
        }
        for identity, path in paths.items()
    ]
    return config, pull, observations


def test_pr737_replay_selects_only_the_eight_authenticated_inline_findings():
    config, pull, observations = _pr737_replay_fixture()
    # A review summary is not a ninth finding and must never enter the replay batch.
    summary = {"event_id": "review-5878890776", "source": "github-review"}
    selected = lifecycle._pr737_replay_scope(config, pull, [*observations, summary])
    assert [item["event_id"] for item in selected] == [item["event_id"] for item in observations]


@pytest.mark.parametrize("change", ["repository", "fork", "head", "base", "merge", "open", "pr"])
def test_pr737_replay_refuses_a_different_repository_or_historical_identity(change):
    config, pull, observations = _pr737_replay_fixture()
    if change == "repository":
        config.repository_id = 1
    elif change == "fork":
        pull["head"]["repo"]["id"] = 1
    elif change in {"head", "base"}:
        pull[change]["sha"] = "f" * 40
    elif change == "merge":
        pull["merge_commit_sha"] = "f" * 40
    elif change == "pr":
        pull["number"] = 738
    else:
        pull["state"] = "open"
    with pytest.raises(lifecycle.LifecycleRefused, match="INVALID_SCOPE"):
        lifecycle._pr737_replay_scope(config, pull, observations)


@pytest.mark.parametrize(
    "change", ["missing", "duplicate", "extra", "provider", "path", "source_head", "pr", "head", "base"]
)
def test_pr737_replay_refuses_partial_duplicate_or_foreign_observations(change):
    config, pull, observations = _pr737_replay_fixture()
    if change == "missing":
        observations.pop()
    elif change == "duplicate":
        observations.append(dict(observations[0]))
    elif change == "extra":
        observations.append({**observations[0], "event_id": "review-comment-1"})
    else:
        field, value = {
            "provider": ("reviewer", "untrusted-substitute"),
            "path": ("path", "scripts/unrelated.py"),
            "source_head": ("source_event_head_sha", "f" * 40),
            "pr": ("source_pr", 738),
            "head": ("reviewed_head_sha", "f" * 40),
            "base": ("reviewed_base_sha", "f" * 40),
        }[change]
        observations[0][field] = value
    with pytest.raises(lifecycle.LifecycleRefused, match="INVALID_SCOPE"):
        lifecycle._pr737_replay_scope(config, pull, observations)


def test_pr737_replay_cannot_be_combined_with_an_arbitrary_pr():
    with pytest.raises(SystemExit):
        lifecycle._parser().parse_args(["knowledge-ingest", "--replay-pr737", "--pr", "738"])


@pytest.mark.parametrize("preflight_success", [True, False])
def test_pr737_replay_uses_existing_signed_ledger_and_never_invents_receipts(tmp_path, monkeypatch, preflight_success):
    from types import SimpleNamespace

    import hunter_collect_learning_observations as collector
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    from hunter.automation import issue_agent_control as control
    from hunter.automation import issue_agent_knowledge as knowledge
    from hunter.automation import issue_agent_state as state

    config, pull, observations = _pr737_replay_fixture()
    output = tmp_path / "github-output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    key = Ed25519PrivateKey.generate()
    config.trust = state.TrustRoots({state.public_key_id(key.public_key()): key.public_key()}, 1292945327)
    for item in observations:
        item.update(
            provider="github-review", message="Verified historical finding, not completed proof", obligation=True
        )
    run = {
        "id": 43276347921,
        "run_attempt": 1,
        "head_sha": pull["head"]["sha"],
        "event": "push",
        "head_branch": "feat/527-finding-knowledge-receipt-lifecycle",
        "repository": {"id": 1292945327},
        "head_repository": {"id": 1292945327},
        "status": "completed",
        "conclusion": "success" if preflight_success else "failure",
    }

    def get(path):
        if path == "/repos/fafa33/Project-Hunter/pulls/737":
            return control.Read("ok", pull)
        if "/actions/workflows/hunter-pre-pr-preflight.yml/runs?" in path:
            return control.Read("ok", {"workflow_runs": [run]})
        raise AssertionError(f"unexpected GitHub read {path}")

    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--bare", "--quiet", str(remote)], check=True)
    store = state.GitLedgerStore(str(remote), workdir=tmp_path / "reader")
    by = {
        "workflow_path": control.KNOWLEDGE_WORKFLOW,
        "job": "knowledge-ingest",
        "role": "knowledge-ingest",
        "run_id": 100,
        "run_attempt": 1,
        "head_sha": "c" * 40,
    }

    def provenance(_by, _record):
        return True

    monkeypatch.setattr(lifecycle, "_writer", lambda *_args: SimpleNamespace(recorded_by=lambda: by))
    monkeypatch.setattr(lifecycle, "_github", lambda _cfg: SimpleNamespace(get=get))
    monkeypatch.setattr(lifecycle, "_secret", lambda _name: "unit-test-token")
    monkeypatch.setattr(lifecycle, "_ed25519", lambda _name: key)
    monkeypatch.setattr(lifecycle, "_store", lambda *_args, **_kw: store)
    monkeypatch.setattr(control, "require_anchor", lambda *_args: None)
    monkeypatch.setattr(control, "run_provenance", lambda *_args: provenance)
    monkeypatch.setattr(collector, "_review_threads", lambda *_args: {1: True, 2: False})
    monkeypatch.setattr(collector, "collect", lambda *_args, **_kwargs: observations)
    published = []
    published_kwargs = []
    monkeypatch.setattr(
        lifecycle,
        "_publish_knowledge_receipt_check",
        lambda *args, **kwargs: (published.append(args), published_kwargs.append(kwargs)),
    )
    args = lifecycle._parser().parse_args(["knowledge-ingest", "--replay-pr737"])
    if not preflight_success:
        with pytest.raises(lifecycle.LifecycleRefused, match="MISSING_EVIDENCE"):
            lifecycle.cmd_knowledge_ingest(config, args)
        assert store.ref_head(knowledge.KNOWLEDGE_LEDGER_REF) is None
        assert published == []
        assert not output.exists() or "affected_pr_numbers" not in output.read_text()
        return
    assert lifecycle.cmd_knowledge_ingest(config, args) == 0
    # DFF-063: a bounded historical replay is not a readiness producer. The merged
    # PR must never wake merge readiness for a head that can no longer merge.
    assert not output.exists() or "affected_pr_numbers=737" not in output.read_text()
    first_head, view = knowledge.read(store, trust=config.trust, provenance=provenance)
    assert len(view.findings) == 8
    assert all(finding.receipt is None and finding.proven is None for finding in view.findings.values())
    assert published[-1][5] == "failure"  # eight genuine obligations remain unsatisfied
    # ADR 0039 L11 hardening (Copilot F1/F3, PR #737; Issue #586): cmd_knowledge_ingest fetches the
    # live review-thread snapshot once and binds the published verdict to its fingerprint.
    assert published_kwargs[-1]["obligation_fingerprint"] == knowledge.review_thread_fingerprint({1: True, 2: False})
    assert lifecycle.cmd_knowledge_ingest(config, args) == 0
    second_head, repeated = knowledge.read(store, trust=config.trust, provenance=provenance)
    assert second_head == first_head and len(repeated.findings) == 8


def _stub_knowledge_ingest_inputs(monkeypatch: pytest.MonkeyPatch) -> None:
    import hunter_collect_learning_observations as collector
    import hunter_collect_sonar_observations as sonar_collector

    from hunter.automation import issue_agent_control as control
    from hunter.automation import issue_agent_knowledge as knowledge

    monkeypatch.setattr(lifecycle, "_store", lambda *_args, **_kwargs: object())
    monkeypatch.setattr(control, "require_anchor", lambda *_args: None)
    monkeypatch.setattr(control, "run_provenance", lambda *_args: lambda *_a: True)
    monkeypatch.setattr(collector, "_trusted_reviewer_logins", lambda: frozenset())
    monkeypatch.setattr(collector, "_review_threads", lambda *_args: {})
    monkeypatch.setattr(collector, "collect", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(sonar_collector, "collect", lambda *_args: [])
    monkeypatch.setattr(knowledge, "read", lambda *_args, **_kwargs: ("a" * 40, None))
    monkeypatch.setattr(knowledge, "ingestion_writes", lambda *_args, **_kwargs: ([], []))
    monkeypatch.setattr(knowledge, "receipt_writes", lambda *_args, **_kwargs: ([], []))
    monkeypatch.setattr(knowledge, "proven_receipts_for_head", lambda *_args, **_kwargs: [])


@pytest.mark.parametrize(
    ("argv", "state", "published", "expected"),
    [
        (["knowledge-ingest"], "open", True, "affected_pr_numbers=561"),
        (["knowledge-ingest"], "open", None, "affected_pr_numbers="),
        (["knowledge-ingest"], "open", False, "affected_pr_numbers="),
        (["knowledge-ingest", "--pr", "561"], "closed", True, "affected_pr_numbers="),
        (["knowledge-ingest", "--pr", "561", "--expected-head", "a" * 40], "open", True, "affected_pr_numbers=561"),
        (["knowledge-ingest", "--pr", "561", "--expected-head", "c" * 40], "open", True, "affected_pr_numbers="),
        (["knowledge-ingest", "--pr", "561", "--expected-head", "a" * 40], "closed", True, "affected_pr_numbers="),
    ],
)
def test_knowledge_ingest_reports_only_open_prs_whose_receipt_was_transported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, argv, state, published, expected
) -> None:
    """Issue #794 / DFF-063: the producer output is exactly the readiness-relevant identities."""
    from types import SimpleNamespace

    from hunter.automation import issue_agent_control as control
    from hunter.automation import issue_agent_knowledge as knowledge

    pull = {
        "number": 561,
        "state": state,
        "merged_at": "2026-12-01T00:00:00Z" if state == "closed" else None,
        "head": {"sha": "a" * 40},
        "base": {"sha": "b" * 40, "ref": "main", "repo": {"full_name": "fafa33/Project-Hunter"}},
    }

    paths = []
    writes = []

    def get(path: str):
        paths.append(path)
        if path.endswith("/pulls?state=open&per_page=100"):
            return control.Read("ok", [{"number": 561}])
        if path.endswith("/pulls/561"):
            return control.Read("ok", pull)
        raise AssertionError(f"unexpected GitHub read {path}")

    output = tmp_path / "github-output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.setattr(lifecycle, "_writer", lambda *_args: SimpleNamespace(recorded_by=lambda: {}))
    monkeypatch.setattr(lifecycle, "_github", lambda _cfg: SimpleNamespace(get=get))
    monkeypatch.setattr(lifecycle, "_secret", lambda _name: "unit-test-token")
    monkeypatch.setattr(lifecycle, "_ed25519", lambda _name: None)
    _stub_knowledge_ingest_inputs(monkeypatch)
    monkeypatch.setattr(knowledge, "append", lambda *_args, **_kwargs: ("a" * 40, None, 0))
    monkeypatch.setattr(knowledge, "receipt_verdict", lambda *_args, **_kwargs: ("success", "verified"))
    monkeypatch.setattr(knowledge, "review_thread_fingerprint", lambda *_args: "f" * 64)

    def publish(*_args, **_kwargs):
        writes.append(True)
        if published is None:
            raise RuntimeError("transport unavailable")
        return published

    monkeypatch.setattr(lifecycle, "_publish_knowledge_receipt_check", publish)
    args = lifecycle._parser().parse_args(argv)
    config = SimpleNamespace(repository="fafa33/Project-Hunter", repository_id=1, trust=None)
    assert lifecycle.cmd_knowledge_ingest(config, args) == 0
    lines = output.read_text(encoding="utf-8").splitlines()
    assert expected in lines
    if "--expected-head" in argv:
        assert paths == ["/repos/fafa33/Project-Hunter/pulls/561"]
        assert bool(writes) is (expected == "affected_pr_numbers=561")


@pytest.mark.parametrize(
    "case",
    [
        "valid",
        "foreign",
        "bad-base",
        "before-append",
        "after-append",
        "verdict-failed",
        "transport-failed",
        "no-target",
        "unknown-initial",
        "unknown-before",
        "unknown-after",
        "legacy-failure",
        "retained-success",
        "write-confirmed",
        "write-unconfirmed",
        "write-wrong-head",
        "patch-confirmed",
        "patch-wrong-id",
    ],
)
def test_bootstrap_exact_receipt_target_fails_closed_without_other_prs(tmp_path, monkeypatch, case):
    import copy
    from datetime import UTC, datetime
    from types import SimpleNamespace

    import hunter_collect_learning_observations as collector

    from hunter.automation import issue_agent_control as control
    from hunter.automation import issue_agent_knowledge as knowledge

    repo = {"id": 1292945327, "full_name": "fafa33/Project-Hunter"}
    head, base = "a" * 40, "b" * 40
    original = {
        "number": 863,
        "state": "open",
        "head": {"sha": head, "repo": repo},
        "base": {"sha": base, "ref": "main", "repo": repo},
    }
    paths, appends, publications = [], [], []

    def get(path):
        assert path == "/repos/fafa33/Project-Hunter/pulls/863", path
        paths.append(path)
        unavailable = {"unknown-initial": 1, "unknown-before": 2, "unknown-after": 3}
        if unavailable.get(case) == len(paths):
            return control.Read("unknown", diagnostic="fixture unavailable")
        pull = copy.deepcopy(original)
        if case == "foreign":
            pull["head"]["repo"]["id"] = 2
        if case == "bad-base" or (case == "before-append" and len(paths) == 2):
            pull["base"]["sha"] = "c" * 40
        if case == "after-append" and len(paths) == 3:
            pull["head"]["sha"] = "d" * 40
        return control.Read("ok", pull)

    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "github-output"))
    monkeypatch.setattr(lifecycle, "_writer", lambda *_args: SimpleNamespace(recorded_by=lambda: {}))
    monkeypatch.setattr(lifecycle, "_github", lambda *_args: SimpleNamespace(get=get))
    monkeypatch.setattr(lifecycle, "_secret", lambda *_args: "fixture")
    monkeypatch.setattr(lifecycle, "_ed25519", lambda *_args: None)
    _stub_knowledge_ingest_inputs(monkeypatch)
    monkeypatch.setattr(knowledge, "append", lambda *_args, **_kwargs: (appends.append(True) or "a" * 40, None, 0))
    monkeypatch.setattr(
        knowledge,
        "receipt_verdict",
        lambda *_args, **_kwargs: (
            ("failure", "missing receipt") if case == "verdict-failed" else ("success", "verified")
        ),
    )
    monkeypatch.setattr(knowledge, "review_thread_fingerprint", lambda *_args: "f" * 64)

    def publish(*_args, **_kwargs):
        publications.append(True)
        if case == "transport-failed":
            raise RuntimeError("unavailable check transport")
        return True

    real_transport = case in {"legacy-failure", "retained-success"} or case.startswith(("write-", "patch-"))
    existing_check = case in {"legacy-failure", "retained-success"} or case.startswith("patch-")
    request_methods = []
    check = {
        "id": 42,
        "name": "Hunter Knowledge Receipt / PR #863",
        "external_id": f"knowledge-receipt:v1:863:{head}",
        "head_sha": head,
        "app": {"slug": "github-actions"},
        "status": "completed",
        "conclusion": "failure" if case == "legacy-failure" else "success",
        "completed_at": datetime.now(UTC).isoformat(),
        "output": {
            "summary": (
                "Sonar material findings unresolved: 1"
                if case == "legacy-failure"
                else "verified [rt:" + "f" * 64 + "]"
            )
        },
    }

    if case.startswith("patch-"):
        check["output"]["summary"] = "stale snapshot"

    def request_json(_repo, _token, method, _path, body=None):
        request_methods.append(method)
        if method == "GET":
            return {"check_runs": [check] if existing_check else []}
        assert method == ("PATCH" if case.startswith("patch-") else "POST")
        if case == "write-unconfirmed":
            return {}
        result = {**body, "id": 42, "app": {"slug": "github-actions"}}
        if case == "write-wrong-head":
            result["head_sha"] = "z" * 40
        if case == "patch-wrong-id":
            result["id"] = 43
        return result

    if real_transport:
        monkeypatch.setattr(collector.governance, "request_json", request_json)
    else:
        monkeypatch.setattr(lifecycle, "_publish_knowledge_receipt_check", publish)
    cfg = SimpleNamespace(repository=repo["full_name"], repository_id=repo["id"], trust=None)
    argv = ["knowledge-ingest", "--expected-head", head, "--expected-base", base]
    if case != "no-target":
        argv += ["--pr", "863"]
    monkeypatch.setattr(control, "trusted_execution_checkout", lambda *_args: ROOT)
    monkeypatch.setattr(control, "load_configuration", lambda *_args: cfg)
    expected_success = case in {"valid", "retained-success", "write-confirmed", "patch-confirmed"}
    assert lifecycle.main(argv) == (0 if expected_success else lifecycle.EXIT_REFUSED)
    assert appends == (
        [True]
        if case
        in {
            "valid",
            "after-append",
            "verdict-failed",
            "transport-failed",
            "unknown-after",
            "legacy-failure",
            "retained-success",
            "write-confirmed",
            "write-unconfirmed",
            "write-wrong-head",
            "patch-confirmed",
            "patch-wrong-id",
        }
        else []
    )
    if real_transport:
        assert request_methods == (
            ["GET"]
            if case in {"legacy-failure", "retained-success"}
            else ["GET", "PATCH" if case.startswith("patch-") else "POST"]
        )
    else:
        assert publications == ([True] if case in {"valid", "verdict-failed", "transport-failed"} else [])
    if case == "no-target":
        assert not paths
    if expected_success:
        assert len(paths) == 3
    output = tmp_path / "github-output"
    if expected_success and case != "retained-success":
        assert "affected_pr_numbers=863" in output.read_text()
    else:
        assert not output.exists() or "affected_pr_numbers=863" not in output.read_text()


AUTH = "hunter-issue-agent-authorization:" + "a" * 64
COMMANDS = {
    "check-executor-retirement": ["--hosted-primary"],
    "source-handling-bootstrap": [],
    "authorize-prepare": ["--event", "event.json", "--out-dir", "out"],
    "remediate": ["--issue", "1"],
    "resolve-finding": ["--issue", "1"],
    "authorize-commit": ["--out-dir", "out", "--artifact-id", "1"],
    "step": ["--role", "reconcile"],
    "resume-bind": ["--issue", "1", "--authorization-id", AUTH, "--stage", "validation", "--nonce", "f" * 64],
    "bound": ["--issue", "1", "--authorization-id", AUTH],
    "execute": [
        "--issue", "1", "--authorization-id", AUTH, "--handoff", "h", "--out", "o", "--workroot", "w",
        "--model-key-name", "GROQ_API_KEY", "--model-argv", "opencode", "run",
    ],  # fmt: skip
    "fallback-decision": ["--event", "event.json"],
    "execute-fallback": ["--issue", "1", "--authorization-id", AUTH, "--handoff", "h", "--out", "o", "--model", "m"],
    "validate": ["--issue", "1", "--authorization-id", AUTH, "--result", "r", "--trusted-repo", ".", "--out", "o"],
    "publish": [
        "--issue", "1", "--authorization-id", AUTH, "--result", "r", "--trusted-repo", ".", "--out", "o",
        "--workroot", "w",
    ],  # fmt: skip
    "candidate-gate": ["--branch", "issue-1-" + "a" * 16, "--head-sha", "b" * 40],
    "knowledge-ingest": ["--pr", "561"],
    "verified-e2e-outcome": ["--issue", "577", "--pr", "703"],
    "historical-coverage": ["--pr", "579"],
    "historical-assess": ["--pr", "579"],
    "knowledge-context-check": ["--path", "scripts/x.py", "--base-sha", "a" * 40],
}
SECRETS = {
    "GITHUB_TOKEN": "ghs_runner_token_value",
    "HUNTER_ISSUE_AGENT_STATE_SIGNING_KEY": "11" * 32,
    "HUNTER_ISSUE_AGENT_AUTHORIZATION_SIGNING_KEY": "22" * 32,
    "HUNTER_ISSUE_AGENT_HANDOFF_KEY": "33" * 32,
    "HUNTER_ISSUE_AGENT_RESULT_KEY": "44" * 32,
    "HUNTER_ISSUE_AGENT_EXECUTOR_MODEL_API_KEY": "gsk_model_key_value",
    "HUNTER_ISSUE_AGENT_PUBLISHER_PUSH_TOKEN": "github_pat_push_value",
    "HUNTER_ISSUE_AGENT_PUBLISHER_SIGNING_KEY": "-----BEGIN OPENSSH PRIVATE KEY-----",
    "GITHUB_RUN_ID": "100",
    "GITHUB_RUN_ATTEMPT": "1",
    "GITHUB_SHA": "c" * 40,
}


def test_every_subcommand_has_a_refusal_case() -> None:
    parser = lifecycle._parser()
    choices = next(a for a in parser._actions if a.dest == "command").choices
    assert set(choices) == set(COMMANDS)


@pytest.mark.parametrize("command", sorted(COMMANDS))
def test_an_unprovisioned_repository_still_refuses_before_any_secret_network_or_subprocess(
    command: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    checkout = tmp_path / "checkout"
    config = checkout / "config"
    config.mkdir(parents=True)
    (config / "issue_agent_trust_roots.json").write_text(
        json.dumps({"provisioned": False, "schema_version": "hunter-issue-agent-trust-roots-v1"}),
        encoding="utf-8",
    )
    for name, value in SECRETS.items():
        monkeypatch.setenv(name, value)

    def forbidden(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("no secret, network or subprocess may happen before the trust roots load")

    monkeypatch.setattr(urllib.request, "urlopen", forbidden)
    monkeypatch.setattr(urllib.request.OpenerDirector, "open", forbidden)
    monkeypatch.setattr(subprocess, "run", forbidden)
    monkeypatch.setattr(lifecycle, "_secret", forbidden)
    monkeypatch.setattr(lifecycle, "__file__", str(checkout / "scripts" / "entrypoint.py"))
    assert lifecycle.main(["--checkout", str(checkout), command, *COMMANDS[command]]) == lifecycle.EXIT_REFUSED
    err = capsys.readouterr().err
    assert "MISSING_CONFIGURATION" in err
    for value in SECRETS.values():
        if len(value) > 8:
            assert value not in err


def test_the_pinned_s6_trust_roots_are_provisioned_and_complete() -> None:
    document = json.loads((ROOT / "config" / "issue_agent_trust_roots.json").read_text(encoding="utf-8"))
    assert document["schema_version"] == "hunter-issue-agent-trust-roots-v1"
    assert document["provisioned"] is True
    assert document["repository"] == "fafa33/Project-Hunter"
    assert document["repository_id"] == 1292945327
    assert document["owner_login"] == "fafa33"
    assert document["anchor"] == {
        "ruleset_id": 24526712,
        "updated_at": "2026-10-06T20:52:31.773Z",
    }
    assert len(document["state_keys"]) == 1
    assert len(document["authorization_verifying_key"]) == 64
    assert len(document["prompt_verifying_key"]) == 64
    assert len(document["handoff_recipient"]) == 64
    assert len(document["result_recipient"]) == 64
    assert (
        document["source_handling"]["genesis_rule_sha256"]
        == "41119071db0f5c2a2eacfe2848ab6696355195e1ac9c671ee33c4128793aa70a"
    )


def test_a_workflow_rerun_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GITHUB_RUN_ID", "100")
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "2")
    with pytest.raises(lifecycle.LifecycleRefused, match="RERUN_REFUSED"):
        lifecycle._run_context()


def test_secrets_are_never_accepted_from_argv() -> None:
    parser = lifecycle._parser()
    flags = {
        flag
        for action in parser._actions
        if action.dest == "command"
        for child in action.choices.values()
        for sub in child._actions
        for flag in sub.option_strings
    }
    # The only key-named flag carries the *name* of the provider's environment variable, never a value.
    assert {flag for flag in flags if any(word in flag for word in ("key", "token", "secret"))} == {"--model-key-name"}


# --- Issue #577: a signed terminal FAILED is visible on the run, never reported as task completion -------------


def test_a_terminal_failure_is_annotated_with_its_closed_code_only() -> None:
    from hunter.automation import issue_agent_state as state

    annotation = lifecycle.terminal_outcome_annotation(577, state.Decision("fail", code="EXECUTION_NOT_COMPLETED"))
    assert annotation is not None
    assert annotation.startswith("::error title=Issue agent FAILED::issue 577: FAILED EXECUTION_NOT_COMPLETED.")
    assert "\n" not in annotation and "%" not in annotation


@pytest.mark.parametrize("code", ["NOT_A_FAILURE_CODE", "EXECUTION_NOT_COMPLETED\n::warning::x", "", None])
def test_a_code_outside_the_failed_vocabulary_is_never_echoed(code: str | None) -> None:
    from hunter.automation import issue_agent_state as state

    annotation = lifecycle.terminal_outcome_annotation(577, state.Decision("fail", code=code))
    assert annotation is not None and "FAILED UNKNOWN." in annotation and "warning" not in annotation


@pytest.mark.parametrize(
    "decision",
    [("noop", None, None), ("transition", "RESULT_BOUND", None), ("transition", "COMPLETED", None)],
)
def test_non_terminal_decisions_carry_no_failure_annotation(decision: tuple[str, str | None, str | None]) -> None:
    from hunter.automation import issue_agent_state as state

    action, target, code = decision
    assert lifecycle.terminal_outcome_annotation(577, state.Decision(action, target_state=target, code=code)) is None


@pytest.mark.parametrize(
    "action,target,code,annotated,bound",
    [
        ("fail", None, "EXECUTION_NOT_COMPLETED", True, "false"),
        ("transition", "RESULT_BOUND", None, False, "true"),
    ],
)
def test_bind_step_annotates_a_terminal_failure_without_failing_the_job(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    action: str,
    target: str | None,
    code: str | None,
    annotated: bool,
    bound: str,
) -> None:
    from hunter.automation import issue_agent_control as control
    from hunter.automation import issue_agent_state as state

    outputs: dict[str, str] = {}
    monkeypatch.setattr(lifecycle, "_writer", lambda *_: object())
    monkeypatch.setattr(lifecycle, "_github", lambda *_: object())
    monkeypatch.setattr(lifecycle, "_store", lambda *_, **__: object())
    monkeypatch.setattr(lifecycle, "_ed25519", lambda *_: object())
    monkeypatch.setattr(lifecycle, "_output", lambda **values: outputs.update(values))
    monkeypatch.setattr(control, "step", lambda **_: state.Decision(action, target_state=target, code=code))
    arguments = lifecycle.argparse.Namespace(role="bind", issue=577, advisory="PROVIDER_UNAVAILABLE", job="bind")
    assert lifecycle.cmd_step(object(), arguments) == 0  # orchestration succeeded; the ledger holds the outcome
    printed = capsys.readouterr().out
    assert ("::error title=Issue agent FAILED::" in printed) is annotated
    assert outputs == {"result_bound": bound, "fallback_authorized": "false"}


# --- ADR 0039 L11 (Issue #527): the Knowledge Receipt status transport -------------------------------------


class _FakeGovernance:
    def __init__(self, combined: dict[str, Any], calls: list[tuple[str, str, dict | None]]) -> None:
        self._combined = combined
        self._calls = calls

    def request_json(self, _repository: str, _token: str, method: str, path: str, payload: dict | None = None) -> Any:
        self._calls.append((method, path, payload))
        return self._combined if method == "GET" else {"id": 1}


class _FakeCollector:
    def __init__(self, combined: dict[str, Any], calls: list[tuple[str, str, dict | None]]) -> None:
        self.governance = _FakeGovernance(combined, calls)


def test_knowledge_receipt_status_publish_is_idempotent_when_unchanged() -> None:
    """ADR 0039 L11: an unchanged verdict at this exact head is never republished."""
    calls: list[tuple[str, str, dict | None]] = []
    combined = {
        "statuses": [
            {"context": f"{lifecycle.KNOWLEDGE_RECEIPT_CONTEXT_PREFIX}737", "state": "success", "description": "ok"}
        ]
    }
    collector = _FakeCollector(combined, calls)
    lifecycle._publish_knowledge_receipt_status(
        collector, "fafa33/Project-Hunter", "token", "a" * 40, 737, "success", "ok"
    )
    assert calls == [("GET", "commits/" + "a" * 40 + "/status", None)]


def test_knowledge_receipt_status_publish_posts_on_a_changed_verdict() -> None:
    calls: list[tuple[str, str, dict | None]] = []
    combined = {"statuses": []}
    collector = _FakeCollector(combined, calls)
    lifecycle._publish_knowledge_receipt_status(
        collector, "fafa33/Project-Hunter", "token", "a" * 40, 737, "failure", "1 missing"
    )
    assert len(calls) == 2
    method, path, payload = calls[1]
    assert method == "POST"
    assert path == "statuses/" + "a" * 40
    assert payload == {
        "state": "failure",
        "context": f"{lifecycle.KNOWLEDGE_RECEIPT_CONTEXT_PREFIX}737",
        "description": "1 missing",
    }


def test_knowledge_receipt_status_publish_truncates_to_the_github_description_limit() -> None:
    calls: list[tuple[str, str, dict | None]] = []
    collector = _FakeCollector({"statuses": []}, calls)
    lifecycle._publish_knowledge_receipt_status(
        collector, "fafa33/Project-Hunter", "token", "a" * 40, 737, "failure", "x" * 200
    )
    _method, _path, payload = calls[1]
    assert payload is not None
    assert len(payload["description"]) == 140


def test_knowledge_receipt_status_publish_embeds_the_obligation_fingerprint() -> None:
    """ADR 0039 L11 hardening (Copilot F1/F3, PR #737; Issue #586): the verdict binds to the exact

    review-thread snapshot it was derived from, so a consumer can detect it has moved on.
    """
    calls: list[tuple[str, str, dict | None]] = []
    collector = _FakeCollector({"statuses": []}, calls)
    lifecycle._publish_knowledge_receipt_status(
        collector,
        "fafa33/Project-Hunter",
        "token",
        "a" * 40,
        737,
        "success",
        "no obligation",
        obligation_fingerprint="a" * 16,
    )
    _method, _path, payload = calls[1]
    assert payload is not None
    assert payload["description"] == f"no obligation [rt:{'a' * 16}]"


def test_knowledge_receipt_status_publish_truncates_leaving_room_for_the_fingerprint_suffix() -> None:
    calls: list[tuple[str, str, dict | None]] = []
    collector = _FakeCollector({"statuses": []}, calls)
    lifecycle._publish_knowledge_receipt_status(
        collector,
        "fafa33/Project-Hunter",
        "token",
        "a" * 40,
        737,
        "failure",
        "x" * 200,
        obligation_fingerprint="a" * 16,
    )
    _method, _path, payload = calls[1]
    assert payload is not None
    assert len(payload["description"]) == 140
    assert payload["description"].endswith(f"[rt:{'a' * 16}]")


def test_knowledge_receipt_status_publish_republishes_when_only_the_fingerprint_changed() -> None:
    """Unlike an unchanged human-readable verdict, a moved review-thread snapshot is never

    idempotent-skipped: the status (and its ``created_at``) must refresh so a consumer sees the
    new snapshot, even though the verdict text alone would have looked unchanged.
    """
    calls: list[tuple[str, str, dict | None]] = []
    combined = {
        "statuses": [
            {
                "context": f"{lifecycle.KNOWLEDGE_RECEIPT_CONTEXT_PREFIX}737",
                "state": "success",
                "description": f"no obligation [rt:{'a' * 16}]",
            }
        ]
    }
    collector = _FakeCollector(combined, calls)
    lifecycle._publish_knowledge_receipt_status(
        collector,
        "fafa33/Project-Hunter",
        "token",
        "a" * 40,
        737,
        "success",
        "no obligation",
        obligation_fingerprint="b" * 16,
    )
    assert len(calls) == 2  # a real post, not a skip, despite the identical human-readable text
    _method, _path, payload = calls[1]
    assert payload is not None
    assert payload["description"] == f"no obligation [rt:{'b' * 16}]"


def test_knowledge_receipt_status_publish_without_a_fingerprint_is_unchanged() -> None:
    """Backward compatibility: omitting ``obligation_fingerprint`` behaves exactly as before."""
    calls: list[tuple[str, str, dict | None]] = []
    collector = _FakeCollector({"statuses": []}, calls)
    lifecycle._publish_knowledge_receipt_status(
        collector, "fafa33/Project-Hunter", "token", "a" * 40, 737, "success", "no obligation"
    )
    _method, _path, payload = calls[1]
    assert payload is not None
    assert payload["description"] == "no obligation"


def test_knowledge_receipt_status_publish_is_bound_to_pr_identity_not_only_the_head() -> None:
    """Copilot F4 (PR #737): two PRs sharing one head SHA must never read or overwrite each

    other's verdict. An existing status for a *different* PR's context at the same SHA must
    never be treated as "unchanged" for this PR, and must never be overwritten by this publish.
    """
    calls: list[tuple[str, str, dict | None]] = []
    combined = {
        "statuses": [
            {"context": f"{lifecycle.KNOWLEDGE_RECEIPT_CONTEXT_PREFIX}100", "state": "success", "description": "ok"}
        ]
    }
    collector = _FakeCollector(combined, calls)
    lifecycle._publish_knowledge_receipt_status(
        collector, "fafa33/Project-Hunter", "token", "a" * 40, 200, "failure", "1 missing"
    )
    assert len(calls) == 2  # PR #200's context was absent, so this is a real post, not a skip
    _method, _path, payload = calls[1]
    assert payload is not None
    assert payload["context"] == f"{lifecycle.KNOWLEDGE_RECEIPT_CONTEXT_PREFIX}200"


def test_knowledge_receipt_republishes_unchanged_verdict_before_consumer_ttl_expires() -> None:
    """Issue #588: schedule reruns must refresh status, not strand readiness after 45m."""
    calls: list[tuple[str, str, dict | None]] = []
    combined = {
        "statuses": [
            {
                "context": f"{lifecycle.KNOWLEDGE_RECEIPT_CONTEXT_PREFIX}747",
                "state": "success",
                "description": "ok",
                "created_at": "2026-11-14T20:10:52Z",
            }
        ]
    }
    lifecycle._publish_knowledge_receipt_status(
        _FakeCollector(combined, calls), "fafa33/Project-Hunter", "token", "a" * 40, 747, "success", "ok"
    )
    assert [method for method, _, _ in calls] == ["GET", "POST"]


def test_knowledge_receipt_recent_unchanged_verdict_does_not_churn(monkeypatch: Any) -> None:
    """Reattestation is bounded; every scheduled poll must not post a duplicate."""
    from datetime import UTC, datetime

    calls: list[tuple[str, str, dict | None]] = []
    combined = {
        "statuses": [
            {
                "context": f"{lifecycle.KNOWLEDGE_RECEIPT_CONTEXT_PREFIX}747",
                "state": "success",
                "description": "ok",
                "created_at": datetime.now(UTC).isoformat(),
            }
        ]
    }
    lifecycle._publish_knowledge_receipt_status(
        _FakeCollector(combined, calls), "fafa33/Project-Hunter", "token", "a" * 40, 747, "success", "ok"
    )
    assert [method for method, _, _ in calls] == ["GET"]


def test_uploaded_handoff_eventual_visibility_is_bounded(monkeypatch):
    from types import SimpleNamespace

    from hunter.automation.issue_agent_control import Read

    responses = iter(
        [
            Read("absent"),
            Read("absent"),
            Read(
                "ok",
                {
                    "id": 123,
                    "name": "sealed",
                    "digest": "sha256:" + "a" * 64,
                    "workflow_run": {"id": 456},
                    "expired": False,
                },
            ),
        ]
    )
    paths = []
    github = SimpleNamespace(get=lambda path: (paths.append(path), next(responses))[1])
    delays = []
    monkeypatch.setattr(lifecycle.time, "sleep", delays.append)
    artifact = lifecycle._uploaded(SimpleNamespace(repository="fafa33/Project-Hunter"), github, 123)
    assert (artifact.artifact_id, artifact.run_id) == (123, 456)
    assert delays == [1, 2]
    assert len(paths) == 3


@pytest.mark.parametrize("status", ["absent", "unknown", "malformed"])
def test_uploaded_handoff_refuses_unavailable_or_malformed_metadata(monkeypatch, status):
    from types import SimpleNamespace

    from hunter.automation.issue_agent_control import FactsUnavailable, Read

    reads = []
    value = None if status == "absent" else ("not-a-mapping" if status == "malformed" else None)
    github = SimpleNamespace(
        get=lambda path: (reads.append(path), Read(status if status != "malformed" else "ok", value))[1]
    )
    monkeypatch.setattr(lifecycle.time, "sleep", lambda seconds: None)
    error = FactsUnavailable if status == "unknown" else lifecycle.LifecycleRefused
    with pytest.raises(error):
        lifecycle._uploaded(SimpleNamespace(repository="fafa33/Project-Hunter"), github, 123)
    assert len(reads) == (3 if status == "absent" else 1)


def test_existing_knowledge_lifecycle_planner_never_downgrades_scoped_receipt_to_v1():
    from types import SimpleNamespace

    from test_incremental_knowledge_learning import scoped_dff099_observation

    from hunter.automation import issue_agent_knowledge as knowledge

    raw = scoped_dff099_observation()
    config = SimpleNamespace(repository_id=1, repository="fafa33/Project-Hunter", owner_login="fafa33")
    view = knowledge.KnowledgeView(repository_id=1)
    args = dict(
        configuration=config,
        view=view,
        observations=[raw],
        trusted=frozenset({"chatgpt-codex-connector"}),
        applicability=lambda family, path: family == "DFF-099" and path == raw["path"],
        head=raw["reviewed_head_sha"],
        number=861,
    )
    writes, refused = lifecycle._plan_knowledge_ingestion(**args)
    assert refused and not any(w.kind == "knowledge_receipt" for w in writes)
    writes, refused = lifecycle._plan_knowledge_ingestion(**args, scoped_registry=Path("docs/DEFECT_REGISTRY.json"))
    assert not refused
    assert (
        next(w for w in writes if w.kind == "knowledge_receipt").evidence["adjudication"]["source"]
        == raw["owner_adjudication"]
    )


def test_scoped_family_cannot_fall_back_to_legacy_owner_tag_receipt():
    from types import SimpleNamespace

    from test_incremental_knowledge_learning import scoped_dff099_observation

    from hunter.automation import issue_agent_knowledge as knowledge

    raw = scoped_dff099_observation()
    raw.pop("owner_adjudication")
    config = SimpleNamespace(repository_id=1, repository="fafa33/Project-Hunter", owner_login="fafa33")
    writes, refused = lifecycle._plan_knowledge_ingestion(
        configuration=config,
        view=knowledge.KnowledgeView(repository_id=1),
        observations=[raw],
        trusted=frozenset({"chatgpt-codex-connector"}),
        applicability=lambda family, path: family == "DFF-099" and path == raw["path"],
        head=raw["reviewed_head_sha"],
        number=861,
        policy_registry=Path("docs/DEFECT_REGISTRY.json"),
    )
    assert refused and not any(w.kind == "knowledge_receipt" for w in writes)


def _c1_native_comment_fixture(monkeypatch, response, status=200, client_repository=None):
    """Use the production REST client and composition, with no external network."""
    import io
    from types import SimpleNamespace

    from hunter.automation import issue_agent_control as control

    configuration = control.load_configuration(ROOT)
    monkeypatch.setenv("HUNTER_ISSUE_AGENT_AUTHORIZATION_VERIFYING_KEY", configuration.authorization_verifying_key)
    monkeypatch.setenv("HUNTER_PROMPT_AUTOMATION_VERIFYING_KEY", configuration.prompt_verifying_key)
    monkeypatch.setenv(lifecycle.STATE_SIGNING_KEY_ENV, "ff" * 32)  # test-only, never a deployed key
    monkeypatch.setenv("GITHUB_RUN_ID", "100")
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "1")
    monkeypatch.setenv("GITHUB_SHA", "c" * 40)
    monkeypatch.setattr(lifecycle, "_knowledge_overlay", lambda _configuration, _github: [])
    calls = []

    class Response(io.BytesIO):
        pass

    def opener(request, timeout):
        calls.append((request.get_method(), request.full_url, request.get_header("Authorization"), request.data))
        result = Response(json.dumps(response, ensure_ascii=False).encode())
        result.status = status
        return result

    github = control.GitHubRest(
        client_repository or configuration.repository, "fixture-reader", opener=opener, sleep=lambda _delay: None
    )
    dependencies = lifecycle._authorize_dependencies(configuration, github, repository_checkout=ROOT)
    assert calls == []  # prepare/commit dependency construction itself never reads the comment.
    return SimpleNamespace(configuration=configuration, reader=dependencies.execution_contract_comment, calls=calls)


@pytest.mark.parametrize(
    "case",
    [
        "valid",
        "missing",
        "unknown",
        "malformed",
        "wrong_comment",
        "wrong_issue",
        "foreign_repo",
        "wrong_owner",
        "wrong_owner_id",
        "edited",
        "stale_source",
        "no_pointer",
        "invalid_id",
        "foreign_client",
    ],
)
def test_c1_lifecycle_related_owner_contract_reader(monkeypatch, case):
    import hashlib

    from test_issue_agent_execution import _c1_contract_body

    from hunter.automation import issue_agent_control as control
    from hunter.automation.issue_agent_execution import (
        IssueAgentAuthorizationError,
        execution_contract_reference,
        resolve_issue_execution_contract,
    )

    inline, source = _c1_contract_body(45000)
    prefix = "<!-- hunter-execution-contract-v1\n"
    contract = inline[inline.index(prefix) + len(prefix) : inline.rindex("\n-->")]
    repository = "fafa33/Project-Hunter"
    owner = "fafa33"
    issue = 532
    pointer = {
        "schema_version": "hunter-execution-contract-ref-v1",
        "comment_id": 9001,
        "owner_id": 123,
        "source_sha256": hashlib.sha256(source.encode()).hexdigest(),
        "contract_sha256": hashlib.sha256(contract.encode()).hexdigest(),
    }
    body = source + "<!-- hunter-execution-contract-ref-v1\n" + json.dumps(pointer) + "\n-->"
    comment = {
        "id": 9001,
        "issue_url": f"https://api.github.com/repos/{repository}/issues/{issue}",
        "user": {"login": owner, "id": 123},
        "body": contract,
    }
    response, status = comment, 200
    if case == "missing":
        response, status = {}, 404
    elif case == "unknown":
        response, status = {}, 401
    elif case == "malformed":
        response = []
    elif case == "wrong_comment":
        response = {**comment, "id": 9002}
    elif case == "wrong_issue":
        response = {**comment, "issue_url": f"https://api.github.com/repos/{repository}/issues/533"}
    elif case == "foreign_repo":
        response = {**comment, "issue_url": "https://api.github.com/repos/other/repo/issues/532"}
    elif case == "wrong_owner":
        response = {**comment, "user": {"login": "other", "id": 123}}
    elif case == "wrong_owner_id":
        response = {**comment, "user": {"login": owner, "id": 124}}
    elif case == "edited":
        response = {**comment, "body": contract + " "}
    elif case == "stale_source":
        body = body.replace("Exact current task.", "Changed current task.")
    elif case == "no_pointer":
        body = source
    fixture = _c1_native_comment_fixture(
        monkeypatch, response, status, client_repository="foreign/repo" if case == "foreign_client" else None
    )
    assert fixture.reader is not None

    def resolve():
        related = execution_contract_reference(body)
        return resolve_issue_execution_contract(
            body,
            related_comment=None if related is None else fixture.reader(related["comment_id"]),
            repository=repository,
            issue_number=issue,
            owner_login=owner,
        )

    if case == "valid":
        actual = resolve()
        assert actual is not None
        assert actual["required_text"] == resolve_issue_execution_contract(inline)["required_text"]
        assert actual["source_sha256"] == pointer["source_sha256"]
    elif case == "no_pointer":
        assert resolve() is None
    elif case in {"invalid_id", "foreign_client"}:
        with pytest.raises(control.FactsUnavailable):
            fixture.reader(True if case == "invalid_id" else 9001)
    elif case in {"missing", "unknown", "malformed", "wrong_comment"}:
        with pytest.raises(control.FactsUnavailable):
            resolve()
    else:
        with pytest.raises(IssueAgentAuthorizationError):
            resolve()

    if case in {"stale_source", "no_pointer", "invalid_id", "foreign_client"}:
        assert fixture.calls == []
    else:
        assert fixture.calls == [
            ("GET", f"https://api.github.com/repos/{repository}/issues/comments/9001", "Bearer fixture-reader", None)
        ]


def test_c1_lifecycle_reader_reaches_signed_authorize_prepare(tmp_path, monkeypatch):
    """The actual native reader supplies the signed preparation, not a second fake resolver."""
    import hashlib

    import hunter_issue_agent_trigger as trigger
    from preventive_test_support import _family
    from test_issue_agent_authorize import ISSUER_KEY, RECIPIENT, dependencies, heads, run_prepare
    from test_issue_agent_execution import _c1_contract_body
    from test_issue_agent_source_handling_store import OWNER, REPOSITORY, UPDATED_AT, bootstrap_ledger, build_world

    from hunter.automation import issue_agent_transport as transport
    from hunter.automation.issue_agent_execution import ISSUE_AGENT_AUTHORIZATION_LABEL

    inline, source = _c1_contract_body(45000, include_editable_necessity=True)
    prefix = "<!-- hunter-execution-contract-v1\n"
    contract = json.loads(inline[inline.index(prefix) + len(prefix) : inline.rindex("\n-->")])
    path = "src/hunter/a.py"
    contract_text = json.dumps(contract, ensure_ascii=False)
    source_sha = hashlib.sha256(source.encode()).hexdigest()
    pointer = {
        "schema_version": "hunter-execution-contract-ref-v1",
        "comment_id": 9001,
        "owner_id": 123,
        "source_sha256": source_sha,
        "contract_sha256": hashlib.sha256(contract_text.encode()).hexdigest(),
    }
    body = source + "<!-- hunter-execution-contract-ref-v1\n" + json.dumps(pointer) + "\n-->"
    comment = {
        "id": 9001,
        "issue_url": f"https://api.github.com/repos/{REPOSITORY}/issues/520",
        "user": {"login": OWNER, "id": 123},
        "body": contract_text,
    }
    reader_fixture = _c1_native_comment_fixture(monkeypatch, comment)
    world = build_world(tmp_path, monkeypatch)
    bootstrap_ledger(world)
    monkeypatch.setenv("HUNTER_PROMPT_AUTOMATION_SIGNING_KEY", "11" * 32)
    monkeypatch.setenv(
        "HUNTER_PROMPT_AUTOMATION_VERIFYING_KEY", "d04ab232742bb4ab3a1368bd4615e4e6d0224ab71a016baf8520a332c9778737"
    )
    checkout = tmp_path / "c1-reader-compiler"
    registry = checkout / "docs/DEFECT_REGISTRY.json"
    registry.parent.mkdir(parents=True)
    family = _family("DFF-C1-READER", path, invariant="Exact applicable reader contract")
    registry.write_text(
        json.dumps(
            {
                "version": 1,
                "families": [family],
                "preventive_obligations": [
                    {
                        "id": "PO-C1-READER",
                        "families": ["DFF-C1-READER"],
                        "changed_paths": [path],
                        "selectors": ["tests/test_a.py::test_a"],
                    }
                ],
            }
        )
    )
    signed = trigger.sign_authorization(
        trigger.authorize_event(
            {
                "action": "labeled",
                "repository": {"full_name": REPOSITORY},
                "sender": {"login": OWNER},
                "label": {"name": ISSUE_AGENT_AUTHORIZATION_LABEL},
                "issue": {
                    "number": 520,
                    "state": "open",
                    "html_url": f"https://github.com/{REPOSITORY}/issues/520",
                    "title": "C1 reader integration fixture",
                    "body": body,
                    "updated_at": UPDATED_AT,
                },
            },
            expected_repository=REPOSITORY,
            owner_login=OWNER,
            authorization_label=ISSUE_AGENT_AUTHORIZATION_LABEL,
        ),
        signing_key=ISSUER_KEY,
    )
    deps = dependencies(
        world, monkeypatch, repository_checkout=checkout, execution_contract_comment=reader_fixture.reader
    )
    before = heads(world)
    (prepared, sealed), _ = run_prepare(
        world, monkeypatch, "c1-native-reader-prepare", doc=signed.to_json().encode(), deps=deps
    )
    assert reader_fixture.calls == [
        ("GET", f"https://api.github.com/repos/{REPOSITORY}/issues/comments/9001", "Bearer fixture-reader", None)
    ]
    assert heads(world) == before  # prepare did not publish or commit an authority state
    bundle = json.loads(
        transport.open_sealed(
            sealed, recipient=RECIPIENT, expected=transport.TransportBinding(**prepared.handoff_binding)
        )
    )
    assert bundle["schema_version"] == "hunter-issue-agent-handoff-bundle-v2"
    assert bundle["manifest"]["editable_paths"] == [path]
    assert len(bundle["units"]) == 1
    assert "Exact applicable reader contract" in bundle["units"][0]["prompt"]
    assert source_sha in bundle["units"][0]["prompt"]


def _a2_native_fixture(kind: str = "reader", observation: dict[str, Any] | None = None, pending: bool = False):
    """Authenticated API responses for one exact source run; artifact is not authority."""
    import hashlib
    import io
    import json
    import zipfile
    from types import SimpleNamespace

    from hunter.automation import issue_agent_control as control

    number = int(observation["source_pr"]) if observation else 561
    head = str(observation["reviewed_head_sha"]) if observation else "a" * 40
    base = str(observation["reviewed_base_sha"]) if observation else "b" * 40
    repo = {
        "id": 1,
        "full_name": "fafa33/Project-Hunter",
        "default_branch": "main",
        "owner": {"id": 34549283, "login": "fafa33"},
    }
    pr = {
        "number": number,
        "head": {"sha": head, "ref": "manual-561", "repo": repo},
        "base": {"sha": base, "ref": "main", "repo": repo},
        "state": "open",
        "merged": False,
    }
    writer = kind == "resolve"
    path = (
        ".github/workflows/hunter-issue-agent-knowledge.yml"
        if writer
        else ".github/workflows/hunter-knowledge-learning.yml"
    )
    name = "Hunter / Issue Agent Knowledge" if writer else "Hunter Knowledge Learning"
    run = {
        "id": 900,
        "workflow_id": 375744405 if writer else 365236560,
        "path": path,
        "name": name,
        "event": "workflow_run" if writer else "pull_request_review_comment",
        "head_branch": "main" if writer else "manual-561",
        "head_sha": "c" * 40 if writer else head,
        "run_attempt": 1,
        "status": "completed",
        "conclusion": "success",
        "repository": repo,
        "head_repository": repo,
        "actor": repo["owner"],
        "pull_requests": [] if writer else [pr],
    }
    event = {"workflow_run": dict(run), "repository": repo}
    raw = json.dumps([observation] if observation else []).encode()
    members: dict[str, str | bytes]
    if writer:
        artifact_name = "hunter-readiness-handoff-900-1"
        manifest = {
            "schema": "hunter-readiness-handoff-v1",
            "repository": repo["full_name"],
            "workflow": name,
            "run_id": 900,
            "run_attempt": 1,
            "head_sha": run["head_sha"],
            "pr_numbers": [] if pending else [number],
            "target": {"pr": number, "head": head, "base": base},
        }
        members = {"readiness-handoff.json": json.dumps(manifest)}
    else:
        artifact_name = "hunter-learning"
        manifest = {
            "schema": "hunter-learning-source-v1",
            "repository": repo["full_name"],
            "pr": number,
            "head": head,
            "base": base,
            "run_id": 900,
            "attempt": 1,
            "observations_sha256": hashlib.sha256(raw).hexdigest(),
        }
        members = {
            "learning-source.json": json.dumps(manifest),
            "learning-observations.json": raw,
            "hunter-learning-ledger.json": "{}",
        }
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        for key, value in members.items():
            archive.writestr(key, value)
    archive_bytes = buf.getvalue()
    meta = {
        "id": 902,
        "name": artifact_name,
        "expired": False,
        "size_in_bytes": len(archive_bytes),
        "digest": "sha256:" + hashlib.sha256(archive_bytes).hexdigest(),
        "workflow_run": {
            "id": 900,
            "repository_id": 1,
            "head_repository_id": 1,
            "head_branch": run["head_branch"],
            "head_sha": run["head_sha"],
        },
    }
    jobs = {
        "total_count": 1,
        "jobs": [
            {
                "name": "knowledge-ingest" if writer else "learn",
                "run_id": 900,
                "run_attempt": 1,
                "status": "completed",
                "conclusion": "success",
            }
        ],
    }
    responses = {
        "/repos/fafa33/Project-Hunter/actions/runs/900/attempts/1": run,
        "/repos/fafa33/Project-Hunter/actions/runs/900/attempts/1/jobs?per_page=100": jobs,
        "/repos/fafa33/Project-Hunter/actions/runs/900/artifacts": {"total_count": 1, "artifacts": [meta]},
        f"/repos/fafa33/Project-Hunter/pulls/{number}": pr,
    }
    calls = []

    def get(path):
        calls.append(path)
        assert path in responses, path
        return control.Read("ok", responses[path])

    cfg = SimpleNamespace(repository=repo["full_name"], repository_id=1, owner_login="fafa33")
    return (
        cfg,
        SimpleNamespace(get=get, download_archive=lambda _id: control.Read("ok", archive_bytes)),
        event,
        run,
        meta,
        pr,
        jobs,
        archive_bytes,
        calls,
    )


@pytest.mark.parametrize("kind", ["reader", "resolve"])
def test_a2_native_exact_source_artifact_target(kind):
    cfg, gh, event, _, _, _, _, archive, calls = _a2_native_fixture(kind)
    target = lifecycle.native_learning_target(cfg, gh, event, purpose=kind, archive_reader=lambda _id: archive)
    assert (target.pr, target.head, target.base, target.closed) == (561, "a" * 40, "b" * 40, False)
    assert all("/pulls?state=" not in path for path in calls)


@pytest.mark.parametrize(
    "attack",
    ["wrong-event", "attempt", "foreign", "bad-job", "digest", "expired", "base", "head", "closed", "ambiguous"],
)
def test_a2_native_rejects_bad_source_before_any_write(attack):
    cfg, gh, event, run, meta, pr, jobs, archive, calls = _a2_native_fixture()
    if attack == "wrong-event":
        run["event"] = "schedule"
    elif attack == "attempt":
        run["run_attempt"] = 2
    elif attack == "foreign":
        run["head_repository"] = {"id": 2}
    elif attack == "bad-job":
        jobs["jobs"][0]["conclusion"] = "failure"
    elif attack == "digest":
        meta["digest"] = "sha256:" + "0" * 64
    elif attack == "expired":
        meta["expired"] = True
    elif attack == "base":
        pr["base"] = {**pr["base"], "sha": "d" * 40}
    elif attack == "head":
        pr["head"] = {**pr["head"], "sha": "d" * 40}
    elif attack == "closed":
        pr["state"] = "closed"
    else:
        run["pull_requests"] = [pr, pr]
    with pytest.raises((lifecycle.LifecycleRefused, lifecycle.control.FactsUnavailable)):
        lifecycle.native_learning_target(cfg, gh, event, purpose="reader", archive_reader=lambda _id: archive)


def test_a2_native_pending_handoff_is_not_a_resolution():
    cfg, gh, event, _, _, _, _, archive, _ = _a2_native_fixture("resolve", pending=True)
    target = lifecycle.native_learning_target(cfg, gh, event, purpose="resolve", archive_reader=lambda _id: archive)
    assert not target.eligible and target.pr == 561


def test_a2_native_ingest_real_signed_v2_and_identity_only_wake(tmp_path, monkeypatch):
    from types import SimpleNamespace

    import hunter_collect_learning_observations as collector
    import test_issue_agent_knowledge as kt
    from test_hunter_knowledge_learning_workflow import _fixture_registry_commit
    from test_incremental_knowledge_learning import scoped_dff099_observation

    from hunter.automation import issue_agent_control as control
    from hunter.automation import issue_agent_knowledge as knowledge

    raw = scoped_dff099_observation()
    raw.update(
        obligation=False,
        classification=None,
        invariant=None,
        fix_reference=None,
        claimed_family_id=None,
        affected_paths=[],
        regression_evidence=[],
    )
    cfg, gh, event, _, _, _, _, _, calls = _a2_native_fixture(observation=raw)
    cfg.trust = kt.TRUST
    registry, writer_head = _fixture_registry_commit(tmp_path)
    store = kt.store.__wrapped__(tmp_path)
    writer = {
        **kt.recorded_by(),
        "workflow_path": control.KNOWLEDGE_WORKFLOW,
        "job": "knowledge-ingest",
        "role": "knowledge-ingest",
        "head_sha": writer_head,
    }
    monkeypatch.setattr(lifecycle, "_writer", lambda *_a: SimpleNamespace(recorded_by=lambda: writer))
    monkeypatch.setattr(lifecycle, "_github", lambda *_a: gh)
    monkeypatch.setattr(lifecycle, "_native_event", lambda: event)
    monkeypatch.setattr(lifecycle, "_secret", lambda *_a: "fixture")
    monkeypatch.setattr(lifecycle, "_store", lambda *_a, **_kw: store)
    monkeypatch.setattr(lifecycle, "_ed25519", lambda *_a: kt.KEY)
    monkeypatch.setattr(lifecycle, "_timestamp", lambda: "2026-10-04T12:00:00Z")
    monkeypatch.setattr(control, "require_anchor", lambda *_a: None)
    monkeypatch.setattr(control, "run_provenance", lambda *_a: kt.trusted)
    monkeypatch.setattr(collector, "_trusted_reviewer_logins", lambda: kt.REVIEWERS)
    monkeypatch.setattr(
        collector, "_review_threads", lambda *_a: {raw["owner_adjudication"]["opening_comment_id"]: False}
    )

    def collect(*_args, **kwargs):
        assert kwargs["preserve_owner_adjudication"] and kwargs["expected_owner_id"] == 34549283
        assert "DFF-099" in kwargs["scoped_families"]
        return [raw]

    monkeypatch.setattr(collector, "collect", collect)
    outputs = []
    monkeypatch.setattr(lifecycle, "_output", lambda **kw: outputs.append(kw))
    transport_calls = []

    def unavailable_transport(*_a, **_kw):
        transport_calls.append(True)
        raise RuntimeError("fixture status transport unavailable")

    monkeypatch.setattr(lifecycle, "_publish_knowledge_receipt_check", unavailable_transport)
    args = lifecycle._parser().parse_args(["knowledge-ingest", "--native-event"])
    args.checkout = registry.parents[1]
    assert lifecycle.cmd_knowledge_ingest(cfg, args) == 0
    _, restored = knowledge.read(store, trust=kt.TRUST, provenance=kt.trusted)
    identity = knowledge.finding_id(1, raw["source_pr"], raw["owner_adjudication"]["opening_comment_id"])
    item = restored.findings[identity]
    assert item.receipt is not None and item.receipt["adjudication"]["source"] == raw["owner_adjudication"]
    assert item.receipt_digest
    assert outputs[-1] == {"affected_pr_numbers": str(raw["source_pr"])}
    assert transport_calls == [True]  # transport failure does not suppress signed Resolve wake
    assert json.loads(outputs[0]["native_target"]) == {
        "pr": raw["source_pr"],
        "head": raw["reviewed_head_sha"],
        "base": raw["reviewed_base_sha"],
    }
    assert all("/pulls?state=" not in path for path in calls)
    before = store.ref_head(knowledge.KNOWLEDGE_LEDGER_REF)
    assert lifecycle.cmd_knowledge_ingest(cfg, args) == 0  # exact replay does not add another signed receipt
    assert store.ref_head(knowledge.KNOWLEDGE_LEDGER_REF) == before


def test_a2_native_resolve_only_exact_target_with_real_signed_fold(tmp_path, monkeypatch):
    from dataclasses import replace
    from types import SimpleNamespace

    import test_issue_agent_control as ct
    import test_issue_agent_knowledge as kt
    import test_issue_agent_manual_pr_resolution as mr

    from hunter.automation import issue_agent_control as control
    from hunter.automation import issue_agent_knowledge as knowledge

    store = kt.store.__wrapped__(tmp_path)
    source, identity, view = mr.scoped_resolution.__wrapped__(store, tmp_path)
    # The same authentic receipt used by A1, but now reached by the existing
    # native Knowledge completion artifact, not an operator-selected PR.
    raw = {
        "source_pr": source["source_pr"],
        "reviewed_head_sha": source["reviewed_head_sha"],
        "reviewed_base_sha": source["reviewed_base_sha"],
    }
    _, native_gh, event, _, _, _, _, _, calls = _a2_native_fixture("resolve", observation=raw)
    world = mr.ScopedWorld(source)
    old_get = world.get

    def get(path):
        if (
            path.startswith("/repos/fafa33/Project-Hunter/actions/runs/")
            or path == f"/repos/fafa33/Project-Hunter/pulls/{source['source_pr']}"
        ):
            return native_gh.get(path)
        return old_get(path)

    monkeypatch.setattr(world, "get", get)
    monkeypatch.setattr(world, "download_archive", native_gh.download_archive, raising=False)

    cfg = replace(ct.CONFIG, state_keys=kt.TRUST.state_keys)
    writer = {
        **kt.recorded_by(),
        "workflow_path": control.RECONCILE_WORKFLOW,
        "job": "resolve-finding",
        "role": "reconcile",
    }
    monkeypatch.setattr(lifecycle, "_writer", lambda *_a: SimpleNamespace(recorded_by=lambda: writer))
    monkeypatch.setattr(lifecycle, "_github", lambda *_a: world)
    monkeypatch.setattr(lifecycle, "_native_event", lambda: event)
    monkeypatch.setattr(lifecycle, "_store", lambda *_a, **_kw: store)
    monkeypatch.setattr(lifecycle, "_knowledge_view", lambda *_a: view)
    monkeypatch.setattr(lifecycle, "_ed25519", lambda *_a: kt.KEY)
    monkeypatch.setattr(lifecycle, "_timestamp", lambda: "2026-10-04T12:01:00Z")
    monkeypatch.setattr(control, "require_anchor", lambda *_a: None)
    monkeypatch.setattr(control, "run_provenance", lambda *_a: kt.trusted)
    monkeypatch.setattr(
        lifecycle, "_active_issues", lambda *_a: pytest.fail("native Resolve must not inventory Issue ledgers")
    )
    outputs = []
    monkeypatch.setattr(lifecycle, "_output", lambda **kw: outputs.append(kw))
    monkeypatch.delenv("HUNTER_RESOLUTION_EVIDENCE_PATH", raising=False)
    args = lifecycle._parser().parse_args(["resolve-finding", "--native-event"])
    assert lifecycle.cmd_resolve(cfg, args) == 0
    _, closed = knowledge.read(store, trust=kt.TRUST, provenance=kt.trusted)
    resolved = closed.findings[identity].resolved
    assert (
        resolved
        and resolved["owner_reply_sha256"] == source["reply_sha256"]
        and resolved["reviewed_base_sha"] == source["reviewed_base_sha"]
    )
    assert world.resolved and not world.replies
    assert outputs == [{"resolved_pr_numbers": str(source["source_pr"])}]
    assert all("/pulls?state=" not in path for path in calls)


def test_a2_native_event_refuses_external_or_symlink_input(tmp_path, monkeypatch):
    runner = tmp_path / "runner"
    runner.mkdir()
    event = runner / "event.json"
    event.write_text('{"repository":{"id":1}}')
    external = tmp_path / "external.json"
    external.write_text(event.read_text())
    link = runner / "link.json"
    link.symlink_to(external)
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_EVENT_NAME", "workflow_run")
    monkeypatch.setenv("RUNNER_TEMP", str(runner))
    monkeypatch.setenv("GITHUB_WORKSPACE", str(runner))
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event))
    assert lifecycle._native_event()["repository"]["id"] == 1
    for bad in (external, link):
        monkeypatch.setenv("GITHUB_EVENT_PATH", str(bad))
        with pytest.raises(lifecycle.LifecycleRefused):
            lifecycle._native_event()
    monkeypatch.setenv("GITHUB_ACTIONS", "false")
    with pytest.raises(lifecycle.LifecycleRefused):
        lifecycle._native_event()


def test_historical_inventory_preserves_identity_and_refuses_untrusted_data(tmp_path, monkeypatch):
    inventory = lifecycle._historical_evidence_inventory()
    assert set(inventory) == {579, 581, 582}
    assert {number: set(record["findings"]) for number, record in inventory.items()} == {
        579: {4222875872, 4222896715, 4222896794},
        581: {4223707384, 4224365171},
        582: {4224886962, 4224887008, 4225085464},
    }
    assert inventory[581]["findings"][4224365171]["disposition"] == "historical-regression-gap"
    approved = ROOT / "docs" / "evidence" / "historical-findings-579-581-582.json"
    alternative = tmp_path / "docs" / "evidence" / approved.name
    alternative.parent.mkdir(parents=True)
    monkeypatch.setattr(lifecycle, "__file__", str(tmp_path / "scripts" / Path(lifecycle.__file__).name))
    with pytest.raises(lifecycle.LifecycleRefused, match="MISSING_EVIDENCE"):
        lifecycle._historical_evidence_inventory()
    alternative.write_bytes(approved.read_bytes())
    assert lifecycle._historical_evidence_inventory() == inventory
    alternative.write_bytes(approved.read_bytes().replace(b"historical-regression-gap", b"historical-fix-evidence"))
    with pytest.raises(lifecycle.LifecycleRefused, match="STALE_HISTORICAL_SOURCE"):
        lifecycle._historical_evidence_inventory()
