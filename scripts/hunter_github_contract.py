"""HGCC-1: read-only GitHub contract observation for the existing agent push boundary.

No check-run, commit status, workflow, or merge authority is created here.
"""

from __future__ import annotations

import json
import subprocess
import sys
from collections.abc import Callable
from typing import Any

#: Every refusal the observation can report. A caller that runs the observer in a subprocess reports only these (or
#: ``UNCLASSIFIED``), never free-form output.
REFUSAL_REASONS: tuple[str, ...] = (
    "Authenticated GitHub ruleset observer required",
    "GitHub contract API unavailable or access denied",
    "Invalid repository identity",
    "Malformed GitHub ruleset list",
    "Malformed GitHub ruleset summary",
    "GitHub ruleset pagination exceeded safe bound",
    "No active GitHub rulesets observed",
    "Malformed GitHub ruleset identity",
    "Malformed GitHub ruleset detail",
    "GitHub active ruleset changed or cannot be authenticated",
    "Missing or malformed GitHub ruleset bypass actors",
)
#: Reasons that say nothing definitive about the repository contract: an outage, an unusable session or a denied
#: read can be transient, so a publisher that sees one stays within its bounded resume budget.
UNDETERMINED_REASONS: tuple[str, ...] = (
    "Authenticated GitHub ruleset observer required",
    "GitHub contract API unavailable or access denied",
)
#: Every other reason is a definitive verdict on data the observer actually received (malformed, empty, or without
#: ``bypass_actors``). Repeating the same read with the same credential and code cannot change it.
DEFINITIVE_REASONS: tuple[str, ...] = tuple(r for r in REFUSAL_REASONS if r not in UNDETERMINED_REASONS)


def github_get(path: str) -> Any:
    # `gh api` without credentials can return anonymously cached ruleset data.
    # Require an authenticated CLI session before trusting the live contract.
    credential = subprocess.run(("gh", "auth", "token"), capture_output=True, text=True, check=False, timeout=10)
    if credential.returncode or not credential.stdout.strip():
        raise ValueError("Authenticated GitHub ruleset observer required")
    result = subprocess.run(("gh", "api", path), capture_output=True, text=True, check=False, timeout=20)
    if result.returncode:
        raise ValueError("GitHub contract API unavailable or access denied")
    return json.loads(result.stdout)


def observe_contract(
    repository: str, *, get: Callable[[str], Any] = github_get, require_current_details: bool = False
) -> dict[str, Any]:
    if len(repository.split("/")) != 2 or not all(repository.split("/")):
        raise ValueError("Invalid repository identity")
    rulesets: list[Any] = []
    for page in range(1, 1001):
        batch = get(f"repos/{repository}/rulesets?includes_parents=true&per_page=100&page={page}")
        if not isinstance(batch, list):
            raise ValueError("Malformed GitHub ruleset list")
        for item in batch:
            if (
                not isinstance(item, dict)
                or item.get("enforcement") not in {"active", "disabled", "evaluate"}
                or type(item.get("id")) is not int
            ):
                raise ValueError("Malformed GitHub ruleset summary")
        rulesets.extend(batch)
        if len(batch) < 100:
            break
    else:
        raise ValueError("GitHub ruleset pagination exceeded safe bound")
    active = [item for item in rulesets if item["enforcement"] == "active"]
    if not active:
        raise ValueError("No active GitHub rulesets observed")
    observations = []
    for item in active:
        ruleset_id = item.get("id")
        if not isinstance(ruleset_id, int):
            raise ValueError("Malformed GitHub ruleset identity")
        detail = get(f"repos/{repository}/rulesets/{ruleset_id}")
        if not isinstance(detail, dict) or not isinstance(detail.get("rules"), list):
            raise ValueError("Malformed GitHub ruleset detail")
        if require_current_details and (detail.get("id") != ruleset_id or detail.get("enforcement") != "active"):
            raise ValueError("GitHub active ruleset changed or cannot be authenticated")
        if not isinstance(detail.get("bypass_actors"), list):
            raise ValueError("Missing or malformed GitHub ruleset bypass actors")
        observations.append(
            {
                "id": ruleset_id,
                "name": detail.get("name"),
                "target": detail.get("target"),
                "conditions": detail.get("conditions"),
                "rules": detail["rules"],
                "bypass_actors": detail["bypass_actors"],
            }
        )
    return {"schema": "hgcc-1/v1", "repository": repository, "rulesets": observations}


def main() -> int:
    if len(sys.argv) != 2:
        print("usage: hunter_github_contract.py OWNER/REPO", file=sys.stderr)
        return 2
    try:
        contract = observe_contract(sys.argv[1])
    except (ValueError, OSError, subprocess.TimeoutExpired, json.JSONDecodeError) as exc:
        print(f"[HGCC-1] INDETERMINATE: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(contract, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())


def _applies_to_ref(ruleset: dict[str, Any], ref: str) -> bool:
    """Fail closed on unknown ruleset conditions; support explicit GitHub ref patterns."""
    from fnmatch import fnmatchcase

    if ruleset.get("target") != "branch":
        return False
    conditions = ruleset.get("conditions")
    if not isinstance(conditions, dict) or set(conditions) != {"ref_name"}:
        raise ValueError("Unsupported ruleset conditions")
    names = conditions["ref_name"]
    if (
        not isinstance(names, dict)
        or not isinstance(names.get("include"), list)
        or not isinstance(names.get("exclude"), list)
    ):
        raise ValueError("Malformed ruleset ref conditions")
    if not all(isinstance(x, str) for x in names["include"] + names["exclude"]):
        raise ValueError("Malformed ruleset ref pattern")

    def matches(pattern: str) -> bool:
        if pattern == "~ALL":
            return True
        if pattern == "~DEFAULT_BRANCH":
            return ref == "refs/heads/main"
        if pattern.startswith("~"):
            raise ValueError("Unsupported GitHub ruleset ref selector")
        normalized = pattern if pattern.startswith("refs/heads/") else f"refs/heads/{pattern}"
        return fnmatchcase(ref, normalized)

    return any(matches(x) for x in names["include"]) and not any(matches(x) for x in names["exclude"])


def required_checks(contract: dict[str, Any], *, target_ref: str | None = None) -> dict[str, int | None]:
    """Extract required contexts and their GitHub App IDs; reject conflicts."""
    result: dict[str, int | None] = {}
    for ruleset in contract["rulesets"]:
        if target_ref is not None and not _applies_to_ref(ruleset, target_ref):
            continue
        if target_ref is not None:
            bypass = ruleset.get("bypass_actors")
            if not isinstance(bypass, list) or bypass:
                raise ValueError("Applicable ruleset bypass actors must be explicitly empty")
        for rule in ruleset["rules"]:
            if rule.get("type") != "required_status_checks":
                continue
            entries = (rule.get("parameters") or {}).get("required_status_checks")
            if not isinstance(entries, list):
                raise ValueError("Malformed required checks contract")
            for entry in entries:
                if not isinstance(entry, dict) or not isinstance(entry.get("context"), str):
                    raise ValueError("Malformed required check identity")
                name, app_id = entry["context"], entry.get("integration_id")
                if app_id is not None and (type(app_id) is not int or app_id <= 0):
                    raise ValueError("Malformed required check app identity")
                if name in result and result[name] != app_id:
                    raise ValueError("Conflicting required check publishers")
                result[name] = app_id
    return result


def native_codeql_required(contract: dict[str, Any], *, target_ref: str) -> bool:
    """Observe the native CodeQL rule; it is not a commit-status context.

    Require at least the existing high-alert/error protection, never treat an
    unknown/malformed rule or bypass as equivalent. The same native security
    check must then succeed on the exact candidate by the consumer.
    """
    required = False
    for ruleset in contract["rulesets"]:
        if not _applies_to_ref(ruleset, target_ref):
            continue
        if ruleset.get("bypass_actors") != []:
            raise ValueError("Applicable ruleset bypass actors must be explicitly empty")
        for rule in ruleset["rules"]:
            if rule.get("type") != "code_scanning":
                continue
            tools = (rule.get("parameters") or {}).get("code_scanning_tools")
            if not isinstance(tools, list) or not all(isinstance(tool, dict) for tool in tools):
                raise ValueError("Malformed native code-scanning contract")
            for tool in tools:
                if tool.get("tool") == "CodeQL":
                    required |= tool.get("security_alerts_threshold") in (
                        "high_or_higher",
                        "medium_or_higher",
                        "all",
                    ) and tool.get("alerts_threshold") in ("errors", "errors_and_warnings", "all")
    return required


def verify_required_checks(
    contract: dict[str, Any],
    runs: list[dict[str, Any]],
    *,
    target_ref: str | None = None,
    statuses: list[dict[str, Any]] | None = None,
    exclude_context: str | None = None,
    expected_head: str | None = None,
    pending_publication_id: int | None = None,
    readiness_provenance: Callable[[dict[str, Any], int], bool] | None = None,
) -> tuple[bool, str]:
    """Evaluate the latest exact-head result from each required publisher."""
    checks = required_checks(contract, target_ref=target_ref)
    if exclude_context is not None:
        checks.pop(exclude_context, None)
    if not checks:
        return False, "No independent required checks found in effective contract"
    for name, app_id in checks.items():
        named = [
            run
            for run in runs
            if run.get("name") == name and (expected_head is None or run.get("head_sha") == expected_head)
        ]
        matches = [
            run
            for run in named
            if app_id is None or (isinstance(run.get("app"), dict) and run["app"].get("id") == app_id)
        ]
        # This context is published by a specific trusted controller, not an
        # arbitrary check from the same GitHub Actions App.
        official_readiness = name == "Hunter Merge Readiness" and app_id is not None
        status_matches = [item for item in (statuses or []) if item.get("context") == name]
        if matches:
            if any(type(r.get("id")) is not int or r["id"] <= 0 for r in matches):
                return False, f"Required check identity malformed: {name}"
            latest_id = max(r["id"] for r in matches)
            latest = [r for r in matches if r["id"] == latest_id]
            if len(latest) != 1:
                return False, f"Required check identity ambiguous: {name}"
            if latest[0].get("status") != "completed" or latest[0].get("conclusion") != "success":
                return False, f"Required check not successful: {name}"
            if not status_matches and not official_readiness:
                continue
        if named and not matches and not official_readiness:
            return False, f"Required check publisher mismatch: {name}"
        if not status_matches:
            return False, f"Required check missing: {name}"
        if any(type(item.get("id")) is not int or item["id"] <= 0 for item in status_matches):
            return False, f"Required commit-status identity malformed: {name}"
        latest_id = max(item["id"] for item in status_matches)
        latest = [item for item in status_matches if item["id"] == latest_id]
        if official_readiness and pending_publication_id is not None:
            if len(latest) != 1 or latest_id != pending_publication_id or latest[0].get("state") != "pending":
                return False, "Readiness publication changed during validation"
        elif len(latest) != 1 or latest[0].get("state") != "success":
            return False, f"Required commit status not successful or ambiguous: {name}"
        if (
            app_id is not None
            and (not matches or official_readiness)
            and not (
                official_readiness
                and expected_head is not None
                and readiness_provenance is not None
                and readiness_provenance(latest[0], app_id)
            )
        ):
            return False, f"Required status publisher App identity unverifiable: {name}"
    return True, "Required checks and publisher identities verified"
