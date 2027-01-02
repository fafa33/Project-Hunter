"""AT-41 / AT-42 / AT-47: static guard over the GitHub-native Issue-agent workflows (ADR 0037 D1, D9).

The guard functions operate on the parsed workflow (never on prose), and each carries paired fixtures: a
representation that does not actually satisfy the rule must be rejected, and a canonically valid
equivalent must be accepted.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import stat
import subprocess
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"
LIFECYCLE = "hunter-issue-agent-trigger.yml"
GOVERNED = (
    LIFECYCLE,
    "hunter-issue-agent-reconcile.yml",
    "hunter-issue-agent-candidate-pr.yml",
    "hunter-issue-agent-replacement-rehearsal.yml",
    "hunter-issue-agent-rehearsal-producer.yml",
    "hunter-issue-agent-knowledge.yml",
    "hunter-issue-agent-source-handling-bootstrap.yml",
)

CONTROL, EXECUTOR = "hunter-issue-agent-control", "hunter-issue-agent-executor"
VALIDATOR, PUBLISHER = "hunter-issue-agent-validator", "hunter-issue-agent-publisher"
FALLBACK_EXECUTOR = "hunter-issue-agent-fallback-executor"  # ADR 0041 F5
LIFECYCLE_DOMAINS = {
    "scope-admission": None,
    "authorize": CONTROL,
    "bind": CONTROL,
    "bind-fallback": CONTROL,
    "fallback-decision": CONTROL,
    "resume-bind": CONTROL,
    "record-validation": CONTROL,
    "finalize": CONTROL,
    "execute": EXECUTOR,
    "execute-fallback": FALLBACK_EXECUTOR,
    "validate": VALIDATOR,
    "publish": PUBLISHER,
}
#: Which secrets each trust domain may ever see (ADR 0037 D1).
DOMAIN_SECRETS = {
    CONTROL: {
        "HUNTER_ISSUE_AGENT_AUTHORIZATION_SIGNING_KEY",
        "HUNTER_ISSUE_AGENT_STATE_SIGNING_KEY",
        "HUNTER_SOURCE_HANDLING_SIGNING_KEY",
        "HUNTER_PROMPT_AUTOMATION_SIGNING_KEY",
        "HUNTER_WORKSPACE_CHECKPOINT",
    },
    EXECUTOR: {"HUNTER_ISSUE_AGENT_HANDOFF_KEY", "HUNTER_ISSUE_AGENT_EXECUTOR_MODEL_API_KEY"},
    # ADR 0041 F3/F6: X_FB only. The plan session is owner-approved per run, so no provider key exists here.
    FALLBACK_EXECUTOR: {"HUNTER_ISSUE_AGENT_FALLBACK_HANDOFF_KEY"},
    VALIDATOR: {"HUNTER_ISSUE_AGENT_RESULT_KEY"},
    PUBLISHER: {
        "HUNTER_HGCC_READ_TOKEN",
        "HUNTER_ISSUE_AGENT_RESULT_KEY",
        "HUNTER_ISSUE_AGENT_PUBLISHER_PUSH_TOKEN",
        "HUNTER_ISSUE_AGENT_PUBLISHER_SIGNING_KEY",
    },
    None: {"HUNTER_ISSUE_AGENT_PR_TOKEN", "HUNTER_ISSUE_AGENT_AUTHORIZATION_VERIFYING_KEY"},
}
CONTENT_JOBS = ("authorize", "execute", "execute-fallback", "validate", "publish")
CONTROL_SHA_REFS = {"${{ github.sha }}", "${{ needs.resume-bind.outputs.control_sha || github.sha }}"}
_PINNED = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_./-]+@[0-9a-f]{40}")
_SECRET = re.compile(r"\$\{\{\s*secrets\.([A-Za-z0-9_]+)\s*\}\}")
_RETIRED = re.compile(r"WEBHOOK|PROVISIONING|RAILWAY|N8N", re.IGNORECASE)


def load(name: str) -> dict[str, Any]:
    return yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))


def steps(job: Mapping[str, Any]) -> Iterator[Mapping[str, Any]]:
    yield from job.get("steps") or []


def strings(value: object) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, Mapping):
        for key, item in value.items():
            yield str(key)
            yield from strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from strings(item)


# --- guard functions ---------------------------------------------------------------------------------


def unpinned_actions(workflow: Mapping[str, Any]) -> list[str]:
    return [
        str(step["uses"])
        for job in workflow["jobs"].values()
        for step in steps(job)
        if "uses" in step and _PINNED.fullmatch(str(step["uses"])) is None
    ]


def id_token_grants(workflow: Mapping[str, Any]) -> list[str]:
    scopes = [workflow.get("permissions")] + [job.get("permissions") for job in workflow["jobs"].values()]
    return [
        f"id-token: {scope['id-token']}" for scope in scopes if isinstance(scope, Mapping) and "id-token" in scope
    ] + [
        str(scope) for scope in scopes if isinstance(scope, str)
    ]  # write-all / read-all are refused too


def caches(workflow: Mapping[str, Any]) -> list[str]:
    found = []
    for job in workflow["jobs"].values():
        for step in steps(job):
            uses = str(step.get("uses", ""))
            if uses.startswith("actions/cache") or "cache" in (step.get("with") or {}):
                found.append(uses or str(step.get("name")))
    return found


def secrets_in_run(workflow: Mapping[str, Any]) -> list[str]:
    return [
        name
        for job in workflow["jobs"].values()
        for step in steps(job)
        for name in _SECRET.findall(str(step.get("run", "")))
    ]


def job_secrets(job: Mapping[str, Any]) -> set[str]:
    return {name for text in strings(job) for name in _SECRET.findall(text)}


def retired_clients(workflow: Mapping[str, Any]) -> list[str]:
    """AT-42: no env variable, secret or variable of a retired Railway/webhook/n8n client."""

    names = set()
    for text in strings(workflow):
        names.update(_SECRET.findall(text))
        names.update(re.findall(r"vars\.([A-Za-z0-9_]+)", text))
    for job in workflow["jobs"].values():
        names.update((job.get("env") or {}).keys())
        for step in steps(job):
            names.update((step.get("env") or {}).keys())
    return sorted(name for name in names if _RETIRED.search(name))


def queued_concurrency(workflow: Mapping[str, Any]) -> bool:
    concurrency = workflow.get("concurrency")
    return (
        isinstance(concurrency, Mapping)
        and concurrency.get("queue") == "max"
        and concurrency.get("cancel-in-progress") is False
    )


_STATUS_FUNCTION = re.compile(r"\b(?:always|cancelled|failure|success)\(\s*\)")
_RUNS_AFTER_SKIP = re.compile(r"\balways\(\s*\)|!\s*cancelled\(\s*\)")


_STRING_LITERAL = re.compile(r"'(?:[^']|'')*'")


def _code(expression: object) -> str:
    """The expression with its string literals blanked, so a quoted 'always()' is never read as a call."""

    return _STRING_LITERAL.sub("''", str(expression or ""))


def _needs(job: Mapping[str, Any]) -> list[str]:
    needs = job.get("needs") or []
    return [needs] if isinstance(needs, str) else [str(need) for need in needs]


def implicitly_skipped_dependents(workflow: Mapping[str, Any]) -> list[tuple[str, str]]:
    """Jobs GitHub silently skips although their direct need succeeded.

    A job without a status function in its ``if`` gets the implicit ``success()``, which GitHub evaluates over the
    whole dependency chain. When a direct need itself runs after a skipped ancestor (its ``if`` uses ``always()``
    or ``!cancelled()``), that need can succeed while the dependent is still skipped. The dependent must then
    state its own status function.
    """

    jobs = workflow.get("jobs") or {}
    found: list[tuple[str, str]] = []
    for job_id, job in jobs.items():
        if _STATUS_FUNCTION.search(_code(job.get("if"))):
            continue
        for need in _needs(job):
            upstream = jobs.get(need) or {}
            if _needs(upstream) and _RUNS_AFTER_SKIP.search(_code(upstream.get("if"))):
                found.append((str(job_id), need))
    return found


def _chain(dependent_if: str | None, *, upstream_if: str = "always() && needs.a.result != 'failure'") -> dict[str, Any]:
    dependent: dict[str, Any] = {"needs": "b"}
    if dependent_if is not None:
        dependent["if"] = dependent_if
    return {
        "jobs": {"a": {"if": "github.event_name == 'issues'"}, "b": {"needs": "a", "if": upstream_if}, "c": dependent}
    }


@pytest.mark.parametrize(
    ("dependent_if", "upstream_if", "flagged"),
    [
        (None, "always() && needs.a.result != 'failure'", True),
        ("needs.b.result == 'success'", "always()", True),  # a result check is not a status function
        ("${{ !cancelled() && needs.b.result == 'success' }}", "always()", False),
        ("always() && needs.b.result == 'success'", "!cancelled()", False),
        (None, "github.event_name == 'issues'", False),  # the need is itself skipped with its ancestor
        (None, "'always()' == 'x'", False),  # a quoted name is not a call: the need is skipped with its ancestor
        ("needs.b.result == 'success' && 'always()' != ''", "always()", True),  # quoted name is not a call
        ("needs.b.result == 'it''s always()' || always()", "always()", False),  # escaped quote, then a real call
    ],
)
def test_implicit_skip_guard_fixtures(dependent_if: str | None, upstream_if: str, flagged: bool) -> None:
    assert bool(implicitly_skipped_dependents(_chain(dependent_if, upstream_if=upstream_if))) is flagged


@pytest.mark.parametrize("name", sorted(path.name for path in WORKFLOWS.glob("*.yml")))
def test_no_job_is_implicitly_skipped_after_its_need_succeeds(name: str) -> None:
    """PRH-131: execute was skipped on the signed recovery dispatch although authorize succeeded."""

    assert implicitly_skipped_dependents(load(name)) == []


def test_the_signed_dispatch_reaches_the_executor() -> None:
    execute = load(LIFECYCLE)["jobs"]["execute"]
    assert _needs(execute) == ["authorize"]
    assert "needs.authorize.result == 'success'" in str(execute["if"])


# --- the governed workflows ------------------------------------------------------------------------


@pytest.mark.parametrize("name", GOVERNED)
def test_every_action_is_pinned_by_commit_sha(name: str) -> None:
    assert unpinned_actions(load(name)) == []


@pytest.mark.parametrize("name", GOVERNED)
def test_no_id_token_no_cache_and_no_secret_in_a_command(name: str) -> None:
    workflow = load(name)
    assert id_token_grants(workflow) == []
    assert caches(workflow) == []
    assert secrets_in_run(workflow) == []


@pytest.mark.parametrize("name", GOVERNED)
def test_least_privilege_is_declared_per_job(name: str) -> None:
    workflow = load(name)
    assert workflow.get("permissions") == {}
    for job_id, job in workflow["jobs"].items():
        assert isinstance(job.get("permissions"), Mapping), job_id


@pytest.mark.parametrize("name", GOVERNED)
def test_runs_queue_instead_of_being_cancelled(name: str) -> None:
    assert queued_concurrency(load(name))


@pytest.mark.parametrize("name", GOVERNED)
def test_no_retired_railway_webhook_or_n8n_client(name: str) -> None:
    """AT-42: rollback leaves no execution path because there is no client to re-enable."""

    assert retired_clients(load(name)) == []


@pytest.mark.parametrize("name", GOVERNED)
def test_every_checkout_drops_its_credentials(name: str) -> None:
    for job in load(name)["jobs"].values():
        for step in steps(job):
            if str(step.get("uses", "")).startswith("actions/checkout@"):
                assert (step.get("with") or {}).get("persist-credentials") is False


def _authorize_prepare_invocations(run: str) -> list[str]:
    return re.findall(
        r"python scripts/hunter_issue_agent_lifecycle\.py authorize-prepare[ \t]*\\\n[ \t]+--(?:document|event)[^\n]+",
        run,
    )


def test_authorize_prepare_multiline_commands_preserve_cli_arguments() -> None:
    """DFF-052: a wrapped shell command may not detach required CLI arguments."""

    run = next(
        step["run"]
        for step in steps(load(LIFECYCLE)["jobs"]["authorize"])
        if step.get("name") == "Mint, verify, compile and seal (no durable write)"
    )
    invocations = _authorize_prepare_invocations(run)
    assert len(invocations) == 2
    assert all("--out-dir" in invocation for invocation in invocations)


def test_authorize_prepare_guard_rejects_comment_disguised_as_continuation() -> None:
    hostile = (
        "python scripts/hunter_issue_agent_lifecycle.py authorize-prepare # \\\n"
        '  --event "$GITHUB_EVENT_PATH" --out-dir "$RUNNER_TEMP/authorize"'
    )
    assert _authorize_prepare_invocations(hostile) == []


def test_each_lifecycle_job_runs_in_its_own_trust_domain() -> None:
    jobs = load(LIFECYCLE)["jobs"]
    assert {job_id: job.get("environment") for job_id, job in jobs.items()} == LIFECYCLE_DOMAINS


def test_secrets_never_cross_a_trust_domain() -> None:
    jobs = load(LIFECYCLE)["jobs"]
    for job_id, job in jobs.items():
        assert job_secrets(job) <= DOMAIN_SECRETS[job.get("environment")], job_id
    model_holders = {
        job_id for job_id, job in jobs.items() if "HUNTER_ISSUE_AGENT_EXECUTOR_MODEL_API_KEY" in job_secrets(job)
    }
    push_holders = {
        job_id for job_id, job in jobs.items() if "HUNTER_ISSUE_AGENT_PUBLISHER_PUSH_TOKEN" in job_secrets(job)
    }
    assert model_holders == {"execute"} and push_holders == {"publish"}
    fallback_key_holders = {
        job_id for job_id, job in jobs.items() if "HUNTER_ISSUE_AGENT_FALLBACK_HANDOFF_KEY" in job_secrets(job)
    }
    assert fallback_key_holders == {"execute-fallback"}
    # The read-only ruleset-observation credential is held by the publisher job alone, never by any other domain.
    hgcc_holders = {job_id for job_id, job in jobs.items() if "HUNTER_HGCC_READ_TOKEN" in job_secrets(job)}
    assert hgcc_holders == {"publish"}


@pytest.mark.parametrize("name", GOVERNED[1:])
def test_other_workflows_hold_no_role_secret(name: str) -> None:
    for job in load(name)["jobs"].values():
        assert job_secrets(job) <= DOMAIN_SECRETS[job.get("environment")]


def self_hosted_jobs(workflow: Mapping[str, Any]) -> set[str]:
    found = set()
    for job_id, job in workflow["jobs"].items():
        runs_on = job.get("runs-on")
        labels = runs_on if isinstance(runs_on, list) else [runs_on]
        if any(str(label) != "ubuntu-latest" for label in labels):
            found.add(job_id)
    return found


def test_only_the_admitted_fallback_runs_on_the_self_hosted_host() -> None:
    """ADR 0041 F1/F5: the persistent Mac runs one job, only in an owner-approved resume run, holding only X_FB."""

    workflow = load(LIFECYCLE)
    assert self_hosted_jobs(workflow) == {"execute-fallback"}
    job = workflow["jobs"]["execute-fallback"]
    assert job["runs-on"] == ["self-hosted", "macOS", "hunter-codex-fallback"]
    assert job["permissions"] == {"actions": "read"}  # the cross-run download of its own bound handoff only
    condition = str(job["if"])
    assert "inputs.stage == 'fallback'" in condition and "needs.resume-bind.result == 'success'" in condition
    assert job["needs"] == ["resume-bind"]  # never in the label run: no runner waits for the owner
    assert job["concurrency"] == {"group": "hunter-codex-fallback", "cancel-in-progress": False}
    assert job_secrets(job) == {"HUNTER_ISSUE_AGENT_FALLBACK_HANDOFF_KEY"}
    commands = " ".join(str(step.get("run", "")) for step in steps(job))
    assert "execute-fallback" in commands and "device" not in commands.lower()
    cleanup = next(step for step in steps(job) if "hunter-fallback/work" in str(step.get("run")))
    assert "always()" in cleanup["if"] and "steps.upload-checkpoint.outcome == 'success'" in cleanup["if"]
    assert "steps.upload-result.outcome == 'success'" in cleanup["if"]
    assert "WORKROOT_ID" in cleanup["run"] and "find " not in cleanup["run"]
    checkpoint = next(step for step in steps(job) if step.get("id") == "upload-checkpoint")
    assert checkpoint["with"]["path"] == "${{ runner.temp }}/checkpoint.sealed"
    assert list(steps(job)).index(checkpoint) < list(steps(job)).index(cleanup)


def test_fallback_mac_uses_preprovisioned_python_without_hosted_toolcache() -> None:
    job = load(LIFECYCLE)["jobs"]["execute-fallback"]
    job_steps = list(steps(job))
    assert not any(str(step.get("uses", "")).startswith("actions/setup-python@") for step in job_steps)
    runtime = next(step for step in job_steps if step.get("name") == "Verify provisioned macOS Python runtime")
    assert "/usr/local/bin/python3" in runtime["run"]
    assert "sys.version_info[:2] == (3, 11)" in runtime["run"]
    install = next(
        step for step in job_steps if step.get("name") == "Install pinned runtime into a per-run environment"
    )
    assert '/usr/local/bin/python3 -m venv "$RUNNER_TEMP/venv"' in install["run"]
    assert "requirements/ci-constraints.txt" in install["run"]


@pytest.mark.parametrize(
    "runs_on,expected",
    [
        ("ubuntu-latest", set()),
        (["ubuntu-latest"], set()),
        (["self-hosted", "macOS"], {"j"}),
        ("macos-latest", {"j"}),
        ("${{ inputs.runner }}", {"j"}),  # an expression is never a hosted runner by construction
    ],
)
def test_the_self_hosted_guard_classifies_every_runner_spelling(runs_on: object, expected: set[str]) -> None:
    assert self_hosted_jobs({"jobs": {"j": {"runs-on": runs_on}}}) == expected


def test_only_the_owner_label_decides_a_pending_fallback() -> None:
    """ADR 0041 F1: approval and rejection are explicit owner label events; nothing else records a decision."""

    jobs = load(LIFECYCLE)["jobs"]
    job = jobs["fallback-decision"]
    condition = str(job["if"])
    assert "github.actor == github.repository_owner" in condition and "github.event_name == 'issues'" in condition
    assert "hunter-codex-fallback-approve" in condition and "hunter-codex-fallback-reject" in condition
    assert job_secrets(job) == {"HUNTER_ISSUE_AGENT_STATE_SIGNING_KEY"}
    commands = [str(step.get("run", "")) for step in steps(job) if "run" in step]
    assert any("fallback-decision --event" in command for command in commands)
    holders = {
        job_id
        for job_id, other in jobs.items()
        if any("fallback-decision" in str(step.get("run", "")) for step in steps(other))
    }
    assert holders == {"fallback-decision"}


def test_role_tokens_are_minimal() -> None:
    jobs = load(LIFECYCLE)["jobs"]
    assert jobs["execute"]["permissions"] == {"actions": "read"}  # trusted provenance only; never model env
    assert jobs["validate"]["permissions"] == {"actions": "read"}
    assert set(jobs["publish"]["permissions"].values()) == {"read"}
    for job_id, domain in LIFECYCLE_DOMAINS.items():
        if domain == CONTROL:
            allowed_writes = {"contents", "actions"}
            if job_id == "authorize":
                allowed_writes.add("issues")  # publishes K_AUTH-signed dispatch comment only
            assert "write" not in {v for k, v in jobs[job_id]["permissions"].items() if k not in allowed_writes}


def test_knowledge_workflow_refuses_fork_origin_workflow_runs() -> None:
    job = load("hunter-issue-agent-knowledge.yml")["jobs"]["knowledge-ingest"]
    condition = str(job["if"])
    parsed_events = yaml.load((WORKFLOWS / "hunter-issue-agent-knowledge.yml").read_text(), Loader=yaml.BaseLoader)[
        "on"
    ]
    assert "pull_request_target" not in parsed_events
    assert "github.event_name == 'workflow_run'" in condition
    assert "github.event_name == 'schedule'" in condition
    assert parsed_events["schedule"] == [{"cron": "3,18,33,48 * * * *"}]
    assert "github.event_name == 'workflow_dispatch'" in condition
    assert "github.event.workflow_run.head_repository.full_name == github.repository" in condition


def test_knowledge_bootstrap_manual_gate_is_exact_and_owner_authenticated() -> None:
    workflow = load("hunter-issue-agent-knowledge.yml")
    condition = str(workflow["jobs"]["knowledge-ingest"]["if"])
    parsed = yaml.load((WORKFLOWS / "hunter-issue-agent-knowledge.yml").read_text(), Loader=yaml.BaseLoader)["on"]
    assert set(parsed) == {"workflow_dispatch", "workflow_run", "schedule"}
    assert set(parsed["workflow_dispatch"]["inputs"]) == {"pr", "replay_pr737", "expected_head", "expected_base"}
    # The existing lightweight evaluator has no array-index or numeric-order grammar.
    # Isolate the actual manual disjunct and common outer predicates; the automatic
    # disjuncts are covered by their own event and shell contracts.
    prefix = condition.split("((github.event_name == 'workflow_run'", 1)[0]
    manual = condition.rsplit("(github.event_name == 'workflow_dispatch' &&", 1)[1]
    condition = prefix + "(github.event_name == 'workflow_dispatch' &&" + manual.removesuffix(")")
    base = "b" * 40
    gh = {
        "ref": "refs/heads/main",
        "repository": "fafa33/Project-Hunter",
        "event_name": "workflow_dispatch",
        "run_attempt": 1,
        "actor": "fafa33",
        "triggering_actor": "fafa33",
        "actor_id": "34549283",
        "repository_owner_id": "34549283",
        "sha": base,
        "event": {"repository": {"owner": {"id": 34549283, "login": "fafa33"}}, "sender": {"id": 34549283}},
    }
    inputs = {"pr": 863, "expected_head": "a" * 40, "expected_base": base, "replay_pr737": False}
    assert evaluate(condition, {"github": gh, "inputs": inputs})
    for key, value in (
        ("actor_id", "999"),
        ("repository_owner_id", "999"),
        ("actor_id", ""),
        ("repository_owner_id", ""),
        ("event", {"repository": {"owner": {"id": 34549283}}, "sender": {"id": 999}}),
        ("event", {"repository": {"owner": {"id": 999}}, "sender": {"id": 34549283}}),
        ("run_attempt", 2),
        ("event_name", "schedule"),
        ("event_name", "workflow_run"),
        ("ref", "refs/heads/foreign"),
        ("repository", "foreign/Project-Hunter"),
    ):
        assert not evaluate(condition, {"github": gh | {key: value}, "inputs": inputs})
    assert not evaluate(
        condition, {"github": gh | {"actor_id": "", "repository_owner_id": "", "event": {}}, "inputs": inputs}
    )
    for key, value in (
        ("pr", 824),
        ("pr", 836),
        ("expected_head", ""),
        ("expected_base", "c" * 40),
        ("replay_pr737", True),
    ):
        assert not evaluate(condition, {"github": gh, "inputs": inputs | {key: value}})


def test_content_processing_jobs_run_exactly_control_sha() -> None:
    jobs = load(LIFECYCLE)["jobs"]
    for job_id in CONTENT_JOBS:
        checkouts = [s for s in steps(jobs[job_id]) if str(s.get("uses", "")).startswith("actions/checkout@")]
        assert len(checkouts) == 1, job_id
        assert checkouts[0]["with"]["ref"] in CONTROL_SHA_REFS, job_id


def test_every_lifecycle_job_goes_through_the_fail_closed_entry_point() -> None:
    for name in (LIFECYCLE, "hunter-issue-agent-reconcile.yml", "hunter-issue-agent-knowledge.yml"):
        workflow = load(name)
        for job_id, job in workflow["jobs"].items():
            if name == "hunter-issue-agent-knowledge.yml" and job_id == "canonicalization-wake":
                # This is not an execution entry point: only the exact, authority-free
                # native notification contract may take this branch.
                assert_b4_notification_only(workflow)
                continue
            if name == LIFECYCLE and job_id == "scope-admission":
                assert job.get("environment") is None
                assert job.get("permissions") == {}
                assert job_secrets(job) == set()
                assert any("scripts/hunter_issue_scope_admission.py" in str(step.get("run", "")) for step in steps(job))
                continue
            commands = [str(s["run"]) for s in steps(job) if "run" in s and "pip install" not in str(s["run"])]
            python = [c for c in commands if "python " in c]
            assert python and all("scripts/hunter_issue_agent_lifecycle.py" in c for c in python), job_id


def test_the_publisher_identity_is_the_code_write_policy_actor() -> None:
    """AT-47: the publication job is exactly the CODE_WRITE_POLICY Issue-agent publisher actor."""

    policy = json.loads((ROOT / "docs" / "CODE_WRITE_POLICY.json").read_text(encoding="utf-8"))
    actor = policy["code_write_paths"]["issue_agent_publisher"]["actor"]
    job = load(LIFECYCLE)["jobs"][actor["job"]]
    assert actor["workflow_path"] == f".github/workflows/{LIFECYCLE}"
    assert job["environment"] == actor["environment"]


# --- adversarial bypass fixtures (guard self-tests) -----------------------------------------------------


def workflow_with(step: Mapping[str, Any], **top: Any) -> dict[str, Any]:
    return {"permissions": {}, "jobs": {"j": {"permissions": {}, "steps": [step]}}, **top}


@pytest.mark.parametrize(
    "uses",
    [
        "actions/checkout@v7",
        "actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b",  # 39 hex
        "actions/checkout@3D3C42E5AAC5BA805825DA76410C181273BA90B1",  # not lowercase canonical
        "actions/checkout@main # 3d3c42e5aac5ba805825da76410c181273ba90b1",  # the SHA only in a comment
        "./.github/actions/local",
        "docker://alpine:3",
    ],
)
def test_an_unpinned_reference_is_refused(uses: str) -> None:
    assert unpinned_actions(workflow_with({"uses": uses})) == [uses]


def test_a_pinned_reference_with_a_version_comment_is_accepted() -> None:
    parsed = yaml.safe_load(
        "jobs:\n  j:\n    steps:\n      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1\n"
    )
    assert unpinned_actions(parsed) == []


@pytest.mark.parametrize(
    "permissions",
    [{"id-token": "write"}, {"id-token": "read"}, "write-all", "read-all"],
)
def test_any_id_token_or_blanket_grant_is_refused(permissions: object) -> None:
    workflow = {"permissions": {}, "jobs": {"j": {"permissions": permissions, "steps": []}}}
    assert id_token_grants(workflow) != []


def test_explicit_empty_and_scoped_grants_are_accepted() -> None:
    workflow = {"permissions": {}, "jobs": {"j": {"permissions": {"contents": "read"}, "steps": []}}}
    assert id_token_grants(workflow) == []


@pytest.mark.parametrize(
    "step",
    [
        {"uses": "actions/setup-python@" + "a" * 40, "with": {"cache": "pip"}},
        {"uses": "actions/setup-python@" + "a" * 40, "with": {"cache": ""}},
        {"uses": "actions/cache@" + "a" * 40},
        {"uses": "actions/cache/restore@" + "a" * 40},
    ],
)
def test_any_cache_is_refused(step: Mapping[str, Any]) -> None:
    assert caches(workflow_with(step)) != []


@pytest.mark.parametrize(
    "run",
    ["echo ${{ secrets.X }}", "echo ${{secrets.X}}", "curl -H 'a: ${{   secrets.X   }}'"],
)
def test_a_secret_interpolated_into_a_command_is_refused(run: str) -> None:
    assert secrets_in_run(workflow_with({"run": run})) == ["X"]


def test_a_secret_passed_through_step_env_is_accepted() -> None:
    assert secrets_in_run(workflow_with({"run": 'echo "$X" >/dev/null', "env": {"X": "${{ secrets.X }}"}})) == []


@pytest.mark.parametrize(
    "workflow",
    [
        workflow_with({"run": "true", "env": {"HUNTER_ISSUE_AGENT_WEBHOOK_URL": "x"}}),
        workflow_with({"run": "true", "env": {"URL": "${{ secrets.HUNTER_ISSUE_AGENT_PROVISIONING_URL }}"}}),
        workflow_with({"run": "true", "env": {"T": "${{ secrets.RAILWAY_TOKEN }}"}}),
        workflow_with({"run": "true", "env": {"U": "${{ vars.N8N_BASE_URL }}"}}),
        {"permissions": {}, "jobs": {"j": {"permissions": {}, "env": {"railway_api": "x"}, "steps": []}}},
    ],
)
def test_a_retired_client_by_any_route_is_refused(workflow: Mapping[str, Any]) -> None:
    assert retired_clients(workflow) != []


def test_prose_mentioning_the_retirement_is_not_a_client() -> None:
    """A comment or step name about the retirement is not a client (no false positive on documentation)."""

    workflow = workflow_with({"name": "Railway is retired (ADR 0037 D9)", "run": "echo no webhook"})
    assert retired_clients(workflow) == []


@pytest.mark.parametrize(
    "concurrency",
    [
        None,
        {"group": "g"},
        {"group": "g", "queue": "single"},
        {"group": "g", "queue": "max", "cancel-in-progress": True},
    ],
)
def test_a_cancelling_or_dropping_concurrency_is_refused(concurrency: object) -> None:
    assert not queued_concurrency({"concurrency": concurrency})


def test_resolve_finding_is_event_driven_for_pr_review_lifecycle() -> None:
    """DFF-053: review findings must refresh the visible resolve-finding gate without waiting for cron/manual dispatch."""
    document = load("hunter-issue-agent-reconcile.yml")
    triggers = next((value for key, value in document.items() if key is True or key == "on"), None)
    assert isinstance(triggers, dict)
    assert "pull_request_review" not in triggers
    assert "pull_request_review_comment" not in triggers
    assert "pull_request_target" not in triggers
    job = document["jobs"]["resolve-finding"]
    assert job["name"] == "resolve-finding"
    assert job["permissions"]["pull-requests"] == "write"
    assert job["permissions"]["actions"] == "read"
    assert "schedule" not in triggers and triggers["workflow_run"]["workflows"] == ["Hunter / Issue Agent Knowledge"]
    assert "github.event.workflow_run.run_attempt == 1" in job["if"]
    assert "scripts/hunter_issue_agent_lifecycle.py resolve-finding --native-event" in str(job["steps"])
    for name in ("reconcile", "remediate"):
        control_job = document["jobs"][name]
        assert "github.event_name == 'workflow_dispatch'" in control_job["if"]
        assert "github.repository == 'fafa33/Project-Hunter'" in control_job["if"]
        assert "github.ref == 'refs/heads/main'" in control_job["if"]
        checkout = next(
            step for step in control_job["steps"] if str(step.get("uses", "")).startswith("actions/checkout@")
        )
        assert checkout["with"] == {
            "repository": "fafa33/Project-Hunter",
            "ref": "${{ github.sha }}",
            "persist-credentials": False,
        }


def test_resolve_finding_publishes_scoped_reconcile_identity_without_dispatch() -> None:
    """Thread resolution emits identity only; trusted completion performs the wake-up."""
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    lifecycle = (root / "scripts/hunter_issue_agent_lifecycle.py").read_text()
    resolve_body = lifecycle.split("def cmd_resolve(", 1)[1].split("\ndef cmd_resume_bind(", 1)[0]
    assert 'github.dispatch("hunter-merge-readiness.yml"' not in resolve_body
    assert "_output(resolved_pr_numbers=" in resolve_body
    assert "explicit bounded recovery remains available" in resolve_body
    assert "resolved_proofs.append(proof)" in resolve_body
    workflow = (root / ".github/workflows/hunter-issue-agent-reconcile.yml").read_text()
    resolve_job = workflow.split("  resolve-finding:", 1)[1].split("    steps:", 1)[0]
    assert "actions: write" not in resolve_job


def test_executor_prepares_runner_owned_traversable_workroot(tmp_path: Path) -> None:
    """PR #520 run 39614695642: the runner cannot mkdir below a root-owned 0711 parent."""
    job = load(LIFECYCLE)["jobs"]["execute"]
    commands = [
        line.strip()
        for step in steps(job)
        for line in str(step.get("run", "")).splitlines()
        if line.strip().startswith("sudo install ")
    ]
    installs = [command for command in commands if shlex.split(command)[-1] == "/tmp/hunter-ia/execute"]
    assert len(installs) == 1, "executor workroot must be provisioned before runner-owned materialization"
    command = installs[0]
    words = shlex.split(command)
    assert "-o" in words and "-g" in words, "root install must explicitly hand ownership to the runner"
    destination = tmp_path / "execute"
    executable = command.removeprefix("sudo ").removesuffix("/tmp/hunter-ia/execute") + shlex.quote(str(destination))
    subprocess.run(["sh", "-eu", "-c", executable], check=True, capture_output=True)
    info = destination.stat()
    assert info.st_uid == os.getuid() and info.st_gid == os.getgid()
    mode = stat.S_IMODE(info.st_mode)
    assert mode == 0o711, "isolated UID needs traversal, but must not write/list the trusted workroot"
    (destination / "workspace").mkdir()


def test_authorize_serializes_shared_source_handling_prepare_commit() -> None:
    """Two different Issues must not authorize against the same shared ledger head."""
    job = load(LIFECYCLE)["jobs"]["authorize"]
    assert job["concurrency"] == {
        "group": "hunter-issue-agent-source-handling-authorize",
        "cancel-in-progress": False,
        "queue": "max",
    }
    assert "${{" not in job["concurrency"]["group"]


def test_hosted_executor_selects_governed_kilo_agent() -> None:
    """A model may answer successfully without editing unless the coding agent is explicitly selected."""
    job = load(LIFECYCLE)["jobs"]["execute"]
    invocation = next(str(step["run"]) for step in steps(job) if step.get("id") == "execute")
    assert '--model-argv /opt/hunter/node_modules/.bin/kilo run --model "$MODEL"' in invocation
    assert "--auto" not in invocation and "--yolo" not in invocation


# --- Issue #682: the resume path never runs `bind` (it has no issue) and the HGCC credential stays in one step ------


def evaluate(expression: str, context: Mapping[str, Any]) -> Any:
    """A small evaluator for the subset of GitHub Actions expressions the lifecycle workflow uses.

    Grammar: ``||``, ``&&``, ``==``/``!=`` (string, case-insensitive), ``!``, parentheses, ``'strings'``, ``always()``
    and dotted context lookups (an unknown path is the empty string). Truthiness follows GitHub: ``''`` and ``null`` are
    falsy, any other string (including ``'false'``) is truthy.
    """
    text = expression.strip()
    if text.startswith("${{") and text.endswith("}}"):
        text = text[3:-2].strip()
    tokens = re.findall(r"&&|\|\||==|!=|!|\(|\)|'[^']*'|[A-Za-z_][\w.\-]*\(\)|[A-Za-z_][\w.\-]*", text)
    position = 0

    def peek() -> str | None:
        return tokens[position] if position < len(tokens) else None

    def take() -> str:
        nonlocal position
        position += 1
        return tokens[position - 1]

    def truthy(value: Any) -> bool:
        return value not in ("", None, False, 0)

    def lookup(path: str) -> Any:
        value: Any = context
        for part in path.split("."):
            if not isinstance(value, Mapping) or part not in value:
                return ""
            value = value[part]
        return value

    def primary() -> Any:
        token = take()
        if token == "(":
            value = either()
            assert take() == ")"
            return value
        if token == "!":
            return not truthy(primary())
        if token.startswith("'"):
            return token[1:-1]
        if token == "always()":
            return True
        if token in ("true", "false"):
            return token == "true"
        return lookup(token)

    def comparison() -> Any:
        left = primary()
        if peek() in ("==", "!="):
            operator = take()
            right = primary()
            same = str("" if left is None else left).lower() == str("" if right is None else right).lower()
            return same if operator == "==" else not same
        return left

    def both() -> Any:
        value = comparison()
        while peek() == "&&":
            take()
            right = comparison()
            value = right if truthy(value) else value
        return value

    def either() -> Any:
        value = both()
        while peek() == "||":
            take()
            right = both()
            value = value if truthy(value) else right
        return value

    result = either()
    assert position == len(tokens), (expression, tokens[position:])
    return result


#: `bind`'s condition before the fix: it admitted a resume dispatch (authorize skipped, remediation input empty).
_PRE_FIX_BIND_IF = (
    "always() && (needs.authorize.result == 'success' || (needs.authorize.result == 'skipped' "
    "&& github.event_name == 'workflow_dispatch' && inputs.remediation_authorization == ''))"
)


def _resume(stage: str) -> dict[str, Any]:
    return {
        "github": {"event_name": "workflow_dispatch", "ref": "refs/heads/main"},
        "inputs": {"issue": "520", "stage": stage, "remediation_authorization": "", "nonce": "n"},
        "needs": {
            "authorize": {"result": "skipped", "outputs": {}},
            "resume-bind": {"result": "success"},
            "execute": {"result": "skipped"},
            "bind": {"result": "skipped", "outputs": {}},
            "validate": {"result": "success"},
            "record-validation": {"result": "success"},
        },
    }


_FRESH: dict[str, Any] = {
    "github": {"event_name": "issues", "event": {"label": {"name": "hunter-agent-execute"}}},
    "inputs": {},
    "needs": {
        "authorize": {"result": "success", "outputs": {"issue": "520"}},
        "execute": {"result": "success"},
        "bind": {"result": "success", "outputs": {"result_bound": "true"}},
        "validate": {"result": "success"},
        "record-validation": {"result": "success"},
        "resume-bind": {"result": "skipped"},
    },
}
_REMEDIATION: dict[str, Any] = {
    "github": {"event_name": "workflow_dispatch", "ref": "refs/heads/main"},
    "inputs": {"remediation_authorization": "authorization-id"},
    "needs": {"authorize": {"result": "success", "outputs": {"issue": "9", "remediation": "true"}}},
}


def test_the_evaluator_is_faithful_on_the_documented_subset() -> None:
    context = {"a": {"b": "X"}, "e": ""}
    assert evaluate("a.b == 'x'", context) is True  # case-insensitive, like GitHub
    assert evaluate("a.missing || a.b", context) == "X"
    assert evaluate("!e && (a.b != 'y')", context) is True
    assert not evaluate("e && a.b", context)
    assert evaluate("always()", {}) is True
    assert evaluate("'false'", {}) == "false"  # a non-empty string is truthy in GitHub expressions


def test_resume_dispatch_never_runs_bind_which_would_receive_an_empty_issue() -> None:
    jobs = load(LIFECYCLE)["jobs"]
    # The defect: the old condition admitted exactly a resume dispatch, so `bind` ran with `--issue ''`.
    for stage in ("validation", "publication"):
        assert evaluate(_PRE_FIX_BIND_IF, _resume(stage))
        assert not evaluate(jobs["bind"]["if"], _resume(stage)), stage
    # Legitimate flows keep their `bind`: a fresh label run and a remediation dispatch (authorize succeeded).
    assert evaluate(jobs["bind"]["if"], _FRESH)
    assert evaluate(jobs["bind"]["if"], _REMEDIATION)
    # A failed or skipped authorize never binds.
    failed = {**_FRESH, "needs": {**_FRESH["needs"], "authorize": {"result": "failure"}}}
    assert not evaluate(jobs["bind"]["if"], failed)


def job_runs(job: Mapping[str, Any], context: Mapping[str, Any]) -> bool:
    """GitHub semantics: without ``always()`` a job runs only if every job it needs succeeded, then its own ``if``."""
    condition = job.get("if")
    if condition is None or "always()" not in str(condition):
        needed = job.get("needs") or []
        needed = [needed] if isinstance(needed, str) else needed
        if any((context.get("needs") or {}).get(name, {}).get("result") != "success" for name in needed):
            return False
    return condition is None or bool(evaluate(str(condition), context))


def test_resume_still_runs_its_own_stages_and_every_job_that_runs_has_an_issue() -> None:
    jobs = load(LIFECYCLE)["jobs"]
    cases = {
        "validation": ("resume-bind", "validate", "record-validation", "finalize"),
        "publication": ("resume-bind", "publish", "record-validation", "finalize"),
    }
    for stage, must_run in cases.items():
        context = _resume(stage)
        for job_id in must_run:
            assert job_runs(jobs[job_id], context), (stage, job_id)
        for job_id, job in jobs.items():
            if not job_runs(job, context):
                continue  # the job does not run on this dispatch
            for step in steps(job):
                if '--issue "$ISSUE"' not in str(step.get("run", "")):
                    continue
                expression = (step.get("env") or {}).get("ISSUE") or (job.get("env") or {}).get("ISSUE")
                assert expression, (stage, job_id)
                assert evaluate(
                    str(expression), context
                ), f"{job_id} would run with an empty --issue on a {stage} resume"


def test_the_hgcc_credential_reaches_only_the_publish_step_and_never_the_push_or_signing_steps() -> None:
    publish = load(LIFECYCLE)["jobs"]["publish"]
    holders = [step for step in steps(publish) if "HUNTER_HGCC_READ_TOKEN" in (step.get("env") or {})]
    assert len(holders) == 1 and "lifecycle.py publish" in str(holders[0]["run"]).replace("\n", " ")
    assert holders[0]["env"]["HUNTER_HGCC_READ_TOKEN"] == "${{ secrets.HUNTER_HGCC_READ_TOKEN }}"
    for step in steps(publish):
        for value in (step.get("with") or {}).values():
            assert "HGCC" not in str(value)
    assert "HUNTER_HGCC_READ_TOKEN" not in str(publish.get("env", {}))


def test_knowledge_event_rejects_nonterminal_or_untrusted_sources_before_runner():
    workflow = load("hunter-issue-agent-knowledge.yml")
    assert workflow["permissions"] == {}
    assert set(workflow["jobs"]) == {"knowledge-ingest", "canonicalization-wake"}
    job = workflow["jobs"]["knowledge-ingest"]
    assert job["environment"] == "hunter-issue-agent-control"
    assert job["permissions"] == {"contents": "write", "actions": "read", "checks": "write", "pull-requests": "read"}
    expression = job["if"]
    assert "github.event.workflow_run.conclusion == 'success'" in expression
    assert "github.event.workflow_run.pull_requests[0].number > 0" in expression
    assert "github.event.workflow_run.pull_requests[1] == null" in expression
    assert "github.event.workflow_run.pull_requests[0].head.sha == github.event.workflow_run.head_sha" in expression
    assert "github.event.workflow_run.head_repository.full_name == github.repository" in expression
    assert set(workflow[True]["workflow_run"]["workflows"]) == {
        "Hunter Knowledge Learning",
        "Hunter Automatic Canonicalization",
        "Hunter / Trusted Preflight Upgrade",
    }
    assert "github.event.workflow_run.path == '.github/workflows/hunter-knowledge-learning.yml'" in expression
    assert "github.event.workflow_run.path == '.github/workflows/hunter-canonicalization-auto.yml'" in expression
    assert "github.event.workflow_run.run_attempt == 1" in expression
    assert "github.event_name == 'schedule'" in expression
    assert "github.event_name == 'workflow_dispatch'" in expression
    assert "github.repository == 'fafa33/Project-Hunter'" in expression
    assert "github.actor_id == github.repository_owner_id" in expression
    assert "github.event.sender.id == github.repository_owner_id" in expression
    assert "github.event.repository.owner.id == github.repository_owner_id" in expression
    assert "github.run_attempt == '1'" in expression
    assert "inputs.expected_base == github.sha" in expression
    assert expression.count("!inputs.expected_head && !inputs.expected_base") >= 2
    checkout = next(step for step in job["steps"] if step.get("name") == "Checkout trusted main")
    assert checkout["with"] == {"ref": "${{ github.sha }}", "persist-credentials": False}


def test_knowledge_install_uses_locked_wheels_and_offline_project_build():
    job = load("hunter-issue-agent-knowledge.yml")["jobs"]["knowledge-ingest"]
    install = next(step for step in steps(job) if step.get("name") == "Install pinned runtime")
    wheels, project = install["run"].strip().splitlines()
    assert "--require-hashes --only-binary=:all: -r requirements/trusted-preflight-lock.txt" in wheels
    assert "--no-index --no-deps --no-build-isolation ." in project


def assert_b4_notification_only(workflow: Mapping[str, Any]) -> None:
    """Closed finite contract: no alternate runner, inherited env, actions or command."""
    assert workflow.get("permissions") == {}
    assert "env" not in workflow and "defaults" not in workflow
    job = workflow["jobs"]["canonicalization-wake"]
    condition = (
        "github.event_name == 'workflow_run' && "
        "needs.knowledge-ingest.outputs.canonicalization_wake == 'true' && "
        "github.event.workflow_run.name == 'Hunter Automatic Canonicalization' && "
        "github.event.workflow_run.path == '.github/workflows/hunter-canonicalization-auto.yml' && "
        "github.event.workflow_run.conclusion == 'success' && "
        "github.event.workflow_run.run_attempt == 1 && github.run_attempt == 1 && "
        "github.event.workflow_run.head_repository.full_name == github.repository"
    )
    # No shell interpolation of untrusted data; exactly three numeric event IDs,
    # no credential reads, subprocess or checkout, one bounded Unix socket send,
    # and an exact durable acknowledgement. Any extra executable step is refused.
    notification = r"""/usr/bin/python3 - <<'PYWAKE'
import os, re, socket
parts = [os.environ["SOURCE_RUN"], os.environ["GITHUB_RUN_ID"], os.environ["GITHUB_RUN_ATTEMPT"]]
if not all(re.fullmatch(r"[1-9][0-9]{0,17}", p) for p in parts) or parts[2] != "1":
    raise SystemExit("invalid native wake identity")
with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
    client.settimeout(10)
    client.connect("/Users/Shared/hunter-canonicalization-wake/notify.sock")
    client.sendall((" ".join(parts) + "\n").encode("ascii"))
    client.shutdown(socket.SHUT_WR)
    if client.makefile("rb").readline(32) != b"ACCEPTED\n":
        raise SystemExit("owner Authority did not acknowledge durable wake")
PYWAKE
"""
    assert job == {
        "name": "canonicalization-wake-${{ github.event.workflow_run.id }}",
        "needs": "knowledge-ingest",
        "if": condition,
        "runs-on": ["self-hosted", "macOS", "hunter-reviewer"],
        "permissions": {},
        "timeout-minutes": 2,
        "steps": [
            {
                "name": "Notify existing owner Workspace Authority without credentials",
                "env": {"SOURCE_RUN": "${{ github.event.workflow_run.id }}"},
                "run": notification,
            }
        ],
    }


def test_b4_wake_job_is_notification_only() -> None:
    assert_b4_notification_only(load("hunter-issue-agent-knowledge.yml"))


@pytest.mark.parametrize(
    "mutation",
    [
        "write-permission",
        "ambient-token",
        "checkout",
        "writer-script",
        "extra-job-env",
        "workflow-env",
        "workflow-defaults",
        "missing-ingest",
        "untrusted-run",
        "replay-attempt",
        "network-socket",
        "forged-ack",
        "credential-read",
        "publication-command",
        "extra-action",
        "changed-run-identity",
        "unbounded-timeout",
    ],
)
def test_b4_wake_job_rejects_authority_or_contract_expansion(mutation: str) -> None:
    workflow = load("hunter-issue-agent-knowledge.yml")
    job = workflow["jobs"]["canonicalization-wake"]
    step = job["steps"][0]
    if mutation == "write-permission":
        job["permissions"] = {"contents": "write"}
    elif mutation == "ambient-token":
        step["env"]["GITHUB_TOKEN"] = "${{ github.token }}"
    elif mutation == "checkout":
        job["steps"].append({"uses": "actions/checkout@v4"})
    elif mutation == "writer-script":
        step["run"] += "python scripts/hunter_issue_agent_lifecycle.py publish\n"
    elif mutation == "extra-job-env":
        job["env"] = {"WRITER": "${{ vars.WRITER }}"}
    elif mutation == "workflow-env":
        workflow["env"] = {"GITHUB_TOKEN": "${{ github.token }}"}
    elif mutation == "workflow-defaults":
        workflow["defaults"] = {"run": {"shell": "custom {0}"}}
    elif mutation == "missing-ingest":
        job["needs"] = []
    elif mutation == "untrusted-run":
        job["if"] = job["if"].replace(
            "github.event.workflow_run.head_repository.full_name == github.repository", "true"
        )
    elif mutation == "replay-attempt":
        job["if"] = job["if"].replace("github.event.workflow_run.run_attempt == 1", "true")
    elif mutation == "network-socket":
        step["run"] = step["run"].replace("socket.AF_UNIX", "socket.AF_INET")
    elif mutation == "forged-ack":
        step["run"] = step["run"].replace('!= b"ACCEPTED\\n"', '== b"ACCEPTED\\n"')
    elif mutation == "credential-read":
        step["run"] = step["run"].replace("import os, re, socket", "import os, re, socket\nprint(os.environ)")
    elif mutation == "publication-command":
        step["run"] += "git push origin HEAD:main\n"
    elif mutation == "extra-action":
        job["steps"].append({"uses": "actions/github-script@v8"})
    elif mutation == "changed-run-identity":
        step["env"]["SOURCE_RUN"] = "${{ github.run_id }}"
    elif mutation == "unbounded-timeout":
        step["run"] = step["run"].replace("client.settimeout(10)", "client.settimeout(None)")
    else:
        raise AssertionError(mutation)
    assert workflow != load("hunter-issue-agent-knowledge.yml")
    with pytest.raises(AssertionError):
        assert_b4_notification_only(workflow)
