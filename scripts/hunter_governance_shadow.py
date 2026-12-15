from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
from typing import Any

import hunter_github_transport as transport
import hunter_merge_readiness_v2 as readiness

DOMAINS = ("governance", "candidate-admission", "merge-readiness", "review-orchestration", "reviewer-collection")


def get_json(repo: str, token: str, path: str) -> Any:
    return transport.request_rest_json(
        url=f"https://api.github.com/repos/{repo}/{path}",
        method="GET",
        headers={},
        data=None,
        token=token,
        what=f"shadow GET {path}",
    )


def snapshot(repo: str, token: str, pr_number: int) -> dict[str, Any]:
    pr = get_json(repo, token, f"pulls/{pr_number}")
    if not isinstance(pr, dict):
        raise ValueError("malformed pull request")
    head = str((pr.get("head") or {}).get("sha") or "").strip()
    if not head:
        raise ValueError("missing head sha")
    checks = get_json(repo, token, f"commits/{head}/check-runs?per_page=100")
    try:
        statuses = transport.read_stable_commit_statuses(lambda path: get_json(repo, token, path), head, page_cap=30)
        statuses_available = True
    except (ValueError, transport.GitHubRequestError):
        statuses = []
        statuses_available = False
    reviews = get_json(repo, token, f"pulls/{pr_number}/reviews?per_page=100")
    return {
        "pr_number": pr_number,
        "head_sha": head,
        "draft": bool(pr.get("draft")),
        "mergeable": pr.get("mergeable"),
        "checks": (checks or {}).get("check_runs", []) if isinstance(checks, dict) else [],
        "statuses": statuses,
        "statuses_available": statuses_available,
        "reviews": reviews if isinstance(reviews, list) else [],
    }


def _latest_status(statuses: list[dict[str, Any]], context: str) -> dict[str, Any] | None:
    matching = [s for s in statuses if str(s.get("context") or "") == context]
    return max(matching, key=lambda s: int(s.get("id") or 0)) if matching else None


def project(snap: dict[str, Any]) -> dict[str, dict[str, Any]]:
    head = snap["head_sha"]
    base = {"head_sha": head, "draft": snap["draft"], "mergeable": snap["mergeable"]}
    result = {domain: dict(base, domain=domain, semantic_state="UNKNOWN") for domain in DOMAINS}

    if not snap.get("statuses_available", True):
        return result

    legacy = _latest_status(snap["statuses"], readiness.CONTEXT)
    governance = _latest_status(snap["statuses"], readiness.GOVERNANCE_CONTEXT)
    # Reuses the statuses already fetched above -- never a second network call -- the same way
    # hunter_candidate_admission.ready_checks() does (Copilot F6, PR #737). A snapshot lacking a
    # PR number (this script's own narrower test fixtures) leaves the dataclass's own pending
    # default in place, consistent with "remains UNKNOWN" rather than fabricating a verdict.
    pr_number = snap.get("pr_number")
    extra = (
        {"knowledge_receipt": readiness.knowledge_receipt_verdict_from_checks(snap["checks"], pr_number, head)}
        if isinstance(pr_number, int)
        else {}
    )
    successor = readiness.evaluate(
        readiness.StaticReadinessObservation(
            draft=bool(snap["draft"]),
            mergeable=snap["mergeable"],
            **extra,
            # A Draft decision terminates before review authority is consulted.
            # Non-Draft semantic parity remains UNKNOWN until exact-head review
            # authority and review-thread facts are added to the snapshot.
            review_authority=("success", "shadow-placeholder"),
            check_runs=tuple(snap["checks"]),
            governance_status=governance,
        )
    )
    if snap["draft"] and legacy is not None:
        result["merge-readiness"] = {
            **base,
            "domain": "merge-readiness",
            "semantic_state": "COMPARED",
            "legacy_state": str(legacy.get("state") or ""),
            "successor_state": successor.state,
            "parity": str(legacy.get("state") or "") == successor.state,
        }
    return result


def compare_live_readiness(repo: str, token: str, pr_number: int, snap: dict[str, Any]) -> dict[str, Any]:
    """Read-only exact-head parity for non-Draft rollout observations."""
    legacy = _latest_status(snap["statuses"], readiness.CONTEXT)
    base = {
        "head_sha": snap["head_sha"],
        "draft": snap["draft"],
        "mergeable": snap["mergeable"],
        "domain": "merge-readiness",
    }
    if not snap.get("statuses_available", True):
        return {**base, "semantic_state": "UNKNOWN", "reason": "exact-head status history unavailable"}
    if legacy is None:
        return {**base, "semantic_state": "UNKNOWN", "reason": "legacy readiness status missing"}
    previous_repo, previous_token = readiness.REPO, readiness.TOKEN
    try:
        readiness.REPO, readiness.TOKEN = repo, token
        live = readiness.decide(pr_number)
    finally:
        readiness.REPO, readiness.TOKEN = previous_repo, previous_token
    if live is None:
        return {**base, "semantic_state": "UNKNOWN", "reason": "PR no longer open"}
    live_head, successor = live
    if live_head != snap["head_sha"]:
        return {
            **base,
            "semantic_state": "UNKNOWN",
            "reason": "head changed during shadow comparison",
            "observed_live_head": live_head,
        }
    # `decide()` binds its result to the HEAD from its first PR read. Re-read
    # after every live readiness fact has been evaluated so a concurrent push
    # cannot mix PR-scoped review facts from a new HEAD with old-head checks.
    final_pr = get_json(repo, token, f"pulls/{pr_number}")
    final_head = str((final_pr.get("head") or {}).get("sha") or "").strip() if isinstance(final_pr, dict) else ""
    if final_head != snap["head_sha"]:
        return {
            **base,
            "semantic_state": "UNKNOWN",
            "reason": "head changed during shadow comparison",
            "observed_live_head": final_head,
        }
    legacy_state = str(legacy.get("state") or "")
    return {
        **base,
        "semantic_state": "COMPARED",
        "legacy_state": legacy_state,
        "successor_state": successor.state,
        "successor_description": successor.description,
        "parity": legacy_state == successor.state,
        "false_ready": legacy_state == "success" and successor.state != "success",
        "missed_blocker": successor.state == "failure" and legacy_state != "failure",
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--repository", required=True)
    ap.add_argument("--pr", required=True, type=int)
    ap.add_argument("--generation", required=True, type=int)
    args = ap.parse_args()
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or ""
    snap = snapshot(args.repository, token, args.pr)
    canonical = json.dumps(snap, sort_keys=True, separators=(",", ":")).encode()
    projections = project(snap)
    if not snap["draft"]:
        projections["merge-readiness"] = compare_live_readiness(args.repository, token, args.pr, snap)
    record = {
        "schema": "hunter.governance-shadow-observation.v1",
        "authoritative": False,
        "generation": args.generation,
        "head_sha": snap["head_sha"],
        "input_digest": hashlib.sha256(canonical).hexdigest(),
        "domains": projections,
        "semantic_parity_claimed": any(item.get("semantic_state") == "COMPARED" for item in projections.values()),
        "all_domains_compared": all(item.get("semantic_state") == "COMPARED" for item in projections.values()),
    }
    workspace = Path(os.environ.get("GITHUB_WORKSPACE") or Path.cwd()).resolve()
    out = workspace / "shadow" / "observation.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(record, sort_keys=True, indent=2) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
