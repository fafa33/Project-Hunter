"""Bounded observation of existing CodeQL proof; recovery owns no new authority.

The required GitHub Actions CodeQL job remains non-success until its observation
verifies current processed evidence. Its pending step is diagnostic, not proof.
The existing trusted reconciler may reevaluate that job once per new native
proof. A workflow deadline is never a deadline on GitHub SARIF processing.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import time
from dataclasses import dataclass
from typing import Any, Protocol
from urllib.parse import urlencode

import hunter_github_transport as transport
from hunter_resolution_reconcile_ingress import _workflow_input_path

ACTIONS_APP = 15368
NATIVE_APP = 57789
WORKFLOW = ".github/workflows/codeql-default-setup-bridge.yml"
PENDING_STEP = "CodeQL evidence: pending"
SHA = re.compile(r"[0-9a-f]{40}")


class API(Protocol):
    def __call__(self, method: str, path: str, body: dict[str, Any] | None = None) -> Any: ...


@dataclass(frozen=True)
class Observation:
    state: str
    detail: str
    head: str = ""
    digest: str = ""
    bridge: dict[str, Any] | None = None


def _positive(value: Any) -> bool:
    return type(value) is int and value > 0


def _latest(checks: list[Any], app: int, head: str) -> dict[str, Any] | None:
    matching = [
        c
        for c in checks
        if isinstance(c, dict)
        and c.get("name") == "CodeQL"
        and c.get("head_sha") == head
        and (c.get("app") or {}).get("id") == app
        and _positive(c.get("id"))
    ]
    return max(matching, key=lambda c: c["id"]) if matching else None


def native_verdict(check: dict[str, Any] | None) -> tuple[str, str]:
    if check and check.get("status") == "completed":
        if check.get("conclusion") == "success":
            return "success", "Native CodeQL security policy succeeded"
        if check.get("conclusion") in {"failure", "timed_out", "action_required", "startup_failure"}:
            return "failure", "Native CodeQL security policy failed"
    return "pending", "Authenticated terminal native CodeQL success is not available"


def generated_configuration(
    api: API, repository: str, checks: list[Any], commits: list[str], number: int
) -> tuple[str, str, dict[str, Any] | None]:
    """Read the GitHub-generated producer with workflow-token Actions read.

    Default-setup configuration GET requires Administration read, unavailable to
    GITHUB_TOKEN. The complete generated run-attempt jobs list is the executable
    configured-category contract. Candidate-authored workflows cannot supply it.
    """
    references: dict[int, set[int]] = {}
    for check in checks:
        if (
            not isinstance(check, dict)
            or check.get("head_sha") not in commits
            or (check.get("app") or {}).get("id") != ACTIONS_APP
            or not re.fullmatch(r"Analyze \([a-z0-9-]+\)", str(check.get("name") or ""))
        ):
            continue
        match = re.fullmatch(
            rf"https://github\.com/{re.escape(repository)}/actions/runs/([1-9][0-9]*)/job/([1-9][0-9]*)",
            str(check.get("details_url") or ""),
        )
        if match:
            references.setdefault(int(match[1]), set()).add(int(match[2]))
    if not references or len(references) > 3:
        return "pending", "Generated CodeQL producer identity unavailable or exceeds bounded snapshot", None
    eligible = []
    for run_id in sorted(references, reverse=True):
        run = api("GET", f"actions/runs/{run_id}")
        if (
            run.get("id") == run_id
            and run.get("path") == "dynamic/github-code-scanning/codeql"
            and run.get("event") == "dynamic"
            and run.get("head_sha") in commits
            and (run.get("head_repository") or {}).get("full_name") == repository
            and _positive(run.get("run_attempt"))
        ):
            eligible.append(run)
    if not eligible:
        return "pending", "Authenticated generated CodeQL producer is missing", None
    run = max(eligible, key=lambda item: item["id"])
    if run.get("status") != "completed":
        return "pending", "CodeQL analysis execution is not complete", None
    if run.get("conclusion") in {"failure", "timed_out", "action_required", "startup_failure"}:
        return "failure", "CodeQL analysis execution failed", None
    if run.get("conclusion") != "success":
        return "pending", "Successful generated CodeQL execution is missing", None
    snapshot = api("GET", f"actions/runs/{run['id']}/attempts/{run['run_attempt']}/jobs?per_page=100")
    jobs = snapshot.get("jobs")
    if (
        not isinstance(jobs, list)
        or not jobs
        or len(jobs) > 100
        or type(snapshot.get("total_count")) is not int
        or snapshot["total_count"] != len(jobs)
    ):
        return "pending", "Generated CodeQL job snapshot is incomplete", None
    languages: list[str] = []
    identities: list[int] = []
    for job in jobs:
        if not isinstance(job, dict):
            return "pending", "Malformed generated CodeQL job", None
        match = re.fullmatch(r"Analyze \(([a-z0-9-]+)\)", str(job.get("name") or ""))
        if (
            not _positive(job.get("id"))
            or job.get("run_id") != run["id"]
            or job.get("run_attempt") != run["run_attempt"]
            or job.get("head_sha") != run["head_sha"]
        ):
            return "pending", "Generated CodeQL category/job identity is unavailable", None
        if not match:
            # GitHub includes externally published check runs in the generated
            # attempt's jobs list. Only the exact PR-bound knowledge receipt
            # is auxiliary; it cannot contribute a security category.
            receipt_name = f"Hunter Knowledge Receipt / PR #{number}"
            if (
                job.get("name") == receipt_name
                and job.get("steps") == []
                and any(
                    isinstance(check, dict)
                    and check.get("id") == job["id"]
                    and check.get("name") == receipt_name
                    and check.get("head_sha") == job["head_sha"] == commits[0]
                    and (check.get("app") or {}).get("id") == ACTIONS_APP
                    and check.get("external_id") == f"knowledge-receipt:v1:{number}:{commits[0]}"
                    and check.get("details_url") == f"https://github.com/{repository}/runs/{job['id']}"
                    for check in checks
                )
            ):
                continue
            return "pending", "Generated CodeQL category/job identity is unavailable", None
        if job.get("conclusion") in {"failure", "timed_out", "action_required", "startup_failure"}:
            return "failure", "CodeQL analysis execution failed", None
        if job.get("status") != "completed" or job.get("conclusion") != "success":
            return "pending", "Generated CodeQL analysis is not complete", None
        languages.append(match[1])
        identities.append(job["id"])
    if (
        len(set(languages)) != len(languages)
        or len(set(identities)) != len(identities)
        or not references[run["id"]].intersection(identities)
    ):
        return "pending", "Generated CodeQL category snapshot is ambiguous or stale", None
    return (
        "success",
        "Generated CodeQL category closure verified",
        {
            "languages": sorted(languages),
            "run": run["id"],
            "attempt": run["run_attempt"],
            "head": run["head_sha"],
            "jobs": sorted(identities),
        },
    )


def observe(api: API, number: int, *, repository: str, expected_head: str | None = None) -> Observation:
    head = ""
    bridge = None
    try:
        pr = api("GET", f"pulls/{number}")
        head = str(pr["head"]["sha"])
        if (
            not SHA.fullmatch(head)
            or (expected_head is not None and head != expected_head)
            or pr.get("state") != "open"
            or pr["head"]["repo"]["full_name"] != repository
            or pr["base"]["ref"] != "main"
        ):
            return Observation("pending", "PR identity is stale, foreign or unavailable", head)
        payload = api("GET", f"commits/{head}/check-runs?per_page=100&filter=latest")
        checks = payload["check_runs"]
        if not isinstance(checks, list) or payload.get("total_count", len(checks)) > 100:
            return Observation("pending", "CodeQL check evidence exceeds bounded snapshot", head)
        bridge = _latest(checks, ACTIONS_APP, head)
        native = _latest(checks, NATIVE_APP, head)
        native_state, native_detail = native_verdict(native)
        if native_state != "success":
            return Observation(native_state, native_detail, head, bridge=bridge)
        assert native is not None
        merge = str(pr.get("merge_commit_sha") or "")
        commits = [head] + ([merge] if SHA.fullmatch(merge) and merge != head else [])
        records: list[dict[str, Any]] = []
        languages: list[str] | None = None
        configuration: dict[str, Any] | None = None
        for ref in (f"refs/pull/{number}/head", f"refs/pull/{number}/merge"):
            for page in range(1, 6):
                query = urlencode({"ref": ref, "tool_name": "CodeQL", "per_page": 100, "page": page})
                batch = api("GET", f"code-scanning/analyses?{query}")
                if not isinstance(batch, list) or len(batch) > 100:
                    return Observation("pending", "Malformed CodeQL analysis snapshot", head, bridge=bridge)
                records.extend(
                    r
                    for r in batch
                    if isinstance(r, dict)
                    and r.get("commit_sha") in commits
                    and (r.get("tool") or {}).get("name") == "CodeQL"
                    and _positive(r.get("id"))
                )
                if len(batch) < 100:
                    break
            else:
                return Observation("pending", "CodeQL analysis history exceeds bounded pagination", head, bridge=bridge)
        if records:
            state, detail, configuration = generated_configuration(api, repository, checks, commits, number)
            if state != "success" or configuration is None:
                return Observation(state, detail, head, bridge=bridge)
            languages = configuration["languages"]
            candidates = []
            for commit in commits:
                selected: dict[str, dict[str, Any]] = {}
                for record in records:
                    match = re.fullmatch(r"/?language:([a-z0-9-]+)", str(record.get("category") or ""))
                    if record["commit_sha"] != commit or not match or match[1] not in languages:
                        continue
                    language = match[1]
                    if language not in selected or record["id"] > selected[language]["id"]:
                        selected[language] = record
                if selected:
                    candidates.append((max(r["id"] for r in selected.values()), commit, selected))
            if candidates:
                _, commit, selected = max(candidates, key=lambda item: item[0])
                if any(r.get("error") for r in selected.values()):
                    return Observation("failure", "CodeQL analysis reported an execution error", head, bridge=bridge)
                if set(selected) == set(languages) and all(_positive(r.get("rules_count")) for r in selected.values()):
                    evidence = {
                        "head": head,
                        "analyzed_commit": commit,
                        "native_check": native["id"],
                        "analysis_ids": sorted(r["id"] for r in selected.values()),
                        "languages": sorted(languages),
                        "generated_configuration": configuration,
                    }
                    digest = hashlib.sha256(json.dumps(evidence, sort_keys=True).encode()).hexdigest()
                    return Observation(
                        "success", "All configured exact-head CodeQL analyses processed", head, digest, bridge
                    )
        return Observation("pending", "Configured CodeQL categories are not all processed", head, bridge=bridge)
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
        transport.GitHubRequestError,
        transport.RequestDeadlineExceeded,
    ) as error:
        return Observation(
            "pending", f"CodeQL infrastructure/evidence unavailable ({type(error).__name__})", head, bridge=bridge
        )


def _job_identity(api: API, repository: str, evidence: Observation) -> tuple[dict[str, Any], dict[str, Any]] | None:
    bridge = evidence.bridge
    if not bridge or bridge.get("status") != "completed" or bridge.get("conclusion") != "failure":
        return None
    match = re.fullmatch(
        rf"https://github\.com/{re.escape(repository)}/actions/runs/([1-9][0-9]*)/job/([1-9][0-9]*)",
        str(bridge.get("details_url") or ""),
    )
    if not match:
        return None
    run = api("GET", f"actions/runs/{match[1]}")
    job = api("GET", f"actions/jobs/{match[2]}")
    if (
        run.get("id") != int(match[1])
        or job.get("id") != int(match[2])
        or run.get("event") != "pull_request"
        or run.get("path") != WORKFLOW
        or run.get("head_sha") != evidence.head
        or (run.get("head_repository") or {}).get("full_name") != repository
        or run.get("status") != "completed"
        or run.get("conclusion") != "failure"
        or not _positive(run.get("run_attempt"))
        or job.get("run_id") != run.get("id")
        or job.get("run_attempt") != run.get("run_attempt")
        or job.get("name") != "CodeQL"
        or job.get("status") != "completed"
        or job.get("conclusion") != "failure"
    ):
        return None
    return run, job


def pending_bridge(api: API, repository: str, evidence: Observation) -> bool:
    """Only the documented failed observation step is a transient bridge wait."""
    try:
        pair = _job_identity(api, repository, evidence)
        return bool(
            pair
            and any(
                step.get("name") == PENDING_STEP and step.get("conclusion") == "failure"
                for step in pair[1].get("steps", [])
                if isinstance(step, dict)
            )
        )
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
        transport.GitHubRequestError,
        transport.RequestDeadlineExceeded,
    ):
        return False


def recover(api: API, number: int, *, repository: str, expected_head: str | None = None) -> str:
    # Completed/unrelated candidates do not poll analysis processing history.
    if expected_head and SHA.fullmatch(expected_head):
        try:
            snapshot = api("GET", f"commits/{expected_head}/check-runs?per_page=100&filter=latest")
            previous = _latest(snapshot["check_runs"], ACTIONS_APP, expected_head)
            if previous and previous.get("status") == "completed" and previous.get("conclusion") == "success":
                return "complete"
            # A non-successful native scan cannot authorize recovery. Use the same exact-HEAD
            # snapshot the full observation would consume, and keep the live PR rebind on success paths.
            native = _latest(snapshot["check_runs"], NATIVE_APP, expected_head)
            native_state, _ = native_verdict(native)
            if native_state != "success":
                return "waiting"
        except (
            OSError,
            ValueError,
            KeyError,
            TypeError,
            AttributeError,
            transport.GitHubRequestError,
            transport.RequestDeadlineExceeded,
        ):
            return "waiting"
        original_api = api

        def cached_api(method: str, path: str, body: dict[str, Any] | None = None) -> Any:
            if method == "GET" and path == f"commits/{expected_head}/check-runs?per_page=100&filter=latest":
                return snapshot
            return original_api(method, path, body)

        api = cached_api
    evidence = observe(api, number, repository=repository, expected_head=expected_head)
    if evidence.state != "success":
        return "waiting"
    try:
        pair = _job_identity(api, repository, evidence)
        if pair is None:
            return "waiting"
        run, job = pair
        if not any(
            isinstance(step, dict) and step.get("name") == PENDING_STEP and step.get("conclusion") == "failure"
            for step in job.get("steps", [])
        ):
            return "waiting"
        # Combined status returns latest state per context, not append-only history.
        # One context per source run bounds storage; its proof digest is diagnostic.
        context = f"hunter-codeql-recovery/{run['id']}"
        markers = []
        for page in range(1, 4):
            snapshot = api("GET", f"commits/{evidence.head}/status?per_page=100&page={page}")
            batch = snapshot["statuses"]
            if not isinstance(batch, list) or not isinstance(snapshot.get("total_count"), int):
                return "waiting"
            markers.extend(batch)
            if len(markers) >= snapshot["total_count"]:
                break
        else:
            return "waiting"
        marker = next(
            (
                m
                for m in markers
                if isinstance(m, dict)
                and m.get("context") == context
                and (m.get("creator") or {}).get("login") == "github-actions[bot]"
            ),
            None,
        )
        if marker:
            binding = re.fullmatch(r"attempt=([1-9][0-9]*);proof=([0-9a-f]{64})", str(marker.get("description") or ""))
            if binding is None:
                return "waiting"
            if binding[2] == evidence.digest:
                # A completed dispatch or an advanced source attempt consumed this
                # proof. An unacknowledged intent on the original terminal attempt
                # may resume after interruption without retrying an executed job.
                if marker.get("state") == "success" or run["run_attempt"] > int(binding[1]):
                    return "unchanged"
                if marker.get("state") != "pending" or run["run_attempt"] != int(binding[1]):
                    return "waiting"
            elif not (
                (marker.get("state") == "pending" and run["run_attempt"] == int(binding[1]))
                or (marker.get("state") in {"pending", "success"} and run["run_attempt"] == int(binding[1]) + 1)
            ):
                # A stale prior marker cannot authorize another dispatch after
                # its source attempt already advanced beyond that one recovery.
                return "waiting"
        elif run["run_attempt"] != 1:
            # Missing combined status is not proof of no earlier dispatch.
            # Fresh automatic runs start at attempt one; later attempts require
            # the matching durable recovery lineage to become observable.
            return "waiting"
        latest = api("GET", f"pulls/{number}")
        if latest["head"]["sha"] != evidence.head or latest.get("state") != "open":
            return "stale"
        intent = {
            "state": "pending",
            "context": context,
            "description": f"attempt={run['run_attempt']};proof={evidence.digest}",
        }
        api("POST", f"statuses/{evidence.head}", intent)
        if api("GET", f"pulls/{number}")["head"]["sha"] != evidence.head:
            return "stale"
        api("POST", f"actions/jobs/{job['id']}/rerun")
        api("POST", f"statuses/{evidence.head}", {**intent, "state": "success"})
        return "requested"
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
        transport.GitHubRequestError,
        transport.RequestDeadlineExceeded,
    ):
        return "waiting"


def observe_with_wait(
    api: API, number: int, *, repository: str, expected_head: str | None, attempts: int
) -> Observation:
    """Bound initial observation latency; retain fail-closed recovery on exhaustion."""
    result = observe(api, number, repository=repository, expected_head=expected_head)
    for _ in range(attempts - 1):
        if result.state != "pending":
            break
        time.sleep(20)
        result = observe(api, number, repository=repository, expected_head=expected_head)
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repository", default=os.environ.get("GH_REPO") or os.environ.get("GITHUB_REPOSITORY"))
    parser.add_argument("--pr", required=True, type=int)
    parser.add_argument("--head")
    parser.add_argument("--recover", action="store_true")
    parser.add_argument("--core-reserve", type=int, default=0, help="Capacity protected from optional recovery reads")
    parser.add_argument("--github-output", action="store_true")
    parser.add_argument("--wait", action="store_true", help="Bounded initial observation window")
    args = parser.parse_args(argv)
    if not 0 <= args.core_reserve <= 100 or (args.core_reserve and not args.recover):
        parser.error("--core-reserve must be 0..100 and is only for the optional recovery lane")
    if not args.repository or not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", args.repository) or args.pr <= 0:
        parser.error("canonical repository and positive PR identity required")
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if not token:
        parser.error("workflow-scoped GitHub authentication required")

    deadline = time.monotonic() + (220 if args.wait and not args.recover else 60)
    mutation_started = False

    def api(method: str, path: str, body: dict[str, Any] | None = None) -> Any:
        nonlocal mutation_started
        if method != "GET":
            mutation_started = True
        reserve = args.core_reserve if method == "GET" and not mutation_started else 0
        with transport.request_deadline(deadline):
            return transport.request_rest_json(
                url=f"https://api.github.com/repos/{args.repository}/{path}",
                method=method,
                headers={},
                data=json.dumps(body).encode() if body is not None else None,
                token=token,
                what="observe/recover exact-head CodeQL",
                policy=transport.RetryPolicy(attempts=1),
                core_reserve=reserve,
            )

    if args.recover:
        if os.environ.get("GITHUB_REF") != "refs/heads/main":
            parser.error("CodeQL recovery executes only in the trusted main reconciler")
        print(recover(api, args.pr, repository=args.repository, expected_head=args.head))
        return 0
    result = observe_with_wait(
        api, args.pr, repository=args.repository, expected_head=args.head, attempts=8 if args.wait else 1
    )
    print(f"CodeQL {result.state}: {result.detail}")
    if args.github_output:
        try:
            output = os.environ.get("GITHUB_OUTPUT")
            if not output:
                raise ValueError("GITHUB_OUTPUT is required")
            target = _workflow_input_path(output, "GITHUB_OUTPUT")
            with target.open("a", encoding="utf-8") as handle:
                handle.write(f"state={result.state}\n")
        except (ValueError, OSError) as error:
            parser.error(f"INFRA_PROVISIONING_FAILURE: invalid runner output boundary ({error})")
        return 0
    return {"success": 0, "pending": 75, "failure": 1}[result.state]


if __name__ == "__main__":
    raise SystemExit(main())
