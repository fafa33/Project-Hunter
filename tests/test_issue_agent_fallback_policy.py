"""Security admission regressions for the optional Issue #390 fallback (ADR 0041 F2)."""

from dataclasses import replace

import pytest

from hunter.automation.issue_agent_fallback_policy import FallbackEvidence, permit_codex_fallback


@pytest.fixture
def valid():
    return FallbackEvidence("kilo", "codex", "RATE_LIMIT", "RATE_LIMIT", 0, True, False, True, True, 1)


def test_probe_verified_rate_limit_may_fallback(valid):
    assert permit_codex_fallback(valid)


@pytest.mark.parametrize("failure", ["QUOTA_EXCEEDED", "NETWORK"])
def test_other_probe_verified_provider_failures(valid, failure):
    assert permit_codex_fallback(replace(valid, stderr_category=failure, probe_category=failure))


@pytest.mark.parametrize(
    "failure",
    [
        "MODEL_NOT_FOUND",
        "PROVIDER_UNAVAILABLE",
        "MODEL_TIMEOUT",
        "NO_CHANGES",
        "SECRET_IN_RESULT",
        "EXECUTOR_RESULT_REJECTED",
        "EXECUTION_NOT_STARTED",
        "AUTHENTICATION",
        "PERMISSION",
        "UNCLASSIFIED",
        "",
        "ISOLATION_NOT_READY",
    ],
)
def test_generic_or_security_failures_never_fallback_even_when_both_agree(valid, failure):
    assert not permit_codex_fallback(replace(valid, stderr_category=failure, probe_category=failure))


@pytest.mark.parametrize(
    "stderr,probe",
    [
        ("RATE_LIMIT", "UNCLASSIFIED"),  # model-forged stderr, provider is healthy
        ("RATE_LIMIT", "QUOTA_EXCEEDED"),  # disagreement is never resolved in favour of fallback
        ("UNCLASSIFIED", "RATE_LIMIT"),
        ("AUTHENTICATION", "RATE_LIMIT"),
    ],
)
def test_untrusted_stderr_alone_or_in_disagreement_never_grants_fallback(valid, stderr, probe):
    assert not permit_codex_fallback(replace(valid, stderr_category=stderr, probe_category=probe))


@pytest.mark.parametrize(
    "field,value",
    [
        ("primary", "codex"),
        ("secondary", "kilo"),
        ("primary_result_artifacts", 1),
        ("primary_result_artifacts", -1),
        ("authorization_valid", False),
        ("proof_published", True),
        ("isolation_verified", False),
        ("workspace_exclusive", False),
        ("attempts_started", 0),
        ("attempts_started", 2),
    ],
)
def test_no_bypass_of_authority_exclusivity_or_single_attempt(valid, field, value):
    assert not permit_codex_fallback(replace(valid, **{field: value}))


def test_retired_kilo_cannot_be_a_fallback_target_even_with_fresh_probe(valid):
    from hunter.automation.issue_agent_fallback_policy import executor_is_permitted

    assert not executor_is_permitted("Kilo")
    assert not executor_is_permitted("kilocode")
    assert not permit_codex_fallback(replace(valid, secondary="kilo"))
    assert executor_is_permitted("codex")


def test_hosted_retirement_is_checked_before_setup_sealing_and_fallback():
    import os
    import shlex
    import subprocess
    import sys
    from pathlib import Path

    import yaml

    root = Path(__file__).resolve().parents[1]
    workflow = yaml.load(
        (root / ".github/workflows/hunter-issue-agent-trigger.yml").read_text(),
        Loader=yaml.BaseLoader,
    )
    # Authorizer enforces retirement in its dispatch branch before signing/sealing; scope-only needs no executor.
    assert not any(
        "check-executor-retirement" in step.get("run", "") for step in workflow["jobs"]["authorize"]["steps"]
    )
    environments = {
        "execute": ("--hosted-primary", "Install legacy model client", 1),
        "resume-bind": ("--codex-fallback", "Claim the pending resume nonce by CAS", 0),
    }
    # The trusted runner installs main, while this command exercises the candidate.
    # Bind the child imports only; leave the parent validator and its toolchain untouched.
    env = {**os.environ, "PYTHONPATH": str(root / "src")}
    for job, (argument, later, expected_code) in environments.items():
        steps = workflow["jobs"][job]["steps"]
        steps_by_name = {step["name"]: i for i, step in enumerate(steps)}
        gate = steps_by_name["Check canonical executor retirement"]
        assert gate < steps_by_name[later]
        step = steps[gate]
        assert step.get("if") == ("inputs.stage == 'fallback'" if job == "resume-bind" else None)
        assert "continue-on-error" not in step
        assert "env" not in step and "${{" not in step["run"]
        argv = shlex.split(step["run"])
        assert argv[1:] == ["scripts/hunter_issue_agent_lifecycle.py", "check-executor-retirement", argument]
        result = subprocess.run(
            [sys.executable, *argv[1:]], cwd=root, env=env, capture_output=True, text=True, check=False
        )
        assert result.returncode == expected_code, result.stderr
        assert result.stderr == (
            "EXECUTOR_RETIRED: the configured executor was retired by the owner\n" if expected_code else ""
        )


def test_scope_only_job_has_no_executor_or_provider_prerequisites():
    from pathlib import Path

    import yaml

    root = Path(__file__).resolve().parents[1]
    workflow = yaml.load(
        (root / ".github/workflows/hunter-issue-agent-trigger.yml").read_text(), Loader=yaml.BaseLoader
    )
    job = workflow["jobs"]["scope-admission"]
    assert job["permissions"] == {}
    assert "environment" not in job
    scripts = "\n".join(step.get("run", "") for step in job["steps"])
    assert "hunter_issue_scope_admission.py" in scripts
    assert "--hosted-primary" not in scripts
    assert "secrets." not in str(job) and "MODEL" not in str(job)


def test_legacy_fallback_checks_current_policy_before_claiming_resume():
    from pathlib import Path

    import yaml

    root = Path(__file__).resolve().parents[1]
    workflow = yaml.load(
        (root / ".github/workflows/hunter-issue-agent-trigger.yml").read_text(),
        Loader=yaml.BaseLoader,
    )
    resume = workflow["jobs"]["resume-bind"]
    fallback = workflow["jobs"]["execute-fallback"]
    assert "github.ref == 'refs/heads/main'" in resume["if"]
    assert resume["steps"][0]["with"]["ref"] == "${{ github.sha }}"
    steps = resume["steps"]
    names = [step["name"] for step in steps]
    gate = names.index("Check canonical executor retirement")
    assert names.index("Install pinned runtime") < gate < names.index("Claim the pending resume nonce by CAS")
    assert steps[gate]["if"] == "inputs.stage == 'fallback'"
    assert "continue-on-error" not in steps[gate]
    assert steps[gate]["run"].endswith("check-executor-retirement --codex-fallback")
    assert fallback["needs"] == ["resume-bind"]
    assert "needs.resume-bind.result == 'success'" in fallback["if"]
    assert fallback["steps"][0]["with"]["ref"] == "${{ needs.resume-bind.outputs.control_sha || github.sha }}"
    # The signed control SHA may predate the retirement subcommand.
    assert not any("check-executor-retirement" in step.get("run", "") for step in fallback["steps"])
