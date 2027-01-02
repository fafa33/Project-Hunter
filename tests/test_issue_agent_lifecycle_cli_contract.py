"""Workflow-to-CLI contract of the GitHub-native Issue Agent lifecycle (Issue #574).

The first live ``execute`` job could not have started: the workflow passes
``--model-argv /opt/hunter/node_modules/.bin/kilo run --model "$MODEL"`` and argparse resolved the model command's own ``--model``
by abbreviation to the ambiguous pair ``--model-key-name`` / ``--model-argv``. These tests parse the *real* invocations
out of the workflow files with the real parser, so a mismatch between the two is caught before a hosted run.
"""

from __future__ import annotations

import re
import shlex
from pathlib import Path
from typing import Any

import hunter_issue_agent_candidate_pr as candidate_pr
import hunter_issue_agent_lifecycle as lifecycle
import pytest
import yaml
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"
LIFECYCLE_WORKFLOWS = (
    "hunter-issue-agent-trigger.yml",
    "hunter-issue-agent-reconcile.yml",
    "hunter-issue-agent-candidate-pr.yml",
    "hunter-issue-agent-knowledge.yml",
    "hunter-issue-agent-source-handling-bootstrap.yml",
)
INTEGER_OPTIONS = {"--issue", "--artifact-id", "--fallback-artifact-id", "--pr"}
VALID_CHOICE = {"--stage": "validation", "--job": "bind-fallback"}


def _runs(workflow: str) -> list[tuple[str, str]]:
    document = yaml.safe_load((WORKFLOWS / workflow).read_text(encoding="utf-8"))
    return [
        (f"{workflow}:{job_id}:{step.get('name', '')}", str(step["run"]))
        for job_id, job in document["jobs"].items()
        for step in job.get("steps", [])
        if "run" in step
    ]


def _argv(invocation: str) -> list[str]:
    """Shell words of one invocation with every ``$VAR`` / ``$(...)`` replaced by a value of the right type."""

    flattened = re.sub(r"\\\n\s*", " ", invocation)
    flattened = re.sub(r"\$\([^)]*\)", "PLACEHOLDER", flattened)
    words = shlex.split(flattened)
    resolved: list[str] = []
    for index, word in enumerate(words):
        if "$" in word:
            previous = words[index - 1] if index else ""
            word = "1" if previous in INTEGER_OPTIONS else VALID_CHOICE.get(previous, "placeholder-value")
        resolved.append(word)
    return resolved


def _lifecycle_invocations() -> list[tuple[str, list[str]]]:
    found = []
    for workflow in LIFECYCLE_WORKFLOWS:
        for where, run in _runs(workflow):
            for match in re.finditer(r"hunter_issue_agent_lifecycle\.py\s+((?:[^\n\\]|\\\n)+)", run):
                found.append((where, _argv(match.group(1))))
    return found


def test_every_lifecycle_invocation_in_every_workflow_parses_with_the_real_parser() -> None:
    invocations = _lifecycle_invocations()
    assert invocations, "no lifecycle invocation found in the workflows"
    for where, argv in invocations:
        try:
            lifecycle.parse_arguments(argv)
        except SystemExit as error:  # argparse exits instead of raising
            pytest.fail(f"{where}: {' '.join(argv)} is rejected by the lifecycle parser (exit {error.code})")


def test_the_workflows_exercise_every_lifecycle_subcommand() -> None:
    parser = lifecycle._parser()
    declared = next(a for a in parser._actions if a.dest == "command").choices
    invoked = {argv[0] for _, argv in _lifecycle_invocations() if not argv[0].startswith("-")}
    # Read-only operator diagnostics require no privileged workflow invocation.
    assert set(declared) - {"historical-coverage", "knowledge-context-check"} == invoked


def _execute_argv() -> list[str]:
    runs = dict(_runs("hunter-issue-agent-trigger.yml"))
    (run,) = (v for k, v in runs.items() if k.endswith("Run the model once through isolation and seal the result"))
    return _argv(re.search(r"hunter_issue_agent_lifecycle\.py\s+((?:[^\n\\]|\\\n)+)", run).group(1))  # type: ignore[union-attr]


def test_the_exact_execute_command_forwards_the_model_command_to_kilo_unchanged() -> None:
    argv = _execute_argv()
    assert "--model" in argv  # the workflow really does pass the downstream option that used to be ambiguous
    arguments = lifecycle.parse_arguments(argv)
    tail = argv[argv.index("--model-argv") + 1 :]
    assert tail[:2] == ["/opt/hunter/node_modules/.bin/kilo", "run"] and tail[2] == "--model"
    assert tail[-1] == "placeholder-value", "the hosted Kilo model must receive the configured model"
    assert "--agent" not in tail, "Kilo build permissions are governed by trusted runtime configuration"
    assert arguments.model_argv == tuple(tail)
    # The lifecycle's own required options are still parsed as lifecycle options, not swallowed by the tail.
    assert (arguments.command, arguments.issue, arguments.model_key_name) == ("execute", 1, "placeholder-value")
    assert arguments.handoff and arguments.out and arguments.workroot


EXECUTE_HEAD = [
    "execute",
    "--issue",
    "574",
    "--authorization-id",
    "hunter-issue-agent-authorization:aa",
    "--handoff",
    "h",
    "--out",
    "o",
    "--workroot",
    "w",
    "--model-key-name",
    "K",
]


def test_the_model_command_is_preserved_verbatim_including_lifecycle_lookalikes() -> None:
    tail = [
        "/opt/hunter/node_modules/.bin/kilo",
        "run",
        "--model",
        "p/m",
        "--out",
        "not-ours",
        "--issue",
        "9",
        "--model-argv",
        "x",
    ]
    arguments = lifecycle.parse_arguments([*EXECUTE_HEAD, "--model-argv", *tail])
    assert arguments.model_argv == tuple(tail)
    assert (arguments.out, arguments.issue, arguments.model_key_name) == ("o", 574, "K")


@pytest.mark.parametrize(
    "abbreviation",
    [
        ["--model-key", "K"],
        ["--model-arg", "x"],
        ["--model", "x"],
        ["--work", "w"],
        ["--handof", "h"],
        ["--authorization", "a"],
    ],
)
def test_no_lifecycle_option_is_accepted_by_abbreviation(abbreviation: list[str]) -> None:
    head = [a for a in EXECUTE_HEAD if a not in {"--model-key-name", "K"}]
    with pytest.raises(SystemExit):
        lifecycle.parse_arguments([*head, *abbreviation])


@pytest.mark.parametrize(
    "drop",
    ["--issue", "--authorization-id", "--handoff", "--out", "--workroot", "--model-key-name"],
)
def test_each_required_lifecycle_option_must_still_be_supplied(drop: str) -> None:
    head = list(EXECUTE_HEAD)
    index = head.index(drop)
    del head[index : index + 2]
    with pytest.raises(SystemExit):
        lifecycle.parse_arguments([*head, "--model-argv", "/opt/hunter/node_modules/.bin/kilo", "run"])


def test_a_lifecycle_option_placed_after_the_tail_cannot_be_smuggled_in() -> None:
    head = [a for a in EXECUTE_HEAD if a not in {"--out", "o"}]
    # --out only appears inside the model command, so the lifecycle's own requirement stays unmet.
    with pytest.raises(SystemExit):
        lifecycle.parse_arguments([*head, "--model-argv", "/opt/hunter/node_modules/.bin/kilo", "run", "--out", "o"])


def test_a_missing_or_empty_model_command_fails_safely() -> None:
    for argv in (
        EXECUTE_HEAD,
        [*EXECUTE_HEAD, "--model-argv"],
        [*EXECUTE_HEAD, "--model-argv", "--"],
        [*EXECUTE_HEAD, "--model-argv", ""],
    ):
        with pytest.raises(SystemExit) as error:
            lifecycle.parse_arguments(argv)
        assert error.value.code == 2
    with pytest.raises(lifecycle.LifecycleRefused):
        lifecycle._model_command([" "])


def test_a_leading_double_dash_separator_is_dropped_and_later_ones_are_forwarded() -> None:
    command = ["/opt/hunter/node_modules/.bin/kilo", "run", "--model", "p/m", "--", "--model=x", "--", "tail"]
    plain = lifecycle.parse_arguments([*EXECUTE_HEAD, "--model-argv", *command])
    separated = lifecycle.parse_arguments([*EXECUTE_HEAD, "--model-argv", "--", *command])
    assert plain.model_argv == separated.model_argv == tuple(command)


def test_the_first_model_argv_is_the_boundary_and_later_ones_belong_to_the_command() -> None:
    arguments = lifecycle.parse_arguments([*EXECUTE_HEAD, "--model-argv", "kilo", "--model-argv", "again", "--help"])
    assert arguments.model_argv == ("kilo", "--model-argv", "again", "--help")  # even --help is not ours here


def test_model_argv_is_valid_for_execute_only() -> None:
    with pytest.raises(SystemExit):
        lifecycle.parse_arguments(["bound", "--issue", "1", "--authorization-id", "a", "--model-argv", "x"])


def test_the_model_command_reaches_the_executor_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}

    def fake_executor(**kwargs: Any) -> Any:
        seen.update(kwargs)
        raise RuntimeError("stop after the model command is captured")

    monkeypatch.setattr(lifecycle.roles, "run_executor", fake_executor)
    monkeypatch.setattr(lifecycle.roles, "SudoIsolation", lambda _user: object())
    monkeypatch.setattr(lifecycle, "_run_context", lambda: (1, 1, "c" * 40))
    monkeypatch.setattr(lifecycle, "_secret", lambda name: "secret-value")
    monkeypatch.setattr(lifecycle, "_ledger_access", lambda _c: object())
    monkeypatch.setattr(lifecycle, "_x25519", lambda _n: object())
    monkeypatch.setattr(lifecycle, "_remote", lambda _c: "remote")
    monkeypatch.setattr(lifecycle.Path, "read_bytes", lambda self: b"handoff")
    argv = _execute_argv()
    arguments = lifecycle.parse_arguments(argv)
    key = Ed25519PrivateKey.from_private_bytes(bytes(32)).public_key()
    public_hex = key.public_bytes(Encoding.Raw, PublicFormat.Raw).hex()
    monkeypatch.setenv("HUNTER_PROMPT_AUTOMATION_VERIFYING_KEY", "unset")  # restored on teardown; cmd_execute writes it
    configuration = type(
        "C",
        (),
        {
            "prompt_verifying_key": public_hex,
            "workspace_grant_verifying_key": "",
            "result_recipient": object(),
            "repository": "fafa33/Project-Hunter",
        },
    )()
    with pytest.raises(RuntimeError, match="model command is captured"):
        lifecycle.cmd_execute(configuration, arguments)  # type: ignore[arg-type]
    assert seen["config"].model_argv == tuple(argv[argv.index("--model-argv") + 1 :])


def test_the_candidate_pr_opener_invocation_matches_its_parser(monkeypatch: pytest.MonkeyPatch) -> None:
    runs = dict(_runs("hunter-issue-agent-candidate-pr.yml"))
    (run,) = (v for k, v in runs.items() if k.endswith("Open the Draft PR when the candidate is eligible"))
    argv = _argv(re.search(r"hunter_issue_agent_candidate_pr\.py\s+((?:[^\n\\]|\\\n)+)", run).group(1))  # type: ignore[union-attr]
    seen: dict[str, Any] = {}

    def fake_run(**kwargs: Any) -> tuple[int, Any]:
        seen.update(kwargs)
        return 0, candidate_pr.CandidatePrDecision(False, "ok", None, "", "")  # type: ignore[call-arg]

    monkeypatch.setattr(candidate_pr, "run", fake_run)
    assert candidate_pr.main(argv) == 0
    assert set(seen) >= {"repository", "head_repository", "branch", "head_sha"}


def test_historical_assessment_only_runs_on_trusted_main_with_existing_signer() -> None:
    document = yaml.safe_load((WORKFLOWS / "hunter-issue-agent-knowledge.yml").read_text())
    job = document["jobs"]["knowledge-ingest"]
    assert "refs/heads/main" in job["if"]
    assert job["environment"] == "hunter-issue-agent-control"
    assert job["permissions"]["contents"] == "write"
    assert job["permissions"]["checks"] == "write"
    step = next(step for step in job["steps"] if "historical-assess" in str(step.get("run", "")))
    assert "579|581|582)" in step["run"]
    assert "historical-assess --pr" in step["run"]
    assert "HUNTER_ISSUE_AGENT_STATE_SIGNING_KEY" in step["env"]
    assert "knowledge-ingest" in step["run"]


def test_execute_advisory_is_visible_without_a_result(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    monkeypatch.setattr(
        lifecycle.roles, "run_executor", lambda **kwargs: lifecycle.roles.ExecutorOutcome(None, "PROVIDER_UNAVAILABLE")
    )
    monkeypatch.setattr(lifecycle.roles, "SudoIsolation", lambda _user: object())
    monkeypatch.setattr(lifecycle, "_run_context", lambda: (1, 1, "c" * 40))
    monkeypatch.setattr(lifecycle, "_secret", lambda name: "secret-value")
    monkeypatch.setattr(lifecycle, "_ledger_access", lambda _c: object())
    monkeypatch.setattr(lifecycle, "_x25519", lambda _n: object())
    monkeypatch.setattr(lifecycle, "_remote", lambda _c: "remote")
    monkeypatch.setattr(lifecycle.Path, "read_bytes", lambda self: b"handoff")
    key = Ed25519PrivateKey.from_private_bytes(bytes(32)).public_key()
    public_hex = key.public_bytes(Encoding.Raw, PublicFormat.Raw).hex()
    monkeypatch.setenv("HUNTER_PROMPT_AUTOMATION_VERIFYING_KEY", "unset")
    config = type(
        "C",
        (),
        {
            "prompt_verifying_key": public_hex,
            "workspace_grant_verifying_key": "",
            "result_recipient": object(),
            "repository": "fafa33/Project-Hunter",
        },
    )()
    args = lifecycle.parse_arguments(_execute_argv())
    args.authorization_id = "hunter-issue-agent-authorization:" + "a" * 64
    args.out = str(tmp_path / "result.sealed")
    output_path = tmp_path / "github-output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output_path))
    assert lifecycle.cmd_execute(config, args) == 0
    captured = capsys.readouterr().out
    assert "executor advisory: PROVIDER_UNAVAILABLE" in captured
    assert "sealed=false" in output_path.read_text()
    assert not (tmp_path / "result.sealed").exists()


@pytest.mark.parametrize(
    "model",
    [
        "kilo/nvidia/nemotron-3-ultra-550b-a55b:free",
        "kilo/cohere/north-mini-code:free",
        "kilo/kilo-auto/free",
    ],
)
def test_free_kilo_models_do_not_require_a_provider_secret(model: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(lifecycle.MODEL_KEY_ENV, raising=False)
    assert lifecycle._executor_model_secrets(("/opt/hunter/node_modules/.bin/kilo", "run", "--model", model), "") == {}


@pytest.mark.parametrize(
    "command",
    [
        ("kilo", "run", "--model", "kilo/anthropic/claude-sonnet-4.5"),
        ("opencode", "run", "--model", "kilo/nvidia/nemotron-3-ultra-550b-a55b:free"),
        ("kilo", "run", "--model", "opencode/glm-5.3-flash-free"),
        ("kilo", "run", "--model", "kilo/nvidia/nemotron-3-ultra-550b-a55b:free", "--extra"),
    ],
)
def test_other_models_still_require_secret(command: tuple[str, ...], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(lifecycle.MODEL_KEY_ENV, raising=False)
    with pytest.raises(lifecycle.LifecycleRefused, match="MISSING_CONFIGURATION"):
        lifecycle._executor_model_secrets(command, "KILO_API_KEY")


def test_paid_kilo_model_passes_secret_only_when_provisioned(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(lifecycle.MODEL_KEY_ENV, "secret-value")
    assert lifecycle._executor_model_secrets(
        ("kilo", "run", "--model", "kilo/anthropic/claude-sonnet-4.5"), "KILO_API_KEY"
    ) == {"KILO_API_KEY": "secret-value"}


def test_direct_codex_primary_never_reads_an_api_key(monkeypatch: pytest.MonkeyPatch) -> None:
    def forbidden(name: str) -> str:
        raise AssertionError("ChatGPT primary must not request an API credential")

    monkeypatch.setattr(lifecycle, "_secret", forbidden)
    assert lifecycle._executor_model_secrets(("codex", "exec", "--model", "gpt-5.6"), "") == {}


@pytest.mark.parametrize("attestation_passes", [True, False])
def test_execute_selects_the_existing_mac_port_before_reading_the_primary_key(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, attestation_passes: bool
) -> None:
    from datetime import UTC, datetime, timedelta

    from hunter.automation import issue_agent_mac_fallback as mac
    from hunter.automation import issue_agent_state as state
    from hunter.evidence_intelligence.smart_prompt_routing import VerifiedRuntimeCapacity, runtime_invocation_digest

    events: list[str] = []
    seen: dict[str, Any] = {}

    class Port:
        def __init__(self, checkout: Path) -> None:
            events.append("port")

        def attest(self, workroot: Path) -> str:
            events.append("attest")
            assert workroot.parent == tmp_path and re.fullmatch(r"[0-9a-f]{32}", workroot.name)
            if not attestation_passes:
                raise lifecycle.roles.RoleRefused("EXECUTION_NOT_STARTED", "attestation refused")
            return "a" * 64

        def stop(self) -> None:
            events.append("stop")

    def key(name: str) -> object:
        events.append("key")
        assert name == lifecycle.HANDOFF_KEY_ENV
        return object()

    def execute(**kwargs: Any) -> Any:
        events.append("execute")
        seen.update(kwargs)
        return lifecycle.roles.ExecutorOutcome(None, "PROVIDER_UNAVAILABLE")

    monkeypatch.setattr(mac, "MacCodexIsolation", Port)
    monkeypatch.setattr(mac, "WORK_ROOT", tmp_path)
    monkeypatch.setattr(lifecycle.roles, "run_executor", execute)
    monkeypatch.setattr(lifecycle, "_run_context", lambda: (1, 1, "c" * 40))
    monkeypatch.setattr(lifecycle, "_ledger_access", lambda c: object())
    monkeypatch.setattr(lifecycle, "_remote", lambda c: "remote")
    monkeypatch.setattr(lifecycle, "_x25519", key)
    monkeypatch.setattr(lifecycle.Path, "read_bytes", lambda self: b"handoff")
    monkeypatch.setattr(lifecycle, "_output", lambda **kwargs: None)
    monkeypatch.setenv("HUNTER_PROMPT_AUTOMATION_VERIFYING_KEY", "unset")
    monkeypatch.delenv("HUNTER_WORKSPACE_GRANT_FILE", raising=False)
    monkeypatch.delenv("HUNTER_WORKSPACE_CHECKPOINT", raising=False)
    issuer = Ed25519PrivateKey.from_private_bytes(bytes(32))
    public = issuer.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    config = type(
        "C",
        (),
        {
            "prompt_verifying_key": public.hex(),
            "authorization_verifying_key": public.hex(),
            "repository": "fafa33/Project-Hunter",
            "repository_id": 1,
            "workspace_grant_verifying_key": "",
            "result_recipient": object(),
        },
    )()
    args = lifecycle.parse_arguments(_execute_argv())
    args.model_argv = ("codex", "exec", "--model", "gpt-5.6")
    now = datetime.now(UTC)
    capacity = VerifiedRuntimeCapacity(
        model_identity="gpt-5.6@fixture-version",
        runtime_identity="codex@fixture-version",
        tokenizer_identity="fixture-tokenizer@version",
        context_tokens=100_000,
        effective_context_tokens=95_000,
        overhead_tokens=10_000,
        response_tokens=20_000,
        tokens_per_utf8_byte_upper_bound=1,
        evidence_sha256="1" * 64,
        invocation_sha256=runtime_invocation_digest(args.model_argv),
        observed_at=(now - timedelta(minutes=2)).isoformat(),
        valid_until=(now + timedelta(minutes=2)).isoformat(),
    )
    claims = {
        "schema_version": "hunter-issue-agent-runtime-capacity-v1",
        "repository": config.repository,
        "repository_id": config.repository_id,
        "capacity": capacity.document(),
    }
    envelope = {
        **claims,
        "issuer_signature": issuer.sign(lifecycle.RUNTIME_CAPACITY_DOMAIN + state.canonical_json(claims)).hex(),
    }
    monkeypatch.setenv(lifecycle.RUNTIME_CAPACITY_EVIDENCE_ENV, state.canonical_json(envelope).decode())
    args.model_key_name = ""
    args.workroot = str(tmp_path)
    args.authorization_id = "hunter-issue-agent-authorization:" + "a" * 64
    if attestation_passes:
        assert lifecycle.cmd_execute(config, args) == 0
        assert events == ["port", "attest", "key", "execute", "stop"]
        assert isinstance(seen["isolation"], Port) and seen["config"].model_secret_env == {}
        assert seen["config"].runtime_capacity == capacity
    else:
        with pytest.raises(lifecycle.roles.RoleRefused, match="attestation refused"):
            lifecycle.cmd_execute(config, args)
        assert events == ["port", "attest", "stop"]


def test_chatgpt_primary_refuses_api_key_configuration(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(lifecycle.LifecycleRefused, match="must not carry a provider API key"):
        lifecycle._executor_model_secrets(("codex", "exec", "--model", "gpt-5.6"), "OPENAI_API_KEY")


def test_codex_primary_refuses_a_workroot_outside_the_pinned_root(tmp_path: Path) -> None:
    with pytest.raises(lifecycle.roles.RoleRefused, match="pinned Mac workroot"):
        with lifecycle._primary_executor_isolation(("codex", "exec", "--model", "gpt-5.6"), tmp_path, ROOT):
            raise AssertionError("must refuse before the launcher or any credential access")
