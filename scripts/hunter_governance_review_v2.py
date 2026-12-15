"""Trusted governance sanity review plus exact-head candidate admission helpers.

Hunter Governance Review is a required merge prerequisite. A successful status
therefore requires both a clean merge state and successful exact-head candidate
admission; the separate Draft controller remains defense in depth only.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import sys
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlparse

import hunter_connector_write_ingress as ingress
import hunter_github_transport as transport
import hunter_pre_ready_review as pre_ready


@dataclass(frozen=True)
class ConnectorAdmission:
    """Whether a candidate is connector-origin, and whether its evidence holds.

    Three outcomes, deliberately distinct (Issue #409):

    * ``ok and not origin`` -- an ordinary candidate. It never touched the
      connector channel, so the pre-existing verified-signature / pre-push
      evidence applies to it unchanged.
    * ``ok and origin`` -- a candidate proven connector-origin under the trusted
      default-branch grant: connector namespace, exact-head receipt, and every
      receipt claim re-derived from trusted repository and pull-request evidence.
      Such a candidate is admitted on connector evidence instead of a local
      commit signature, which the GitHub connector API cannot produce.
    * ``not ok`` -- the connector evidence was required and failed. `message`
      carries the blocking reason.

    `origin` is never a claim a candidate makes about itself. It is the
    *conclusion* of the trusted re-derivation, so a signature can neither
    establish it nor substitute for any part of it.
    """

    ok: bool
    origin: bool
    message: str
    writer: str = ""


CONTEXT = "Hunter Governance Review"
PRE_PR_WORKFLOW_NAME = "Hunter / Pre-PR Preflight"
PRE_PR_WORKFLOW_PATH = ".github/workflows/hunter-pre-pr-preflight.yml"
PREFLIGHT_UPGRADE_STATUS_PREFIX = "Hunter Trusted Preflight Upgrade / PR #"
TRUSTED_UPGRADE_WORKFLOW_NAME = "Hunter / Trusted Preflight Upgrade"
TRUSTED_UPGRADE_WORKFLOW_PATH = ".github/workflows/hunter-trusted-preflight-upgrade.yml"
TRUSTED_STATUS_CREATOR = "github-actions[bot]"
#: Run states GitHub reports for a workflow run that has been accepted and has
#: not finished. A run in one of these is a dependency this candidate is waiting
#: on, not a defect it has.
TRUSTED_RUN_ACTIVE_STATES = frozenset({"queued", "in_progress", "waiting", "requested", "pending"})
#: Issue #417. The dependency is named explicitly so an operator can tell
#: "the proof has not finished yet" from "the proof failed" without reading logs.
TRUSTED_PROOF_WAITING_DESCRIPTION = "Waiting for trusted exact-head preflight proof"
TRUSTED_PROOF_PENDING_DEADLINE_SECONDS = 45 * 60
ROOT = Path(__file__).resolve().parents[1] if "__file__" in globals() else Path(".")
REVIEWER_DISPOSITIONS_PATH = ROOT / "docs" / "REVIEWER_FINDING_DISPOSITIONS.json"
PREFLIGHT_OWNED_PATHS = frozenset(
    {
        ".githooks/pre-push",
        ".github/workflows/hunter-pre-pr-preflight.yml",
        "scripts/hunter_pr_preflight.py",
        "scripts/hunter_architecture_index_preflight.py",
        "scripts/hunter_artifact_preflight.py",
        "scripts/hunter_defect_prevention_preflight.py",
        "scripts/hunter_pre_push.py",
    }
)


def check_reviewer_dispositions() -> tuple[bool, str]:
    if not REVIEWER_DISPOSITIONS_PATH.is_file():
        return True, ""
    try:
        data = json.loads(REVIEWER_DISPOSITIONS_PATH.read_text(encoding="utf-8"))
        findings = data.get("findings", [])
        for f in findings:
            if (
                isinstance(f, dict)
                and f.get("validation_state") == "validated"
                and f.get("resolution_state") == "unresolved"
            ):
                fid = f.get("id", "unknown")
                return False, f"Unresolved validated reviewer finding: {fid}"
    except Exception as exc:
        return False, f"Failed to check reviewer dispositions: {exc}"
    return True, ""


def request_json(
    repository: str,
    token: str,
    method: str,
    path: str,
    payload: dict[str, Any] | None = None,
    *,
    diagnostic_operation: str | None = None,
) -> Any:
    """Repository-scoped REST request.

    ``path`` is always resolved *under* ``/repos/{repository}``. A handful of
    GitHub REST endpoints are global and have no repository sub-resource, so
    they cannot be expressed here; ``request_global_json`` is the seam for
    those. Guessing which scope a path belongs to is deliberately not done here,
    because a global endpoint addressed under ``/repos/...`` is a permanent 404
    that reads like an authorization failure.

    Retry diagnostics never include path values. A static
    ``diagnostic_operation`` can name the operation without changing the
    endpoint, credentials or retry policy.
    """
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    suffix = f"/{path}" if path else ""
    return transport.request_rest_json(
        url=f"https://api.github.com/repos/{repository}{suffix}",
        method=method,
        headers={},
        data=data,
        token=token,
        what=diagnostic_operation if diagnostic_operation is not None else f"{method} repository API request",
    )


#: Global (non-repository-scoped) REST endpoints this repository reads.
#:
#: Allowlisted so the global seam cannot become a second, unreviewed way to
#: reach arbitrary GitHub paths. Adding an endpoint is a governed change.
GLOBAL_REST_PATHS = frozenset({"rate_limit"})


def request_global_json(token: str, method: str, path: str) -> Any:
    """Global REST request through the same governed transport boundary.

    Crosses ``transport.request_rest_json`` exactly like :func:`request_json`,
    so bounded retry, ``Retry-After`` handling, and transient/permanent
    classification are identical for both scopes -- this seam only differs in
    the URL it addresses. It is read-only and allowlisted; a global endpoint
    that is not listed fails closed here rather than being requested.
    """
    if method.upper() != "GET":
        raise ValueError(f"global REST seam is read-only; refusing {method} {path}")
    if path not in GLOBAL_REST_PATHS:
        raise ValueError(f"path is not a governed global REST endpoint: {path}")
    return transport.request_rest_json(
        url=f"https://api.github.com/{path}",
        method=method,
        headers={},
        data=None,
        token=token,
        what=f"{method} {path}",
    )


def publish(repository: str, token: str, sha: str, state: str, description: str) -> None:
    run_id = os.environ.get("GITHUB_RUN_ID") or ""
    server = os.environ.get("GITHUB_SERVER_URL") or "https://github.com"
    target_url = f"{server}/{repository}/actions/runs/{run_id}" if run_id else ""
    request_json(
        repository,
        token,
        "POST",
        f"statuses/{sha}",
        {
            "state": state,
            "context": CONTEXT,
            "description": description[:140],
            "target_url": target_url,
        },
    )
    print(f"{sha[:10]} {CONTEXT}: {state} — {description[:140]}")


def read_mergeability(repository: str, token: str, pr_number: int) -> dict[str, Any]:
    pr: dict[str, Any] = {}
    for attempt in range(3):
        payload = request_json(repository, token, "GET", f"pulls/{pr_number}")
        if not isinstance(payload, dict):
            raise RuntimeError("Pull request payload is unavailable")
        pr = payload
        if pr.get("mergeable") is not None:
            break
        if attempt < 2:
            time.sleep(2)
    return pr


@dataclass(frozen=True, order=True)
class PullRequestFile:
    status: str
    path: str
    previous_path: str = ""
    blob_sha: str = ""

    def affected_paths(self) -> tuple[str, ...]:
        if self.status == "renamed":
            return (self.previous_path, self.path)
        return (self.path,)


def read_pr_changed_files(
    repository: str, token: str, pr_number: int
) -> tuple[bool, tuple[PullRequestFile, ...], str | None]:
    """Trusted operation and exact-head content for every changed file.

    The blob SHA is GitHub's own hash of the file content at the exact head, so it
    is what lets the trusted controller bind an authorization to the *content* it
    authorized rather than only to the path set (Issue #409 review).

    GitHub reports a base blob SHA for a removed file, so removal is represented
    as an empty destination blob. Renames preserve both names. Malformed evidence
    remains present and therefore fails the connector re-derivation closed.
    """
    collected: list[PullRequestFile] = []
    try:
        for page in range(1, 31):
            payload = request_json(
                repository,
                token,
                "GET",
                f"pulls/{pr_number}/files?per_page=100&page={page}",
            )
            if not isinstance(payload, list):
                return False, (), "pull request file listing payload is not a list"
            for item in payload:
                if (
                    not isinstance(item, dict)
                    or not isinstance(item.get("filename"), str)
                    or not item["filename"].strip()
                ):
                    return False, (), "malformed pull request file entry"
                filename = str(item.get("filename") or "").strip()
                status = str(item.get("status") or "").strip().lower()
                previous = str(item.get("previous_filename") or "").strip()
                digest = str(item.get("sha") or "").strip().lower()
                collected.append(
                    PullRequestFile(
                        status=status,
                        path=filename,
                        previous_path=previous,
                        blob_sha="" if status == "removed" else (digest if _is_commit_sha(digest) else ""),
                    )
                )
            if len(payload) < 100:
                return True, tuple(collected), None
        return False, (), "pull request file listing exceeds the supported 3000-file proof boundary"
    except transport.GitHubRequestError as exc:
        return False, (), f"GitHub request error: {exc}"
    except Exception as exc:
        return False, (), f"unexpected error: {type(exc).__name__}: {exc}"


def read_pr_changed_paths(repository: str, token: str, pr_number: int) -> tuple[bool, tuple[str, ...], str | None]:
    ok, files, error = read_pr_changed_files(repository, token, pr_number)
    return ok, tuple(sorted({path for item in files for path in item.affected_paths() if path})), error


CODE_WRITE_POLICY_RELATIVE_PATH = "docs/CODE_WRITE_POLICY.json"
CODE_WRITE_POLICY_PATH = ROOT / CODE_WRITE_POLICY_RELATIVE_PATH
COMMIT_PAGE_CAP = 30


def _is_commit_sha(value: str) -> bool:
    return len(value) == 40 and all(character in "0123456789abcdef" for character in value)


def load_ingress_provenance_policy() -> tuple[frozenset[str], str, str | None]:
    """Read the trusted code-write ingress provenance authority.

    The governance controller checks out the default branch, so this reads the
    trusted policy rather than the candidate's own copy: a candidate cannot widen
    its own signer allowlist or move its own attestation floor.
    """
    try:
        policy = json.loads(CODE_WRITE_POLICY_PATH.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return frozenset(), "", "canonical code-write policy is missing"
    except Exception as exc:
        return frozenset(), "", f"canonical code-write policy is unreadable ({type(exc).__name__}: {exc})"

    provenance = policy.get("ingress_provenance") if isinstance(policy, dict) else None
    if not isinstance(provenance, dict):
        return frozenset(), "", "canonical code-write policy declares no ingress provenance authority"

    raw_signers = provenance.get("authorized_signers")
    if not isinstance(raw_signers, list) or not raw_signers:
        return frozenset(), "", "code-write policy declares no authorized ingress signers"
    signers = {str(signer).strip().lower() for signer in raw_signers if isinstance(signer, str) and str(signer).strip()}
    if len(signers) != len(raw_signers):
        return frozenset(), "", "code-write policy authorized_signers contains a malformed entry"

    floor = provenance.get("attested_from_commit", "")
    if not isinstance(floor, str):
        return frozenset(), "", "code-write policy attested_from_commit is malformed"
    floor = floor.strip().lower()
    if floor and not _is_commit_sha(floor):
        return frozenset(), "", "code-write policy attested_from_commit is not a full commit SHA"
    return frozenset(signers), floor, None


def load_connector_write_ingress_policy() -> tuple[bool, frozenset[str], str | None]:
    """Read the trusted connector code-write ingress grant (Issue #403).

    Like the pre-push signer authority this is read from the trusted default
    branch, never from the candidate head, so a candidate cannot grant itself
    connector ingress. A policy with no grant simply grants nothing; a malformed
    grant blocks admission rather than being ignored.

    An *active* grant means the connector writes through an account that also
    appears in the clone-capable signer allowlist, so committer login can no
    longer separate the two channels. The grant must therefore declare that the
    trusted hosted exact-head proof is required for every candidate; a grant that
    is active without that declaration is refused rather than silently reducing
    admission to signature-only.
    """
    try:
        policy = json.loads(CODE_WRITE_POLICY_PATH.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return False, frozenset(), "canonical code-write policy is missing"
    except Exception as exc:
        return False, frozenset(), f"canonical code-write policy is unreadable ({type(exc).__name__}: {exc})"

    grant = policy.get("connector_write_ingress") if isinstance(policy, dict) else None
    if grant is None:
        return False, frozenset(), None
    if not isinstance(grant, dict):
        return False, frozenset(), "connector write ingress grant is malformed"
    if grant.get("local_pre_push_equivalent") is not False:
        return False, frozenset(), "connector write ingress must not declare local pre-push equivalence"

    enabled = grant.get("enabled")
    if not isinstance(enabled, bool):
        return False, frozenset(), "connector write ingress grant declares no explicit enabled state"

    raw_writers = grant.get("authorized_writers")
    if not isinstance(raw_writers, list):
        return False, frozenset(), "connector write ingress authorized_writers must be a list"

    logins: set[str] = set()
    for entry in raw_writers:
        if not isinstance(entry, dict):
            return False, frozenset(), "connector write ingress authorized_writers contains a malformed entry"
        login = entry.get("login")
        if not isinstance(login, str):
            return False, frozenset(), "connector write ingress writer login must be a string"
        login = login.strip().lower()
        if login:
            logins.add(login)

    if not enabled:
        return False, frozenset(), None
    if not logins:
        return False, frozenset(), "connector write ingress is enabled but binds no writer identity"

    admission = grant.get("hosted_admission")
    if not isinstance(admission, dict):
        return False, frozenset(), "connector write ingress declares no hosted admission path"
    if admission.get("require_for_all_candidates") is not True:
        return (
            False,
            frozenset(),
            ("active connector write ingress must require trusted hosted exact-head proof for all candidates"),
        )
    return True, frozenset(logins), None


def read_pr_commits(repository: str, token: str, pr_number: int) -> tuple[bool, tuple[dict[str, Any], ...], str | None]:
    collected: list[dict[str, Any]] = []
    try:
        for page in range(1, COMMIT_PAGE_CAP + 1):
            payload = request_json(
                repository,
                token,
                "GET",
                f"pulls/{pr_number}/commits?per_page=100&page={page}",
            )
            if not isinstance(payload, list):
                return False, (), "pull request commit listing payload is not a list"
            collected.extend(item for item in payload if isinstance(item, dict))
            if len(payload) < 100:
                return True, tuple(collected), None
        return False, (), "pull request commit range exceeds the supported proof boundary"
    except transport.GitHubRequestError as exc:
        return False, (), f"GitHub request error: {exc}"
    except Exception as exc:
        return False, (), f"unexpected error: {type(exc).__name__}: {exc}"


def _substantive_review_body(body: str) -> bool:
    import re

    try:
        payload = json.loads(body)
    except (ValueError, TypeError):
        payload = None
    if isinstance(payload, dict) and payload.get("schema") == "hunter.reviewer-attempt.v1":
        return False
    stripped = re.sub(r"!\[[^\]]*\]\([^)]+\)", "", body)
    return sum(not c.isspace() for c in stripped) >= 40


OVERVIEW_V2_CLEAR_PROSE = ("Root-of-trust signing-key changes require final human review.",)


def native_copilot_verdict(body: str, inline_comment_count: int = 0) -> str:
    """Parse authenticated Copilot review bodies fail-closed."""
    if inline_comment_count:
        return "blocking"
    normalized = "\n".join(line.rstrip() for line in body.strip().splitlines())
    lower = normalized.lower()
    if "changes recommended" in lower or "blocking" in lower and "no unresolved blocking issues" not in lower:
        return "blocking"
    verdict_shapes = (
        r"### 🟢 Approval recommended\n+No unresolved blocking issues were identified\.?",
        r"### 🟢 Approval recommended\n+No unresolved review comments remain\.?",
    )
    metadata = (
        r"(?:\n+<details>\n<summary>Review details</summary>\n+"
        r"- \*\*Files reviewed:\*\* \d+/\d+ changed files\n"
        r"- \*\*Comments generated:\*\* 0 new\n"
        r"- \*\*Review effort level:\*\* (?:Lite|Standard|Deep)\n</details>)?"
    )
    if any(re.fullmatch(shape + metadata, normalized) for shape in verdict_shapes):
        return "clear"
    # ccr-overview-v2: the whole body must be the structured overview with one of
    # the canonical known-safe prose lines, a single explicit trailing
    # "**Findings:** None", and the observed non-blocking heading ("Needs a
    # closer look" is not itself a finding). Free-form prose cannot be validated
    # semantically, so any prose not listed in OVERVIEW_V2_CLEAR_PROSE stays
    # unknown (fails closed).
    overview = (
        r"<!-- ccr-overview-v2 -->\n+## Copilot review overview\n+### 🔵 Needs a closer look\n+(?:"
        + "|".join(re.escape(prose) for prose in OVERVIEW_V2_CLEAR_PROSE)
        + r")\n\n\*\*Review effort:\*\* (?:Lite|Standard|Deep)\n\*\*Findings:\*\* None"
    )
    if (
        body.startswith("<!-- ccr-overview-v2 -->")
        and len(re.findall(r"findings:", lower)) == 1
        and re.fullmatch(overview, normalized)
    ):
        return "clear"
    return "unknown"


def native_codex_clear_review(body: str, head_sha: str) -> bool:
    """Recognize authenticated Codex's native exact-head clear outcome."""
    raw = body.strip()
    raw = re.sub(r"^###\s+💡\s+", "", raw, count=1)
    match = re.fullmatch(
        r"Codex Review(?:\s*:\s*|\s+)(?:\n+)?Didn't find any major issues\.(?: Nice work!)?\s*\n+"
        r"\*\*Reviewed commit:\*\*\s*`([0-9a-f]{7,40})`"
        r"(?:\s*<details>[\s\S]*?</details>)?\s*",
        raw,
    )
    return bool(match and head_sha.strip().lower().startswith(match.group(1).lower()))


def _native_codex_summary_review(body: str, head_sha: str) -> dict[str, Any] | None:
    """Return the authenticated exact-head Codex review-state envelope, if valid."""
    if not re.fullmatch(r"[0-9a-f]{40}", head_sha):
        return None
    prefix = "<!-- codex-pull-request-review-summary -->\n<!-- codex-review-state:v1 "
    if not body.startswith(prefix):
        return None
    end = body.find(" -->", len(prefix))
    if end < 0 or end > len(prefix) + 4096:
        return None
    try:
        state = json.loads(body[len(prefix) : end])
    except (ValueError, TypeError):
        return None
    if not isinstance(state, dict) or not isinstance(state.get("code_review"), dict):
        return None
    review = state["code_review"]
    if review.get("commit_sha") != head_sha or not body[end + 4 :].lstrip().startswith("<details>"):
        return None
    return review


def native_codex_summary_completed(body: str, head_sha: str) -> bool:
    """Provider completion evidence only; never review or merge authority.

    Codex may publish ``null`` finding summary fields even after completing the
    exact-head review. That ambiguity must not keep the optional reviewer cycle
    pending: canonical unresolved threads / CHANGES_REQUESTED remain the
    fail-closed finding authority elsewhere.
    """
    review = _native_codex_summary_review(body, head_sha)
    return bool(review is not None and review.get("status") == "completed")


def native_codex_summary_clear(body: str, head_sha: str) -> bool:
    """Validate Codex's exact-head completed-and-explicitly-clean envelope.

    This is provider completion evidence, NOT a GitHub review object or an
    approval. The caller must authenticate the comment author separately.
    """
    review = _native_codex_summary_review(body, head_sha)
    return bool(
        review is not None
        and review.get("status") == "completed"
        and review.get("has_any_findings") is False
        and review.get("has_unresolved_findings") is False
    )


def review_acknowledgement(body: str) -> dict[str, Any] | None:
    """An entire, explicitly issued JSON result, never a quoted inline example."""
    raw = body.strip()
    codex_footer = re.fullmatch(r"(?s)(\{.*\})\n\n ?\[View task →\]\(https://chatgpt\.com/s/[A-Za-z0-9_-]+\)", raw)
    if codex_footer:
        raw = codex_footer.group(1)
    if raw.startswith("```json\n") and raw.endswith("\n```"):
        raw = raw[len("```json\n") : -len("\n```")]
    try:
        value = json.loads(raw)
    except (ValueError, TypeError):
        return None
    if not isinstance(value, dict) or value.get("schema") != "hunter.review-ack.v1":
        return None
    allowed = {
        "schema",
        "head_sha",
        "claims_id",
        "verdict",
        "summary",
        "collector_run_id",
        "trigger_id",
        "reviewer_agent",
        "response_digest",
    }
    if set(value) - allowed:
        return None
    if "collector_run_id" in value and (type(value["collector_run_id"]) is not int or value["collector_run_id"] <= 0):
        return None
    if "trigger_id" in value and (type(value["trigger_id"]) is not int or value["trigger_id"] <= 0):
        return None
    if "reviewer_agent" in value and value["reviewer_agent"] not in {"gemini", "groq"}:
        return None
    if "response_digest" in value and not re.fullmatch(r"[0-9a-f]{64}", str(value["response_digest"])):
        return None
    if value.get("verdict") != "clear" or not re.fullmatch(r"[0-9a-f]{40}", str(value.get("head_sha") or "")):
        return None
    if not re.fullmatch(r"[0-9a-f]{64}", str(value.get("claims_id") or "")):
        return None
    if not isinstance(value.get("summary"), str) or not _substantive_review_body(value["summary"]):
        return None
    return value


def review_result_observation(body: str) -> dict[str, Any] | None:
    try:
        value = json.loads(body.strip())
    except (ValueError, TypeError):
        return None
    if not isinstance(value, dict) or value.get("schema") != "hunter.reviewer-result.v1":
        return None
    allowed = {
        "schema",
        "head_sha",
        "claims_id",
        "reviewer_agent",
        "collector_run_id",
        "trigger_id",
        "verdict",
        "summary",
        "response_digest",
    }
    if set(value) != allowed:
        return None
    if value.get("reviewer_agent") not in {"gemini", "groq"}:
        return None
    if value.get("verdict") not in {"clear", "blocking", "unavailable"}:
        return None
    if type(value.get("collector_run_id")) is not int or value["collector_run_id"] <= 0:
        return None
    if type(value.get("trigger_id")) is not int or value["trigger_id"] <= 0:
        return None
    if not re.fullmatch(r"[0-9a-f]{40}", str(value.get("head_sha") or "")):
        return None
    if not re.fullmatch(r"[0-9a-f]{64}", str(value.get("claims_id") or "")):
        return None
    if not re.fullmatch(r"[0-9a-f]{64}", str(value.get("response_digest") or "")):
        return None
    if not isinstance(value.get("summary"), str) or not value["summary"].strip():
        return None
    return value


_COLLAPSIBLE_TRAILER = re.compile(r"(?s)\A\s*(?:<details>(?:(?!<details>).)*?</details>\s*)*\Z")
_FINDING_STRUCTURE = re.compile(
    r"(?im)^\s*(?:[-*+]\s|\d+[.)]\s|#{1,6}\s)"  # a rendered finding list item or heading
    r"|\bP[0-4]\b"  # a Codex severity badge
    r"|/blob/[0-9a-f]{7,40}/"  # a linked code location
    r"|[\w./-]+\.[A-Za-z0-9]+:\d+"  # a path:line citation
)


def _adoptable_clear_trailer(remainder: str) -> bool:
    """Whether content following a Codex clear declaration can be ignored safely.

    Truncating the body at the first ``<details>`` accepted a conforming clear
    prefix while never reading what followed it, so blocking findings rendered
    inside a collapsed section were adopted as a clear verdict. Everything after
    the declaration is therefore validated rather than discarded: only complete,
    non-nested collapsible sections may follow, and none of them may carry the
    structure Codex renders an actual finding with (list items, headings,
    severity badges, linked code locations, or path:line citations). Any other
    trailing content is unvalidated review substance, so the body is not
    adoptable and governance keeps waiting for admissible authority.
    """

    if not remainder.strip():
        return True
    if _COLLAPSIBLE_TRAILER.fullmatch(remainder) is None:
        return False
    return _FINDING_STRUCTURE.search(remainder) is None


def review_adoption_acknowledgement(
    observation: dict[str, Any], head_sha: str, claims_id: str
) -> dict[str, Any] | None:
    """Canonicalize authenticated exact-head reviewer results into Hunter adoption.

    Structured Hunter acknowledgements remain preferred. Codex also emits a
    stable native GitHub review when it finds no major issues; because GitHub
    binds that authenticated review to the exact commit, the current committed
    review request is transitively bound to the same HEAD. Only that narrow
    clear-result shape is accepted, and any arbitrary trailing prose is rejected.
    """

    ack = review_acknowledgement(str(observation.get("body") or ""))
    if ack is not None:
        if (
            observation.get("commit_id") != head_sha
            or ack.get("head_sha") != head_sha
            or ack.get("claims_id") != claims_id
        ):
            return None
        return ack
    if (
        observation.get("agent_id") != pre_ready.CODEX_REVIEW_AUTHORITY
        or observation.get("source_kind") != "review"
        or observation.get("state") not in {"COMMENTED", "APPROVED"}
        or observation.get("commit_id") != head_sha
        or observation.get("trigger_claims_id") != claims_id
    ):
        return None
    body = str(observation.get("body") or "").strip()
    body = re.sub(r"^###\s+💡\s+", "", body, count=1)
    match = re.match(
        r"Codex Review(?:\s*:\s*|\s+)(?:\n+)?Didn't find any major issues\."
        r"(?:\s*(?:Nice work!|Bravo\.))?\s*\n+"
        r"\*\*Reviewed commit:\*\*\s*`([0-9a-f]{7,40})`",
        body,
    )
    if match is None or not head_sha.lower().startswith(match.group(1).lower()):
        return None
    if not _adoptable_clear_trailer(body[match.end() :]):
        return None
    return {
        "schema": "hunter.review-ack.v1",
        "head_sha": head_sha,
        "claims_id": claims_id,
        "verdict": "clear",
        "summary": "Authenticated Codex exact-head review found no major issues for the current committed review request.",
    }


def bind_native_codex_reviews_to_claims(reviews: Any, head_sha: str, claims_id: str) -> list[dict[str, Any]]:
    """Bind raw native Codex reviews after the caller validates the trusted current request."""
    if not isinstance(reviews, list):
        raise ValueError("review payload is not a list")
    login = reviewer_login({"id": "codex"})
    bound: list[dict[str, Any]] = []
    for item in reviews:
        if not isinstance(item, dict) or not isinstance(item.get("user"), dict):
            raise ValueError("malformed review record")
        copy = dict(item)
        if str(item["user"].get("login") or "").strip().lower() == login and item.get("commit_id") == head_sha:
            copy["trigger_claims_id"] = claims_id
        bound.append(copy)
    return bound


def latest_codex_review_is_exact_head_clear(reviews: Any, head_sha: str, claims_id: str) -> bool:
    """Whether the newest admissible Codex review is an adoptable clear of ``head_sha``.

    This is the one shared statement of governance's selection semantics for the
    collector and orchestrator: the same admissible review states, the same
    per-reviewer latest ordering by ``(submitted_at, id)``, and the same adoption
    predicate. Only the latest review may establish clear authority, so a later
    finding, ``CHANGES_REQUESTED``, dismissal or review of another commit
    supersedes an earlier clear. A malformed collection raises ``ValueError``
    exactly where governance rejects the whole collection, so no caller can
    treat evidence governance would refuse as authority.
    """

    if not isinstance(reviews, list):
        raise ValueError("review payload is not a list")
    login = reviewer_login({"id": "codex"})
    latest: dict[str, Any] | None = None
    latest_key: tuple[str, int] | None = None
    latest_actionable: tuple[int, str] | None = None
    for item in reviews:
        if not isinstance(item, dict) or not isinstance(item.get("user"), dict):
            raise ValueError("malformed review record")
        if str(item["user"].get("login") or "").strip().lower() != login:
            continue
        state = item.get("state")
        body = str(item.get("body") or "")
        if state not in {"APPROVED", "COMMENTED", "CHANGES_REQUESTED", "DISMISSED"}:
            continue
        if state == "COMMENTED" and not _substantive_review_body(body):
            continue
        raw_review_id = item.get("id")
        if isinstance(raw_review_id, bool) or not isinstance(raw_review_id, (int, str)):
            raise ValueError("malformed review record")
        try:
            review_id = int(raw_review_id)
        except (TypeError, ValueError):
            raise ValueError("malformed review record") from None
        if review_id <= 0:
            raise ValueError("malformed review record")
        key = (str(item.get("submitted_at") or ""), review_id)
        if latest_key is None or key > latest_key:
            latest, latest_key = item, key
        if state in {"APPROVED", "CHANGES_REQUESTED", "DISMISSED"} and (
            latest_actionable is None or review_id > latest_actionable[0]
        ):
            latest_actionable = (review_id, str(state))
    if latest is None:
        return False
    if latest_actionable is not None and latest_actionable[1] == "CHANGES_REQUESTED":
        return False
    observation = {
        "agent_id": pre_ready.CODEX_REVIEW_AUTHORITY,
        "source_kind": "review",
        "state": latest.get("state"),
        "commit_id": latest.get("commit_id"),
        "body": str(latest.get("body") or ""),
        "trigger_claims_id": latest.get("trigger_claims_id"),
    }
    return review_adoption_acknowledgement(observation, head_sha, claims_id) is not None


def reviewer_login(agent: dict[str, Any]) -> str:
    # Integration identity is configuration, never a field supplied by a candidate.
    if agent.get("id") == "codex":
        return "chatgpt-codex-connector[bot]"
    return str(agent.get("github_login") or "").strip().lower()


def reviewer_identity_map(pool: dict[str, Any]) -> dict[str, str]:
    """Authenticated identities eligible to emit authority-bearing reviews."""

    identities = {reviewer_login(agent): str(agent["id"]) for agent in pre_ready.enabled_pool_reviewers(pool)}
    identities.pop("", None)
    return identities


def trusted_collector_run(repository: str, token: str, trigger: dict[str, Any]) -> bool:
    """Require reviewer trigger identity to originate from Hunter's trusted collector workflow."""
    from hunter_reviewer_collector import WORKFLOW, _run_on_default_branch_history, valid_run

    run_id = trigger.get("collector_run_id")
    attempt = trigger.get("collector_run_attempt")
    if type(run_id) is not int or type(attempt) is not int:
        return False
    try:
        repo = request_json(repository, token, "GET", "")
        run = request_json(repository, token, "GET", f"actions/runs/{run_id}")
        if not isinstance(repo, dict) or not isinstance(run, dict):
            return False
        branch = str(repo.get("default_branch") or "")
        revision = str(run.get("head_sha") or "")
        return (
            run.get("path") == WORKFLOW
            and run.get("run_attempt") == attempt
            and valid_run(run, run_id, branch, revision)
            and _run_on_default_branch_history(repository, token, branch, revision)
        )
    except Exception:
        return False


def read_pr_pool_review_comments(
    repository: str,
    token: str,
    pr_number: int,
    pool: dict[str, Any],
    exact_head: str,
) -> tuple[list[dict[str, Any]], str | None]:
    """Read submitted reviews, not loose comments or candidate-authored claims.

    Keep stale reviews so callers can distinguish missing from stale authority.
    Pagination failure invalidates the entire observation.
    """
    enabled = reviewer_identity_map(pool)
    reviews: list[dict[str, Any]] = []
    try:
        configured = {str(a["id"]): a for a in pre_ready.enabled_pool_reviewers(pool)}
        page = 1
        while True:
            payload = request_json(repository, token, "GET", f"pulls/{pr_number}/reviews?per_page=100&page={page}")
            if not isinstance(payload, list):
                return [], "review payload is not a list"
            for review in payload:
                if not isinstance(review, dict) or not isinstance(review.get("user"), dict):
                    return [], "malformed review record"
                login = str(review["user"].get("login") or "").strip().lower()
                state = review.get("state")
                body = str(review.get("body") or "")
                if state not in {"APPROVED", "COMMENTED", "CHANGES_REQUESTED", "DISMISSED"}:
                    continue
                # Keep all reviewers' actionable states, including empty approvals
                # which can supersede a human changes-requested review.
                if state == "COMMENTED" and login not in enabled:
                    continue
                if state == "COMMENTED" and not _substantive_review_body(body) and enabled.get(login) != "copilot":
                    continue
                inline_comment_count = 0
                if enabled.get(login) == "copilot" and review.get("id"):
                    inline = request_json(
                        repository, token, "GET", f"pulls/{pr_number}/reviews/{review['id']}/comments?per_page=100"
                    )
                    if not isinstance(inline, list):
                        return [], "Copilot review comments payload is not a list"
                    inline_comment_count = len(inline)
                reviews.append(
                    {
                        "id": review.get("id"),
                        "login": login,
                        "agent_id": enabled.get(login, ""),
                        "commit_id": review.get("commit_id"),
                        "body": body,
                        "state": state,
                        "source_kind": "review",
                        "submitted_at": review.get("submitted_at", ""),
                        "html_url": review.get("html_url", ""),
                        "inline_comment_count": inline_comment_count,
                    }
                )
            if len(payload) < 100:
                break
            page += 1
        issue_comments: list[dict[str, Any]] = []
        page = 1
        while True:
            payload = request_json(repository, token, "GET", f"issues/{pr_number}/comments?per_page=100&page={page}")
            if not isinstance(payload, list):
                return [], "review acknowledgement payload is not a list"
            for comment in payload:
                if not isinstance(comment, dict) or not isinstance(comment.get("user"), dict):
                    return [], "malformed review acknowledgement observation"
                issue_comments.append(comment)
            if len(payload) < 100:
                break
            page += 1
        from hunter_reviewer_collector import parse_api_trigger, parse_native_trigger

        comments_by_id = {int(c.get("id") or 0): c for c in issue_comments}
        trusted_results: dict[tuple[Any, ...], dict[str, Any]] = {}
        for comment in issue_comments:
            if str((comment.get("user") or {}).get("login") or "").lower() != "github-actions[bot]":
                continue
            result = review_result_observation(str(comment.get("body") or ""))
            if result is None or result["verdict"] != "clear":
                continue
            trigger_comment = comments_by_id.get(int(result["trigger_id"]))
            trigger = parse_api_trigger(str((trigger_comment or {}).get("body") or ""))
            if (
                trigger is None
                or str(((trigger_comment or {}).get("user") or {}).get("login") or "").lower() != "github-actions[bot]"
                or any(
                    trigger.get(k) != result.get(k)
                    for k in ("head_sha", "claims_id", "reviewer_agent", "collector_run_id")
                )
                or not trusted_collector_run(repository, token, trigger)
            ):
                continue
            trusted_results[
                (
                    result["reviewer_agent"],
                    result["head_sha"],
                    result["claims_id"],
                    result["collector_run_id"],
                    result["trigger_id"],
                    result["response_digest"],
                )
            ] = result

        # Bind native Codex reviews to the latest canonical trusted trigger of the
        # same exact HEAD. Binding is by head, never by ordering: GitHub binds an
        # authenticated review to its commit, and the review request is a
        # committed artifact of that commit, so a review of this exact HEAD that
        # was submitted before a later (e.g. remediation-generation) trigger is
        # still a review of this request. HEAD mutation invalidates it, because
        # the review's commit_id then no longer equals the exact HEAD.
        native_triggers = []
        for comment in issue_comments:
            if str((comment.get("user") or {}).get("login") or "").lower() != "github-actions[bot]":
                continue
            trigger = parse_native_trigger(str(comment.get("body") or ""))
            if (
                trigger is not None
                and trigger.get("reviewer_agent") in {"codex", "copilot"}
                and trusted_collector_run(repository, token, trigger)
            ):
                native_triggers.append((str(comment.get("created_at") or ""), trigger))
        for review_item in reviews:
            agent_id = review_item.get("agent_id")
            if agent_id not in {"codex", "copilot"} or review_item.get("source_kind") != "review":
                continue
            if review_item.get("commit_id") != exact_head:
                continue
            eligible = [
                t
                for _created, t in sorted(native_triggers, key=lambda item: item[0])
                if t.get("head_sha") == exact_head and t.get("reviewer_agent") == agent_id
            ]
            if eligible:
                review_item["trigger_claims_id"] = eligible[-1]["claims_id"]
        for comment in issue_comments:
            login = str(comment["user"].get("login") or "").lower()
            body = str(comment.get("body") or "")
            ack = review_acknowledgement(body)
            actions_agent = ""
            if login == "github-actions[bot]" and ack is not None:
                candidate_agent = str(ack.get("reviewer_agent") or "")
                if (
                    candidate_agent in configured
                    and str(configured[candidate_agent].get("trigger_method") or "").startswith("api:")
                    and trusted_results.get(
                        (
                            candidate_agent,
                            ack["head_sha"],
                            ack["claims_id"],
                            ack.get("collector_run_id"),
                            ack.get("trigger_id"),
                            ack.get("response_digest"),
                        )
                    )
                    is not None
                ):
                    actions_agent = candidate_agent
            if login not in enabled and not actions_agent:
                continue
            if ack is None:
                continue
            reviews.append(
                {
                    "id": comment.get("id"),
                    "login": login,
                    "agent_id": actions_agent or enabled[login],
                    "commit_id": ack["head_sha"] if ack is not None else exact_head,
                    "body": comment["body"],
                    "state": "COMMENTED",
                    "source_kind": "issue_comment",
                    "submitted_at": comment.get("created_at", ""),
                    "html_url": comment.get("html_url", ""),
                }
            )
    except Exception as exc:
        return [], f"review evidence unavailable: {type(exc).__name__}: {exc}"
    return reviews, None


def read_unresolved_review_threads(repository: str, token: str, pr_number: int) -> tuple[tuple[str, ...], str | None]:
    import hunter_merge_readiness_v2 as readiness

    try:
        owner, name = repository.split("/", 1)
        cursor = None
        seen: set[str] = set()
        unresolved = []
        while True:
            data = transport.request_graphql_json(
                url="https://api.github.com/graphql",
                headers={},
                token=token,
                query=readiness._REVIEW_THREADS_QUERY,
                variables={"owner": owner, "name": name, "number": pr_number, "after": cursor},
                what="exact-head review threads",
            )
            threads = data["repository"]["pullRequest"]["reviewThreads"]
            nodes, page = threads["nodes"], threads["pageInfo"]
            if not isinstance(nodes, list) or not isinstance(page.get("hasNextPage"), bool):
                raise ValueError("malformed thread pagination")
            for node in nodes:
                if not isinstance(node, dict) or not isinstance(node.get("isResolved"), bool) or not node.get("id"):
                    raise ValueError("malformed review thread")
                if not node["isResolved"]:
                    unresolved.append(node["id"])
            if not page["hasNextPage"]:
                return tuple(unresolved), None
            cursor = page.get("endCursor")
            if not isinstance(cursor, str) or not cursor or cursor in seen:
                raise ValueError("invalid review thread cursor")
            seen.add(cursor)
    except Exception as exc:
        return (), f"review threads unavailable: {type(exc).__name__}: {exc}"


def verify_trusted_exhaustion(
    repository: str,
    token: str,
    pr_number: int,
    head_sha: str,
    pool: dict[str, Any],
    authority: dict[str, Any],
) -> tuple[str, str]:
    """Resolve attempt references through authenticated GitHub reviewer results.

    A reference is not proof: the configured reviewer must have emitted the
    exact invocation/configuration/result itself at this HEAD. Unsupported
    integrations and unavailable evidence fail closed.
    """
    if "collector_run_id" in authority:
        from hunter_reviewer_collector import load_exhaustion

        try:
            evidence = load_exhaustion(
                repository, token, pr_number, head_sha, pool, authority["collector_run_id"], str(authority.get("type"))
            )
            if evidence.get("reviewer_attempts") != authority.get("reviewer_attempts"):
                return "failure", "EXHAUSTION_UNPROVEN: collector attempts do not match the authority"
            return "success", "trusted exact-head collector results verified"
        except Exception as exc:
            return "failure", f"EXHAUSTION_UNPROVEN: {exc}"
    problem = pre_ready._exhaustion_error(pool, authority, str(authority.get("type")))
    if problem:
        return "failure", problem
    agents = pre_ready.authority_pool_reviewers(pool)
    own = next((a["priority"] for a in agents if a["id"] == authority.get("type")), float("inf"))
    required = [a for a in agents if a["priority"] < own]
    attempts = {a["agent_id"]: a for a in authority.get("reviewer_attempts", [])}
    for agent in required:
        attempt = attempts[str(agent["id"])]
        reference = attempt.get("invocation_reference", "")
        prefix = f"pulls/{pr_number}/reviews/"
        if not isinstance(reference, str) or not reference.startswith(prefix) or not reference[len(prefix) :].isdigit():
            return "failure", "EXHAUSTION_UNPROVEN: expected a PR-bound trusted reviewer result reference"
        try:
            result = request_json(repository, token, "GET", reference)
            if not isinstance(result, dict) or not isinstance(result.get("user"), dict):
                return "failure", "EXHAUSTION_UNPROVEN: malformed trusted result"
            if not reviewer_login(agent) or result["user"].get("login", "").lower() != reviewer_login(agent):
                return "failure", "EXHAUSTION_UNPROVEN: result was not emitted by configured reviewer"
            if result.get("commit_id") != head_sha or result.get("state") != "COMMENTED":
                return "failure", "EXHAUSTION_UNPROVEN: result is stale or not submitted"
            evidence = json.loads(result.get("body", ""))
            expected = {
                "schema": "hunter.reviewer-attempt.v1",
                "head_sha": head_sha,
                "agent_id": agent["id"],
                "priority": agent["priority"],
                "ack_timeout_seconds": agent.get("ack_timeout_seconds"),
                "review_timeout_seconds": agent.get("review_timeout_seconds"),
                "trigger_method": agent.get("trigger_method"),
                "retryable": agent["retryable"],
                "evidence_parser": agent.get("evidence_parser"),
                "retries_per_agent": pool["timeout_policy"]["retries_per_agent"],
                "status": "exhausted",
                "attempt_count": attempt["attempt_count"],
                "failure_class": attempt["failure_class"],
            }
            if (
                not isinstance(evidence, dict)
                or not expected["trigger_method"]
                or not expected["evidence_parser"]
                or any(evidence.get(k) != v for k, v in expected.items())
            ):
                return "failure", "EXHAUSTION_UNPROVEN: trusted invocation/configuration/result mismatch"
            if evidence.get("outcome") not in {"unavailable", "rate_limited", "timed_out", "transport_failure"}:
                return "failure", "EXHAUSTION_UNPROVEN: result does not establish unavailability"
        except Exception as exc:
            return "failure", f"EXHAUSTION_UNPROVEN: {type(exc).__name__}: {exc}"
    return "success", "all higher-priority reviewers have trusted exact-head exhaustion results"


def read_commits_beyond_attestation_floor(
    repository: str,
    token: str,
    floor_sha: str,
    head_sha: str,
) -> tuple[bool, frozenset[str], str | None]:
    """SHAs reachable from head_sha but not from the declared attestation floor.

    Three-dot comparison excludes only commits reachable from the merge base of
    the floor and the head. Any excluded commit is therefore an ancestor of the
    floor, so a candidate cannot steer the comparison into exempting a commit
    written after the authority activated.
    """
    collected: set[str] = set()
    encoded_floor = quote(floor_sha, safe="")
    encoded_head = quote(head_sha, safe="")
    try:
        for page in range(1, COMMIT_PAGE_CAP + 1):
            payload = request_json(
                repository,
                token,
                "GET",
                f"compare/{encoded_floor}...{encoded_head}?per_page=100&page={page}",
            )
            if not isinstance(payload, dict):
                return False, frozenset(), "commit range comparison payload is malformed"
            commits = payload.get("commits")
            if not isinstance(commits, list):
                return False, frozenset(), "commit range comparison payload is malformed"
            collected.update(
                str(commit.get("sha") or "").strip().lower()
                for commit in commits
                if isinstance(commit, dict) and commit.get("sha")
            )
            if len(commits) < 100:
                return True, frozenset(collected), None
        return False, frozenset(), "commit range comparison exceeds the supported proof boundary"
    except transport.GitHubRequestError as exc:
        return False, frozenset(), f"GitHub request error: {exc}"
    except Exception as exc:
        return False, frozenset(), f"unexpected error: {type(exc).__name__}: {exc}"


def _ingress_signer(entry: dict[str, Any]) -> str:
    """GitHub account that wrote the commit.

    Bound to the committer only. A verified signature requires the committer
    email to be a verified email of the signing key's owner, so this login is
    cryptographically bound; the author field carries no such binding.
    """
    committer = entry.get("committer")
    if not isinstance(committer, dict):
        return ""
    return str(committer.get("login") or "").strip().lower()


def verify_code_write_ingress_provenance(
    repository: str,
    token: str,
    head_sha: str,
    pr_number: int | None,
) -> tuple[str, str]:
    """Require positive ingress proof for the whole code-changing range.

    Two channels write this repository, and each has its own positive proof. The
    channel is decided first, by trusted evidence, and only then is the matching
    proof required.

    **Clone-capable writers** prove ingress with a verified commit signature.
    Commit identity fields are caller-supplied through the Contents API and Git
    Data API, so they prove nothing about how a ref was written; a signature is
    computed over the commit object, so it binds the exact SHA and cannot be
    replayed onto another commit, forged as commit metadata, or satisfied by
    hosted CI success. Every commit in the range is checked, so a clone-authored
    tip cannot conceal an API-written ancestor. This path is unchanged.

    **Connector writers** cannot produce that signature at all -- the GitHub
    connector API creates commits server-side, so there is no local key and no
    pre-push boundary to sign at. Requiring one made the authorized connector
    path unusable (Issue #409: PR #408 was blocked as `unsigned` despite being a
    correctly authorized `connector/issue-402-*` candidate). So a candidate proven
    connector-origin is admitted on the connector channel's own evidence instead:
    the exact-head authorization receipt with every claim re-derived from trusted
    repository and pull-request evidence, one authorized writer committing the
    whole range, and the trusted hosted exact-head canonical preflight proof.

    Connector evidence is **never** credited as local pre-push proof. It is a
    different proof of a different channel, and the substitution is one-way:
    connector origin is established only by the trusted re-derivation, so a
    clone-capable writer cannot reach the connector regime by asserting it, and
    an ordinary candidate still needs its signatures.

    Returns a tri-state ``(state, message)`` where state is ``success``,
    ``pending`` or ``failure``. Issue #412: a hosted proof that is still running
    is not a defect in the candidate, and reporting it as ``failure`` published a
    red signal for a candidate that was merely early. Only ``pending`` is
    transient; an invalid, absent, untrusted or wrongly-bound proof stays
    ``failure``.
    """
    if pr_number is None:
        return "failure", "Candidate admission blocked: ingress provenance requires PR-bound commit-range evidence."

    signers, floor_sha, policy_error = load_ingress_provenance_policy()
    if policy_error is not None:
        return "failure", f"Candidate admission blocked: {policy_error}."

    ok, commits, error = read_pr_commits(repository, token, pr_number)
    if not ok:
        return "failure", f"Candidate admission blocked: commit-range ingress evidence is unavailable ({error})."
    if not commits:
        return "failure", "Candidate admission blocked: commit-range ingress evidence is empty."

    range_shas = {str(entry.get("sha") or "").strip().lower() for entry in commits}
    if not all(_is_commit_sha(sha) for sha in range_shas):
        return "failure", "Candidate admission blocked: commit-range ingress evidence carries a malformed commit SHA."
    if head_sha.strip().lower() not in range_shas:
        return "failure", "Candidate admission blocked: exact head is absent from the PR commit range evidence."

    attestation_required = range_shas
    if floor_sha and floor_sha in range_shas:
        ok_floor, beyond_floor, floor_error = read_commits_beyond_attestation_floor(
            repository, token, floor_sha, head_sha
        )
        if not ok_floor:
            return (
                "failure",
                f"Candidate admission blocked: pre-authority range evidence is unavailable ({floor_error}).",
            )
        attestation_required = range_shas & beyond_floor

    connector_enabled, connector_logins, connector_error = load_connector_write_ingress_policy()
    if connector_error is not None:
        return "failure", f"Candidate admission blocked: {connector_error}."

    # Which channel wrote this candidate is decided FIRST, from trusted evidence,
    # because the two channels have different -- and mutually impossible --
    # proofs. Deriving the committer of every commit from the trusted listing
    # rather than from signature results is what makes that possible: a connector
    # write carries no signature, so identity taken from signature results would
    # make connector origin unprovable by construction (Issue #409).
    ok_paths, changed_files, paths_error = read_pr_changed_files(repository, token, pr_number)
    if not ok_paths:
        return "failure", f"Candidate admission blocked: changed-file evidence is unavailable ({paths_error})."
    range_commits = tuple(entry for entry in commits if str(entry.get("sha") or "").strip().lower() in range_shas)
    connector = verify_connector_ingress_authorization(
        repository, token, head_sha, pr_number, changed_files, range_commits
    )
    if not connector.ok:
        if "GitHubUnavailable:" in connector.message:
            return (
                "pending",
                "Candidate admission is waiting: GitHub evidence is temporarily unavailable after bounded retries.",
            )
        return "failure", connector.message

    if connector.origin:
        # Connector-origin: the trusted re-derivation above already proved the
        # writer, capability, namespace, Issue binding, exact base tip, exact
        # changed-path scope, root-of-trust exclusion, receipt validity, grant
        # fingerprint, and absence of same-candidate self-escalation. What
        # remains is the proof no writer on any channel can mint.
        if not connector_enabled:
            return "failure", (
                "Candidate admission blocked: this candidate is connector-origin but the connector write "
                "ingress is not active in trusted default-branch state."
            )
        if connector.writer not in connector_logins:
            return "failure", (
                f"Candidate admission blocked: connector writer {connector.writer!r} is not bound by the "
                "trusted connector grant."
            )
        proof_state, proof_description = read_trusted_upgrade_status(repository, token, head_sha, pr_number)
        if proof_state != "success":
            # A proof that is still running is not an invalid proof (Issue #412).
            return ("pending" if proof_state == "pending" else "failure"), (
                "Candidate admission is waiting: " if proof_state == "pending" else "Candidate admission blocked: "
            ) + (
                "a connector-origin range is admitted on connector evidence rather than a local commit "
                "signature, so it requires trusted hosted exact-head canonical preflight proof "
                f"({proof_description})"
            )
        return "success", (
            f"{connector.message} Connector-origin range admitted on connector evidence plus trusted hosted "
            "exact-head canonical preflight proof; this is not local pre-push proof."
        )

    # Ordinary candidate: the pre-existing verified-signature requirement, unchanged.
    #
    # The connector authenticates as an account that is also a clone-capable
    # signer, so committer login cannot say which channel wrote a commit and
    # demanding disjoint identities would only make the grant unbindable. The
    # channels are separated by evidence instead: while the grant is active a
    # verified signature is no longer sufficient on its own for ANY candidate,
    # and the trusted hosted exact-head proof is additionally required. That
    # proof is minted by the trusted default-branch controller against the exact
    # candidate SHA, so no writer on either channel can produce it.
    authorized_ingress = (signers | connector_logins) if connector_enabled else signers

    for entry in commits:
        sha = str(entry.get("sha") or "").strip().lower()
        if sha not in attestation_required:
            continue
        verification = (entry.get("commit") or {}).get("verification")
        if not isinstance(verification, dict):
            return "failure", f"Candidate admission blocked: commit {sha[:10]} carries no ingress signature evidence."
        reason = str(verification.get("reason") or "unknown")
        if verification.get("verified") is not True or reason != "valid":
            return "failure", (
                f"Candidate admission blocked: commit {sha[:10]} has no verified pre-push ingress "
                f"signature (reason={reason})."
            )
        signer = _ingress_signer(entry)
        if signer not in authorized_ingress:
            return "failure", (
                f"Candidate admission blocked: commit {sha[:10]} was written by unauthorized ingress "
                f"signer {signer or 'unknown'}."
            )

    if connector_enabled and attestation_required:
        proof_state, proof_description = read_trusted_upgrade_status(repository, token, head_sha, pr_number)
        if proof_state != "success":
            # A proof that is still running is not an invalid proof (Issue #412).
            return ("pending" if proof_state == "pending" else "failure"), (
                "Candidate admission is waiting: " if proof_state == "pending" else "Candidate admission blocked: "
            ) + (
                "the connector write ingress is active, so a verified signature alone is not pre-push proof; "
                "this range requires trusted hosted exact-head canonical preflight proof "
                f"({proof_description})"
            )
        return "success", (
            "Verified ingress signatures plus trusted hosted exact-head canonical preflight proof cover "
            "the code-changing commit range."
        )

    return "success", "Verified pre-push ingress signatures cover the code-changing commit range."


def read_head_preflight_mode(repository: str, token: str, head_sha: str) -> tuple[str, str | None]:
    encoded_sha = quote(head_sha, safe="")
    try:
        payload = request_json(
            repository,
            token,
            "GET",
            f"contents/.hunter-preflight-mode?ref={encoded_sha}",
        )
    except transport.GitHubRequestError as exc:
        if exc.status_code == 404:
            return "normal", None
        return "unavailable", f"GitHub request error ({exc.status_code}): {exc}"
    except Exception as exc:
        return "unavailable", f"unexpected error: {type(exc).__name__}: {exc}"

    if isinstance(payload, dict):
        if payload.get("message") == "Not Found":
            return "normal", None
        content = payload.get("content")
        if isinstance(content, str) and content:
            try:
                raw = base64.b64decode(content).decode("utf-8").strip()
            except Exception as exc:
                return "invalid", f"failed to decode base64 mode content: {exc}"
            if raw == "tests-first-red":
                return "tests-first-red", None
            return "invalid", f"unsupported preflight mode content: {raw!r}"
        return "normal", None
    return "unavailable", "non-dict payload for .hunter-preflight-mode"


def read_head_authorization_receipt(repository: str, token: str, head_sha: str) -> tuple[str, Any, str | None]:
    """Read the connector authorization receipt committed at the exact head.

    Returns ``("absent"|"present"|"unavailable", payload, error)``. The receipt is
    candidate-authored content, so it is only ever a declaration to be checked
    against trusted evidence -- never evidence in its own right.
    """
    encoded_sha = quote(head_sha, safe="")
    encoded_path = quote(ingress.AUTHORIZATION_RECEIPT_PATH, safe="/")
    try:
        payload = request_json(repository, token, "GET", f"contents/{encoded_path}?ref={encoded_sha}")
    except transport.GitHubRequestError as exc:
        if exc.status_code == 404:
            return "absent", None, None
        return "unavailable", None, f"GitHub request error ({exc.status_code}): {exc}"
    except Exception as exc:
        return "unavailable", None, f"unexpected error: {type(exc).__name__}: {exc}"

    if not isinstance(payload, dict):
        return "unavailable", None, "non-dict payload for the authorization receipt"
    if payload.get("message") == "Not Found":
        return "absent", None, None
    content = payload.get("content")
    if not isinstance(content, str) or not content:
        return "unavailable", None, "authorization receipt carries no content"
    try:
        raw = base64.b64decode(content).decode("utf-8")
        return "present", json.loads(raw), None
    except Exception as exc:
        return "unavailable", None, f"authorization receipt is undecodable: {type(exc).__name__}: {exc}"


def read_head_code_write_policy(repository: str, token: str, head_sha: str) -> tuple[str, Any, str | None]:
    """Read the candidate head's own copy of the canonical code-write policy.

    Returns ``("absent"|"present"|"unavailable", document, error)``. This is never
    read as authority -- the grant that authorizes a candidate is always the
    default-branch one the controller has checked out. It is read only so the
    controller can see whether a candidate proposes a *wider* grant than the one
    it is being evaluated under, which is the same-pull-request self-escalation
    Issue #405 forbids.
    """
    encoded_sha = quote(head_sha, safe="")
    encoded_path = quote(CODE_WRITE_POLICY_RELATIVE_PATH, safe="/")
    try:
        payload = request_json(repository, token, "GET", f"contents/{encoded_path}?ref={encoded_sha}")
    except transport.GitHubRequestError as exc:
        if exc.status_code == 404:
            return "absent", None, None
        return "unavailable", None, f"GitHub request error ({exc.status_code}): {exc}"
    except Exception as exc:
        return "unavailable", None, f"unexpected error: {type(exc).__name__}: {exc}"

    if not isinstance(payload, dict):
        return "unavailable", None, "non-dict payload for the canonical code-write policy"
    if payload.get("message") == "Not Found":
        return "absent", None, None
    content = payload.get("content")
    if not isinstance(content, str) or not content:
        return "unavailable", None, "canonical code-write policy carries no content"
    try:
        return "present", json.loads(base64.b64decode(content).decode("utf-8")), None
    except Exception as exc:
        return "unavailable", None, f"canonical code-write policy is undecodable: {type(exc).__name__}: {exc}"


def verify_no_same_candidate_self_escalation(
    repository: str,
    token: str,
    head_sha: str,
    trusted: ingress.ConnectorIngressPolicy,
) -> tuple[bool, str]:
    """Refuse a connector candidate that widens the grant it is authorized under.

    A governed pull request is exactly where a wider grant *should* be proposed,
    so this does not forbid the proposal. It forbids the proposal being in force
    for its own candidate: the head's policy is parsed with the same rules as the
    trusted one, and any additional authority it declares blocks admission of a
    candidate that is itself writing through the ingress. The widened grant takes
    effect only once it is independently reviewed, owner-merged, and therefore
    part of the trusted default branch that evaluates the *next* candidate.
    """
    state, document, error = read_head_code_write_policy(repository, token, head_sha)
    if state == "unavailable":
        return False, f"Candidate admission blocked: head code-write policy evidence is unavailable ({error})."
    if state == "absent":
        return False, "Candidate admission blocked: the candidate head carries no canonical code-write policy."

    candidate, parse_error = ingress.parse_policy(document)
    if candidate is None:
        return (
            False,
            f"Candidate admission blocked: the candidate head's code-write policy is unusable ({parse_error}).",
        )

    widening = ingress.grant_widening(trusted, candidate)
    if widening:
        return False, (
            "Candidate admission blocked: a connector candidate may not widen the grant it is authorized "
            "under and rely on it in the same pull request; this head " + "; ".join(widening) + "."
        )
    return True, ""


def read_pr_refs(repository: str, token: str, pr_number: int) -> tuple[bool, str, str, str | None]:
    """Read trusted head/base branch names; PR authorship is not writer proof."""
    try:
        payload = request_json(repository, token, "GET", f"pulls/{pr_number}")
    except Exception as exc:
        return False, "", "", f"{type(exc).__name__}: {exc}"
    if not isinstance(payload, dict):
        return False, "", "", "pull request payload is malformed"
    head_ref = str((payload.get("head") or {}).get("ref") or "").strip()
    base_ref = str((payload.get("base") or {}).get("ref") or "").strip()
    if not head_ref or not base_ref:
        return False, "", "", "pull request payload carries no head/base ref"
    return True, head_ref, base_ref, None


def read_exact_head_push_actor(
    repository: str, token: str, head_sha: str, head_ref: str
) -> tuple[bool, str, str | None]:
    """Authenticate the actor whose push produced the exact candidate head."""

    encoded_sha = quote(head_sha, safe="")
    try:
        payload = request_json(
            repository,
            token,
            "GET",
            f"actions/runs?head_sha={encoded_sha}&event=push&per_page=100",
        )
    except Exception as exc:
        return False, "", f"{type(exc).__name__}: {exc}"
    runs = payload.get("workflow_runs") if isinstance(payload, dict) else None
    if not isinstance(runs, list):
        return False, "", "exact-head push workflow-run evidence is malformed"
    matching = [
        run
        for run in runs
        if isinstance(run, dict)
        and str(run.get("head_sha") or "").strip().lower() == head_sha
        and str(run.get("head_branch") or "").strip() == head_ref
        and str(run.get("name") or "") == PRE_PR_WORKFLOW_NAME
        and str(run.get("path") or "") == PRE_PR_WORKFLOW_PATH
        and str(run.get("event") or "") == "push"
    ]
    if not matching:
        return False, "", "trusted workflow carries no run for the exact-head push"
    latest = max(matching, key=lambda run: int(run.get("id") or 0))
    actor = str((latest.get("actor") or {}).get("login") or "").strip().lower()
    if not actor:
        return False, "", "exact-head push workflow run carries no authenticated actor"
    return True, actor, None


def verify_range_push_provenance(
    repository: str,
    token: str,
    head_sha: str,
    head_ref: str,
    writer: str,
    range_commits: tuple[dict[str, Any], ...],
) -> tuple[bool, str]:
    """Authenticate who published the whole candidate range, not each commit alone.

    Issue #412. Requiring every commit to have been a pushed head in its own
    right made a perfectly valid multi-commit candidate permanently inadmissible:
    a single ``git push`` of two locally validated commits gives the intermediate
    commit no push-event workflow run of its own, so it could never acquire the
    evidence, and the only recovery was to rewind the branch and force-push the
    commits one at a time purely to manufacture evidence. That is an evidence
    model defect, not a property worth preserving.

    The secure range-level replacement rests on what a push actually proves.
    Every commit GitHub lists for this pull request is, by construction, an
    ancestor of the exact head. So an authenticated push of that head *published*
    the entire range: the actor of the head push is accountable for all of it,
    exactly as they would be for a single squashed commit. That is the positive
    proof, and it is strictly per-candidate -- the run must name this exact SHA on
    this exact PR branch, so a push of the same head on another branch, or of
    another head, proves nothing here.

    The negative half is what keeps this from being a relaxation: an ancestor that
    *does* carry its own authenticated push run on this branch must have been
    pushed by the same bound writer. A foreign account that pushed a commit into
    this branch is therefore still refused, even though the bound writer later
    pushed a head above it. The only case whose verdict changes is the one the
    Issue names: an ancestor with no authenticated run at all, which is precisely
    the commit that was stranded by publishing two commits in one operation.
    """

    ok_actor, head_actor, actor_error = read_exact_head_push_actor(repository, token, head_sha, head_ref)
    if not ok_actor:
        return False, (
            f"Candidate admission blocked: authenticated push actor evidence for commit {head_sha[:10]} "
            f"is unavailable ({actor_error})."
        )
    if head_actor != writer:
        return False, (
            f"Candidate admission blocked: connector authorization names writer {writer!r}, but commit "
            f"{head_sha[:10]} was pushed by authenticated actor {head_actor!r}."
        )

    for entry in range_commits:
        sha = str(entry.get("sha") or "").strip().lower()
        if not _is_commit_sha(sha):
            return False, "Candidate admission blocked: connector range carries a malformed commit SHA."
        if sha == head_sha:
            continue
        ok_ancestor, ancestor_actor, _error = read_exact_head_push_actor(repository, token, sha, head_ref)
        if ok_ancestor and ancestor_actor != writer:
            return False, (
                f"Candidate admission blocked: connector authorization names writer {writer!r}, but commit "
                f"{sha[:10]} was pushed by authenticated actor {ancestor_actor!r}."
            )

    return True, (
        f"The exact candidate head {head_sha[:10]} was pushed to {head_ref} by authenticated actor {writer!r}, "
        f"which publishes all {len(range_commits)} commit(s) in the range."
    )


def read_merge_base(repository: str, token: str, base_ref: str, head_sha: str) -> tuple[bool, str, str | None]:
    """The trusted fork point of the candidate from the base branch."""
    encoded_base = quote(base_ref, safe="")
    encoded_head = quote(head_sha, safe="")
    try:
        payload = request_json(repository, token, "GET", f"compare/{encoded_base}...{encoded_head}")
    except Exception as exc:
        return False, "", f"{type(exc).__name__}: {exc}"
    if not isinstance(payload, dict):
        return False, "", "commit comparison payload is malformed"
    merge_base = str((payload.get("merge_base_commit") or {}).get("sha") or "").strip().lower()
    if not _is_commit_sha(merge_base):
        return False, "", "commit comparison carries no usable merge base"
    return True, merge_base, None


def verify_connector_ingress_authorization(
    repository: str,
    token: str,
    head_sha: str,
    pr_number: int,
    changed_files: tuple[PullRequestFile, ...],
    range_commits: tuple[dict[str, Any], ...],
) -> ConnectorAdmission:
    """Re-derive every connector ingress constraint from trusted evidence.

    A signed commit from an allowlisted login proves only that an authorized
    account wrote it -- not that the write ever crossed the governed authorizer.
    So the receipt committed at the exact head is parsed for its claims, and then
    every claim is re-checked against trusted repository and pull-request
    evidence: the branch, the base, the fork point, the changed files, and the
    committer of every commit in the range. Nothing is accepted because the
    receipt says so; the receipt only has to agree with what the trusted evidence
    already shows, and the granted scope is re-evaluated against the trusted file
    list rather than the declared one.

    Since Issue #409 this is also what *establishes* connector origin, and it runs
    before any local-signature requirement. Every commit in the connector range
    must have trusted push-workflow actor evidence for this PR branch, so unsigned
    committer metadata is never the authentication for an ancestor either.
    """

    def blocked(reason: str) -> ConnectorAdmission:
        return ConnectorAdmission(ok=False, origin=False, message=reason)

    policy, policy_error = ingress.load_policy()
    if policy is None:
        return blocked(f"Candidate admission blocked: {policy_error}.")

    ok_refs, head_ref, base_ref, refs_error = read_pr_refs(repository, token, pr_number)
    if not ok_refs:
        return blocked(f"Candidate admission blocked: pull-request ref evidence is unavailable ({refs_error}).")

    in_namespace = policy.in_connector_namespace(head_ref)
    state, payload, receipt_error = read_head_authorization_receipt(repository, token, head_sha)
    if state == "unavailable":
        return blocked(f"Candidate admission blocked: authorization receipt evidence is unavailable ({receipt_error}).")

    # A receipt on an ordinary branch is *this candidate's* claim only if this
    # candidate wrote it. A merged connector contribution leaves its receipt on
    # the default branch, so from PR #411 onward every later candidate inherits
    # that file at its head -- and reading mere presence as a claim refused every
    # ordinary branch for "carrying a receipt outside the connector namespace",
    # over an already-merged Issue #407 receipt that says nothing about it.
    # The relaxation is deliberately confined to the ordinary path: a
    # connector-namespace candidate is unchanged, because every claim in its
    # receipt is already re-derived against this exact range, branch, fork point
    # and grant, so an inherited receipt cannot satisfy it anyway. An ordinary
    # branch that actually writes a receipt is still refused.
    receipt_written_here = any(item.path == ingress.AUTHORIZATION_RECEIPT_PATH for item in changed_files)
    if state == "present" and not in_namespace and not receipt_written_here:
        state = "absent"

    if state == "absent":
        if in_namespace:
            return blocked(
                f"Candidate admission blocked: branch {head_ref} is in the connector namespace "
                f"{policy.branch_namespace} but carries no exact-head authorization receipt."
            )
        # Not a connector candidate at all: the ordinary signed/pre-push regime
        # applies to it unchanged.
        return ConnectorAdmission(ok=True, origin=False, message="")
    if not in_namespace:
        return blocked(
            f"Candidate admission blocked: branch {head_ref} carries a connector authorization receipt "
            f"but is outside the connector namespace {policy.branch_namespace}."
        )
    if not policy.enabled:
        return blocked("Candidate admission blocked: connector write ingress is not enabled.")

    authorization, parse_error = ingress.ConnectorWriteAuthorization.from_document(payload)
    if authorization is None:
        return blocked(f"Candidate admission blocked: {parse_error}.")

    if authorization.target_ref != head_ref:
        return blocked(
            f"Candidate admission blocked: authorization is bound to branch {authorization.target_ref!r}, "
            f"not this candidate's {head_ref!r}."
        )
    if authorization.base_ref != base_ref or base_ref != policy.base_ref:
        return blocked(
            f"Candidate admission blocked: authorization base {authorization.base_ref!r} does not match the "
            f"pull-request base {base_ref!r} authorized as {policy.base_ref!r}."
        )

    branch_issue = policy.issue_for_branch(head_ref)
    if branch_issue is None:
        return blocked(
            f"Candidate admission blocked: branch {head_ref} binds no governing Issue under "
            f"{policy.branch_pattern_template}."
        )
    if authorization.issue != branch_issue:
        return blocked(
            f"Candidate admission blocked: authorization claims Issue #{authorization.issue} but the branch "
            f"binds Issue #{branch_issue}."
        )

    writer = authorization.writer.strip().lower()
    granted = policy.capabilities_for(writer)
    if not granted:
        return blocked(f"Candidate admission blocked: authorization writer {writer or 'unknown'!r} is not granted.")
    if authorization.capability not in granted or policy.capability_scope(authorization.capability) is None:
        return blocked(
            f"Candidate admission blocked: authorization capability {authorization.capability!r} is not "
            f"granted to {writer!r}, which holds {', '.join(sorted(granted))}."
        )

    # PR authorship is static and unsigned committer metadata is caller-chosen, so
    # the writer is authenticated at a push boundary on this exact PR branch --
    # at the range level rather than per commit (Issue #412).
    ok_range, range_message = verify_range_push_provenance(repository, token, head_sha, head_ref, writer, range_commits)
    if not ok_range:
        return blocked(range_message)

    ok_no_escalation, escalation_message = verify_no_same_candidate_self_escalation(repository, token, head_sha, policy)
    if not ok_no_escalation:
        return blocked(escalation_message)

    # The grant version is pinned, not merely named: a receipt minted under any
    # other version of the grant -- an older default-branch one, or one the
    # candidate wrote at its own head -- is stale and admits nothing.
    if authorization.grant_fingerprint != policy.fingerprint:
        return blocked(
            "Candidate admission blocked: authorization was minted under grant "
            f"{authorization.grant_fingerprint[:12] or '(none)'}, but the trusted default-branch grant is "
            f"{policy.fingerprint[:12]}; re-authorize against the current grant."
        )

    # Every commit in the range must be committed by the one authorized writer.
    # Derived from the trusted commit listing rather than from signature results,
    # because a connector write carries no signature: this is what stops another
    # account -- including a clone-capable signer -- from riding along inside a
    # connector-origin range.
    # A commit with no committer login is not "no foreign committer": it is an
    # unidentifiable one, so it names itself unknown and still blocks.
    range_committers = frozenset(_ingress_signer(entry) for entry in range_commits)
    foreign = sorted((committer or "unknown") for committer in range_committers if committer != writer)
    if foreign:
        return blocked(
            "Candidate admission blocked: authorization is bound to writer "
            f"{writer!r} but the range carries commits from {', '.join(foreign)}."
        )

    ok_base, merge_base, base_error = read_merge_base(repository, token, base_ref, head_sha)
    if not ok_base:
        return blocked(f"Candidate admission blocked: base provenance evidence is unavailable ({base_error}).")
    if authorization.base_sha.strip().lower() != merge_base:
        return blocked(
            f"Candidate admission blocked: authorization base {authorization.base_sha[:10]} is not this "
            f"candidate's fork point {merge_base[:10]} from {base_ref}."
        )

    # The governance scopes a candidate may use are re-derived from the trusted
    # manifest for the Issue the *branch* binds, never taken from the receipt. A
    # receipt claiming scopes the owner did not authorize for that Issue therefore
    # disagrees with trusted evidence and fails.
    scope = policy.capability_scope(authorization.capability)
    expected_scopes: tuple[str, ...] = ()
    if scope is not None and scope.requires_issue_authorization:
        authorized_scopes = policy.scopes_authorized_for_issue(branch_issue)
        if authorized_scopes is None:
            return blocked(
                f"Candidate admission blocked: Issue #{branch_issue} carries no owner-authored "
                f"{authorization.capability} authorization on the trusted default branch."
            )
        expected_scopes = tuple(sorted(authorized_scopes))
    if tuple(sorted(authorization.governance_scopes)) != expected_scopes:
        return blocked(
            "Candidate admission blocked: authorization claims governance scope(s) "
            f"{', '.join(sorted(authorization.governance_scopes)) or '(none)'}, but Issue #{branch_issue} is "
            f"authorized for {', '.join(expected_scopes) or '(none)'}."
        )

    # Both governance-evidence artifacts are excluded from the authorized content
    # set for the same reason: their meaning is re-derived from trusted evidence
    # rather than granted by the receipt, and a receipt cannot bind an artifact
    # that is minted after it. Excluding the pre-ready review is not optional --
    # it is outside the connector's allowed paths, so binding it would make every
    # connector candidate carrying a review permanently inadmissible while the
    # review gate refuses every connector candidate without one. Both keep the
    # same transition constraint, so neither can be a rename destination for a
    # protected source.
    EVIDENCE_PATHS = {ingress.AUTHORIZATION_RECEIPT_PATH, pre_ready.REVIEW_RELATIVE_PATH}
    evidence_transitions = tuple(item for item in changed_files if item.path in EVIDENCE_PATHS)
    if any(item.status not in {"added", "modified"} or item.previous_path for item in evidence_transitions):
        return blocked(
            "Candidate admission blocked: a governance evidence path may not be deleted, renamed, or used "
            "as a rename destination."
        )
    trusted_files = tuple(item for item in changed_files if item.path not in EVIDENCE_PATHS)
    trusted_changes = ingress.normalize_changes(
        tuple(
            ingress.ConnectorFileChange(item.status, item.path, item.previous_path, item.blob_sha)
            for item in trusted_files
        )
    )
    if trusted_changes is None:
        return blocked(
            "Candidate admission blocked: changed-file operation/content evidence is malformed or ambiguous."
        )
    trusted_paths = tuple(sorted({path for change in trusted_changes for path in change.affected_paths()}))
    if set(trusted_paths) != {p.strip() for p in authorization.paths}:
        return blocked(
            "Candidate admission blocked: the changed files do not match the authorized path set "
            f"({len(trusted_paths)} changed, {len(authorization.paths)} authorized)."
        )

    if trusted_changes != ingress.normalize_changes(authorization.changes):
        return blocked(
            "Candidate admission blocked: the exact file operations or resulting content do not match this "
            "authorization; re-authorize the exact head."
        )
    scope_error = ingress.check_scope(trusted_paths, policy, capability=authorization.capability, issue=branch_issue)
    if scope_error:
        return blocked(f"Candidate admission blocked: connector candidate {scope_error}.")

    return ConnectorAdmission(
        ok=True,
        origin=True,
        writer=writer,
        message=(
            f"Connector authorization {authorization.authorization_id[:12]} ({authorization.capability}) "
            f"re-derived from trusted evidence for Issue #{branch_issue} under grant {policy.fingerprint[:12]}."
        ),
    )


def _upgrade_status_context(pr_number: int) -> str:
    return f"{PREFLIGHT_UPGRADE_STATUS_PREFIX}{pr_number}"


def is_trusted_upgrade_run(run: Any, head_sha: str) -> bool:
    """Whether ``run`` is the trusted upgrade workflow for exactly this head.

    Every field is matched, never the name alone: a workflow that merely calls
    itself the same thing, a re-dispatch under another event, or a run belonging
    to another head are all rejected. Both the completed-proof path and the
    Issue #417 waiting path resolve eligibility here, so the two cannot drift
    into disagreeing about which runs count.
    """

    return (
        isinstance(run, dict)
        and str(run.get("name") or "") == TRUSTED_UPGRADE_WORKFLOW_NAME
        and str(run.get("path") or "") == TRUSTED_UPGRADE_WORKFLOW_PATH
        and str(run.get("event") or "") == "pull_request_target"
        and str(run.get("head_sha") or "").strip().lower() == head_sha.strip().lower()
    )


def is_trusted_upgrade_run_bound_to(run: Any, head_sha: str, pr_number: int) -> bool:
    """Whether the run additionally reports this exact pull request and head."""

    if not isinstance(run, dict):
        return False
    pull_requests = run.get("pull_requests")
    if not isinstance(pull_requests, list):
        return False
    return any(
        isinstance(pr, dict)
        and int(pr.get("number") or 0) == pr_number
        and str((pr.get("head") or {}).get("sha") or "").strip().lower() == head_sha.strip().lower()
        for pr in pull_requests
    )


def read_active_trusted_upgrade_run(
    repository: str,
    token: str,
    head_sha: str,
    pr_number: int,
) -> tuple[str, str]:
    """Whether an eligible trusted exact-head run is legitimately still running.

    Issue #417. The trusted upgrade status is published by the workflow's final
    job, so for the whole time the proof is being produced there is no status to
    read at all. Reading that absence as "no proof exists" made a candidate red
    for ten minutes while its own required proof was running normally -- a
    recurrence of DFF-014 through a different evidence source.

    The answer is taken from observable run state, never from message text, and
    a run qualifies only if it passes the same identity checks the completed
    proof must pass. Unavailable or malformed evidence fails closed: a candidate
    is never described as merely waiting because this lookup could not tell.
    """

    encoded_sha = quote(head_sha, safe="")
    try:
        payload = request_json(
            repository,
            token,
            "GET",
            f"actions/runs?head_sha={encoded_sha}&event=pull_request_target&per_page=100",
        )
    except Exception as exc:
        return (
            "failure",
            f"Candidate admission blocked: trusted workflow run evidence is unavailable "
            f"({type(exc).__name__}: {exc}).",
        )
    if not isinstance(payload, dict):
        return "failure", "Candidate admission blocked: trusted workflow run evidence is malformed."
    runs = payload.get("workflow_runs")
    if not isinstance(runs, list):
        return "failure", "Candidate admission blocked: trusted workflow_runs payload is malformed."

    eligible = [
        run
        for run in runs
        if is_trusted_upgrade_run(run, head_sha) and is_trusted_upgrade_run_bound_to(run, head_sha, pr_number)
    ]
    if not eligible:
        return "absent", ""
    try:
        latest = max(eligible, key=lambda run: (int(run.get("id")), int(run.get("run_attempt", 1))))
        if int(latest.get("id")) <= 0 or int(latest.get("run_attempt", 1)) <= 0:
            raise ValueError("nonpositive trusted run identity")
    except (TypeError, ValueError, OverflowError):
        return "failure", "Candidate admission blocked: trusted run/attempt identity is malformed."
    if str(latest.get("status") or "") in TRUSTED_RUN_ACTIVE_STATES:
        # A stranded run must not hold admission in WAITING indefinitely.
        # The trusted validation job has a 30-minute timeout; allow 15 more
        # minutes for queue/runner propagation, then fail closed.
        # created_at belongs to the original workflow run, not a rerun.
        # GitHub's run_started_at identifies the current attempt; for a
        # queued rerun with no start timestamp, updated_at is the only
        # attempt-local clock available. Never reuse original created_at.
        attempt = int(latest.get("run_attempt", 1))
        status = str(latest.get("status") or "")
        started_raw = str(latest.get("run_started_at") or "").strip()
        if not started_raw:
            if attempt == 1:
                started_raw = str(latest.get("created_at") or "").strip()
            elif status in {"queued", "requested", "waiting", "pending"}:
                started_raw = str(latest.get("updated_at") or "").strip()
        try:
            started = datetime.fromisoformat(started_raw.replace("Z", "+00:00"))
            if started.tzinfo is None:
                raise ValueError("trusted run timestamp has no timezone")
            age = (datetime.now(UTC) - started.astimezone(UTC)).total_seconds()
        except (ValueError, OverflowError):
            return "failure", "Candidate admission blocked: trusted pending proof timestamp is invalid."
        if age < -60 or age > TRUSTED_PROOF_PENDING_DEADLINE_SECONDS:
            return "failure", "Candidate admission blocked: trusted pending proof exceeded its deadline."
        return "active", TRUSTED_PROOF_WAITING_DESCRIPTION
    return "absent", ""


# #588 extends the existing canonical outcome; transport data never grants proof.
BOUND_OUTCOME_SCHEMA = "hunter.trusted-candidate-outcome/2"
BOUND_INPUT_KEYS = frozenset(
    {
        "repository",
        "pr",
        "head_sha",
        "base_sha",
        "merge_sha",
        "merge_tree",
        "merge_parents",
        "control_sha",
        "content_identity",
        "definition_identity",
        "dependency_identity",
        "toolchain_identity",
        "environment_identity",
        "contract_identity",
        "tested_tree_digest",
        "workflow_definition_identity",
    }
)


def _strict_bound_document(payload: bytes) -> dict[str, Any]:
    def pairs(items: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in items:
            if key in result:
                raise ValueError("duplicate canonical outcome field")
            result[key] = value
        return result

    document = json.loads(
        payload,
        object_pairs_hook=pairs,
        parse_constant=lambda _: (_ for _ in ()).throw(ValueError("non-finite canonical value")),
    )
    if not isinstance(document, dict):
        raise ValueError("canonical outcome must be an object")
    return document


def _live_bound_contract(binding: dict[str, Any], token: str) -> str:
    """Use canonical HGCC identity with the immutable integration's policy bytes."""
    import tempfile

    import hunter_validation_receipt as receipts

    with tempfile.TemporaryDirectory(prefix="hunter-bound-contract-") as directory:
        root = Path(directory)
        for relative in ("docs/CODE_WRITE_POLICY.json", "docs/VALIDATION_STAGE_CONTRACT.json"):
            payload = request_json(
                binding["repository"], token, "GET", f"contents/{relative}?ref={binding['merge_sha']}"
            )
            if (
                not isinstance(payload, dict)
                or payload.get("encoding") != "base64"
                or not isinstance(payload.get("content"), str)
                or not isinstance(payload.get("sha"), str)
            ):
                raise ValueError("immutable contract content evidence unavailable")
            content = base64.b64decode("".join(payload["content"].split()), validate=True)
            if (
                len(content) > 1_048_576
                or hashlib.sha1(b"blob " + str(len(content)).encode() + b"\0" + content).hexdigest() != payload["sha"]
            ):
                raise ValueError("immutable contract blob mismatch")
            target = root / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)
        return receipts.live_contract_identity(root, binding["repository"], token, require_live=True)


def _canonical_digest(document: Any) -> str:
    return hashlib.sha256(
        json.dumps(document, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()
    ).hexdigest()


def bound_inputs_digest(binding: dict[str, Any]) -> str:
    if not isinstance(binding, dict) or set(binding) != BOUND_INPUT_KEYS:
        raise ValueError("canonical validation input fields differ")
    if binding["repository"] != "fafa33/Project-Hunter" or type(binding["pr"]) is not int or binding["pr"] < 1:
        raise ValueError("canonical repository/PR binding")
    for key in ("head_sha", "base_sha", "merge_sha", "merge_tree", "control_sha"):
        if not isinstance(binding[key], str) or re.fullmatch(r"[0-9a-f]{40}", binding[key]) is None:
            raise ValueError("canonical SHA binding")
    if binding["merge_parents"] != [binding["base_sha"], binding["head_sha"]]:
        raise ValueError("canonical ordered merge parents")
    if binding["content_identity"] != "tree:" + binding["merge_tree"]:
        raise ValueError("canonical tested integration tree")
    for key in (
        "definition_identity",
        "dependency_identity",
        "toolchain_identity",
        "environment_identity",
        "contract_identity",
        "tested_tree_digest",
        "workflow_definition_identity",
    ):
        if not isinstance(binding[key], str) or re.fullmatch(r"(?:sha256:)?[0-9a-f]{64}", binding[key]) is None:
            raise ValueError("canonical complete input identity")
    return _canonical_digest(binding)


def capture_bound_pr(repository: str, token: str, pr_number: int, head_sha: str, control_sha: str) -> dict[str, Any]:
    pr = request_json(repository, token, "GET", f"pulls/{pr_number}")
    if (
        not isinstance(pr, dict)
        or pr.get("state") != "open"
        or (pr.get("head") or {}).get("sha") != head_sha
        or (pr.get("head") or {}).get("repo", {}).get("full_name") != repository
        or (pr.get("base") or {}).get("repo", {}).get("full_name") != repository
        or (pr.get("base") or {}).get("ref") != "main"
    ):
        raise ValueError("live canonical PR lineage unavailable or changed")
    base = pr["base"].get("sha")
    merge = pr.get("merge_commit_sha")
    if any(
        not isinstance(value, str) or re.fullmatch(r"[0-9a-f]{40}", value) is None
        for value in (base, merge, head_sha, control_sha)
    ):
        raise ValueError("live canonical HEAD/Base/merge/control unavailable")
    commit = request_json(repository, token, "GET", f"git/commits/{merge}")
    if (
        not isinstance(commit, dict)
        or commit.get("sha") != merge
        or not isinstance(commit.get("parents"), list)
        or len(commit["parents"]) != 2
        or [item.get("sha") for item in commit["parents"] if isinstance(item, dict)] != [base, head_sha]
    ):
        raise ValueError("live test merge has different ordered parents")
    tree = (commit.get("tree") or {}).get("sha")
    if not isinstance(tree, str) or re.fullmatch(r"[0-9a-f]{40}", tree) is None:
        raise ValueError("live test merge tree unavailable")
    current_main = request_json(repository, token, "GET", "git/ref/heads/main")
    if (
        not isinstance(current_main, dict)
        or current_main.get("ref") != "refs/heads/main"
        or not isinstance(current_main.get("object"), dict)
        or current_main["object"].get("type") != "commit"
        or current_main["object"].get("sha") != base
    ):
        raise ValueError("live Main ref differs from bound test merge Base")
    return {
        "repository": repository,
        "pr": pr_number,
        "head_sha": head_sha,
        "base_sha": base,
        "merge_sha": merge,
        "merge_tree": tree,
        "merge_parents": [base, head_sha],
        "control_sha": control_sha,
    }


def complete_bound_inputs(snapshot: dict[str, Any], candidate_root: Path, *, token: str) -> dict[str, Any]:
    """Called in trusted metadata job, never in the candidate execution process."""
    import subprocess

    import hunter_validation_receipt as receipts
    import hunter_validation_reuse as reuse

    if (candidate_root / ".hunter-preflight-mode").exists():
        raise ValueError("tests-first-red is not full-input validation proof")

    def git(*args: str) -> str:
        return subprocess.check_output(("git", "-C", str(candidate_root), *args), text=True).strip()

    if (
        git("rev-parse", "HEAD") != snapshot["merge_sha"]
        or git("rev-parse", "HEAD^{tree}") != snapshot["merge_tree"]
        or git("show", "-s", "--format=%P", "HEAD").split() != snapshot["merge_parents"]
    ):
        raise ValueError("checkout is not the bound test merge")
    identity = receipts.current_identity(candidate_root, snapshot["repository"], token, require_live=True)
    tested, tested_error = reuse.compute_tested_tree_digest(candidate_root, snapshot["merge_sha"])
    workflow, workflow_error = reuse.compute_workflow_definition_identity(candidate_root)
    dependencies, error = reuse.compute_dependency_identity(candidate_root)
    environment, environment_error = reuse.compute_environment_identity(candidate_root)
    if (
        error
        or environment_error
        or tested_error
        or workflow_error
        or dependencies is None
        or environment is None
        or tested is None
        or workflow is None
    ):
        raise ValueError("complete canonical validation identities unavailable")
    binding = {
        **snapshot,
        "content_identity": identity.content,
        "definition_identity": identity.definition,
        "dependency_identity": dependencies,
        "toolchain_identity": identity.toolchain,
        "environment_identity": environment,
        "contract_identity": identity.contract,
        "tested_tree_digest": tested,
        "workflow_definition_identity": workflow,
    }
    bound_inputs_digest(binding)
    return binding


def build_bound_outcome(
    binding: dict[str, Any],
    *,
    run_id: int,
    run_attempt: int,
    job_id: int,
    conclusion: str,
    binding_job_id: int = 1,
    publisher_job_id: int = 2,
    source_proof: dict[str, Any] | None = None,
) -> dict[str, Any]:
    record = {
        "schema": BOUND_OUTCOME_SCHEMA,
        "binding": binding,
        "inputs_sha256": bound_inputs_digest(binding),
        "workflow": TRUSTED_UPGRADE_WORKFLOW_PATH,
        "run_id": run_id,
        "run_attempt": run_attempt,
        "job_id": job_id,
        "binding_job_id": binding_job_id,
        "publisher_job_id": publisher_job_id,
        "conclusion": conclusion,
        "proof_mode": "verified-reuse" if source_proof else "full-execution",
        "source_proof": source_proof,
        "provenance": "github-actions-api",
    }
    verify_bound_outcome(record, expected_binding=binding)
    return record


def verify_bound_outcome(record: Any, *, expected_binding: dict[str, Any]) -> None:
    keys = {
        "schema",
        "binding",
        "inputs_sha256",
        "workflow",
        "run_id",
        "run_attempt",
        "job_id",
        "binding_job_id",
        "publisher_job_id",
        "conclusion",
        "proof_mode",
        "source_proof",
        "provenance",
    }
    if not isinstance(record, dict) or set(record) != keys or record["schema"] != BOUND_OUTCOME_SCHEMA:
        raise ValueError("canonical full-input outcome schema required")
    if (
        record["binding"] != expected_binding
        or bound_inputs_digest(record["binding"]) != record["inputs_sha256"]
        or record["inputs_sha256"] != bound_inputs_digest(expected_binding)
        or record["workflow"] != TRUSTED_UPGRADE_WORKFLOW_PATH
        or record["provenance"] != "github-actions-api"
        or record["conclusion"] not in {"success", "failure", "timeout"}
        or any(
            type(record[k]) is not int or record[k] < 1
            for k in ("run_id", "run_attempt", "job_id", "binding_job_id", "publisher_job_id")
        )
        or len({record["job_id"], record["binding_job_id"], record["publisher_job_id"]}) != 3
    ):
        raise ValueError("canonical outcome identity mismatch")
    source = record["source_proof"]
    if record["proof_mode"] == "full-execution":
        if source is not None:
            raise ValueError("full execution cannot inherit proof")
    elif record["proof_mode"] == "verified-reuse":
        if (
            not isinstance(source, dict)
            or set(source) != {"run_id", "run_attempt", "sha256", "head_sha", "equivalence"}
            or any(type(source[k]) is not int or source[k] < 1 for k in ("run_id", "run_attempt"))
            or not isinstance(source["sha256"], str)
            or re.fullmatch(r"[0-9a-f]{64}", source["sha256"]) is None
            or source["run_id"] == record["run_id"]
            or not isinstance(source["head_sha"], str)
            or re.fullmatch(r"[0-9a-f]{40}", source["head_sha"]) is None
            or (source["equivalence"] is None and source["head_sha"] != expected_binding["head_sha"])
        ):
            raise ValueError("invalid immutable source proof reference")
    else:
        raise ValueError("unknown canonical proof mode")


def _bound_jobs(repository: str, token: str, run_id: int, attempt: int) -> list[dict[str, Any]]:
    payload = request_json(
        repository,
        token,
        "GET",
        f"actions/runs/{run_id}/jobs?per_page=100&filter=all",
        diagnostic_operation="GET canonical outcome job evidence",
    )
    if (
        not isinstance(payload, dict)
        or not isinstance(payload.get("jobs"), list)
        or type(payload.get("total_count")) is not int
        or payload["total_count"] != len(payload["jobs"])
        or payload["total_count"] > 100
    ):
        raise ValueError("canonical job evidence incomplete")
    return [
        job
        for job in payload["jobs"]
        if isinstance(job, dict) and job.get("run_attempt") == attempt and job.get("run_id") == run_id
    ]


def _bound_job(jobs: list[dict[str, Any]], name: str) -> dict[str, Any]:
    matching = [job for job in jobs if job.get("name") == name]
    if len(matching) != 1 or type(matching[0].get("id")) is not int:
        raise ValueError("canonical job identity missing or ambiguous")
    return matching[0]


def load_bound_outcome(
    repository: str,
    token: str,
    *,
    run_id: int,
    attempt: int,
    expected_binding: dict[str, Any] | None,
    allow_reuse: bool = True,
) -> dict[str, Any]:
    """Authenticate the existing trusted workflow's immutable outcome artifact."""
    import io
    import zipfile

    if expected_binding is not None:
        bound_inputs_digest(expected_binding)
    run = request_json(repository, token, "GET", f"actions/runs/{run_id}")
    if (
        not isinstance(run, dict)
        or run.get("id") != run_id
        or run.get("run_attempt") != attempt
        or not is_trusted_upgrade_run(
            run, expected_binding["head_sha"] if expected_binding is not None else str(run.get("head_sha") or "")
        )
        or (
            expected_binding is not None
            and not is_trusted_upgrade_run_bound_to(run, expected_binding["head_sha"], expected_binding["pr"])
        )
        or run.get("status") != "completed"
        or run.get("conclusion") != "success"
    ):
        raise ValueError("canonical full-input workflow unavailable or stale")
    listed = request_json(repository, token, "GET", f"actions/runs/{run_id}/artifacts?per_page=100")
    if (
        not isinstance(listed, dict)
        or not isinstance(listed.get("artifacts"), list)
        or listed.get("total_count") != len(listed["artifacts"])
        or len(listed["artifacts"]) > 100
    ):
        raise ValueError("canonical outcome artifact listing incomplete")
    name = f"hunter-trusted-outcome-{run_id}-{attempt}"
    candidates = [item for item in listed["artifacts"] if isinstance(item, dict) and item.get("name") == name]
    if len(candidates) != 1:
        raise ValueError("canonical outcome artifact missing or ambiguous")
    artifact = candidates[0]
    if (
        artifact.get("expired") is not False
        or type(artifact.get("id")) is not int
        or type(artifact.get("size_in_bytes")) is not int
        or not 0 < artifact["size_in_bytes"] <= 65536
        or not isinstance(artifact.get("workflow_run"), dict)
        or artifact["workflow_run"].get("id") != run_id
    ):
        raise ValueError("canonical outcome artifact provenance")
    archive = transport.request_rest_bytes(
        url=f"https://api.github.com/repos/{repository}/actions/artifacts/{artifact['id']}/zip",
        token=token,
        what="GET canonical outcome artifact",
    )
    if len(archive) > 65536 or artifact.get("digest") != "sha256:" + hashlib.sha256(archive).hexdigest():
        raise ValueError("canonical artifact digest mismatch")
    try:
        with zipfile.ZipFile(io.BytesIO(archive)) as bundle:
            members = bundle.infolist()
            if len(members) != 1 or members[0].filename != "outcome.json" or members[0].file_size > 32768:
                raise ValueError("canonical outcome archive shape")
            record = _strict_bound_document(bundle.read("outcome.json"))
    except (OSError, zipfile.BadZipFile, UnicodeError) as exc:
        raise ValueError("canonical outcome archive unavailable") from exc
    artifact_binding = record.get("binding")
    if not isinstance(artifact_binding, dict):
        raise ValueError("canonical artifact input binding unavailable")
    verify_bound_outcome(record, expected_binding=artifact_binding if expected_binding is None else expected_binding)
    if (
        artifact_binding["repository"] != repository
        or not is_trusted_upgrade_run(run, artifact_binding["head_sha"])
        or not is_trusted_upgrade_run_bound_to(run, artifact_binding["head_sha"], artifact_binding["pr"])
    ):
        raise ValueError("canonical artifact belongs to a different repository/PR/HEAD")
    if record["run_id"] != run_id or record["run_attempt"] != attempt or record["conclusion"] != "success":
        raise ValueError("canonical outcome result/attempt mismatch")
    jobs = _bound_jobs(repository, token, run_id, attempt)
    for key, name in (
        ("binding_job_id", "Capture Canonical Validation Inputs"),
        ("job_id", "Trusted Candidate Preflight Validation"),
        ("publisher_job_id", "Publish Exact-Head Trusted Upgrade Proof"),
    ):
        job = _bound_job(jobs, name)
        if job["id"] != record[key] or job.get("status") != "completed" or job.get("conclusion") != "success":
            raise ValueError("canonical outcome job mismatch")
    validation = _bound_job(jobs, "Trusted Candidate Preflight Validation")
    expected_step = (
        "Verify exact bound source proof"
        if record["proof_mode"] == "verified-reuse"
        else "Execute immutable trusted gate chain against exact candidate"
    )
    steps = validation.get("steps")
    executed = (
        [step for step in steps if isinstance(step, dict) and step.get("name") == expected_step]
        if isinstance(steps, list)
        else []
    )
    if len(executed) != 1 or executed[0].get("conclusion") != "success":
        raise ValueError("canonical proof execution mode is unproven")
    if record["proof_mode"] == "verified-reuse":
        if not allow_reuse:
            raise ValueError("nested proof reuse is forbidden")
        source = record["source_proof"]
        original = load_bound_outcome(
            repository,
            token,
            run_id=source["run_id"],
            attempt=source["run_attempt"],
            expected_binding=None,
            allow_reuse=False,
        )
        if _canonical_digest(original) != source["sha256"] or original["binding"]["head_sha"] != source["head_sha"]:
            raise ValueError("immutable source proof digest mismatch")
        _verify_bound_reuse(record["binding"], original["binding"], source["equivalence"], repository, token)

    return record


def _verify_bound_reuse(
    current: dict[str, Any], source: dict[str, Any], equivalence: Any, repository: str, token: str
) -> None:
    import hunter_validation_reuse as reuse

    changed_lineage = {"head_sha", "merge_sha", "merge_tree", "merge_parents", "content_identity"}
    if any(current[key] != source[key] for key in BOUND_INPUT_KEYS - changed_lineage):
        raise ValueError("complete validation inputs differ from immutable source")
    if current == source:
        if equivalence is not None:
            raise ValueError("same-input proof has unexpected equivalence authority")
        return
    if not isinstance(equivalence, dict):
        raise ValueError("cross-HEAD reuse requires canonical equivalence authority")
    expected = {
        "repository": repository,
        "pr_number": current["pr"],
        "current_head": current["head_sha"],
        "source_proof_head": source["head_sha"],
        "base_sha": current["base_sha"],
        "tested_tree_digest": current["tested_tree_digest"],
        "dependency_identity": current["dependency_identity"],
        "workflow_definition_identity": current["workflow_definition_identity"],
        "toolchain_identity": current["toolchain_identity"],
        "environment_identity": current["environment_identity"],
    }
    if any(equivalence.get(key) != value for key, value in expected.items()):
        raise ValueError("canonical cross-HEAD equivalence binding differs")
    attempt, job, digest, error = reuse._source_proof_bindings(repository, token, source["head_sha"])
    if (
        error
        or equivalence.get("run_attempt") != attempt
        or equivalence.get("job_identity") != str(job)
        or equivalence.get("proof_digest") != digest
    ):
        raise ValueError("canonical source proof authority unavailable or changed")


def _bound_outcome_from_status(
    repository: str,
    token: str,
    head_sha: str,
    pr_number: int,
    status: dict[str, Any],
    *,
    expected_binding: dict[str, Any] | None = None,
    require_live: bool = True,
) -> dict[str, Any]:
    creator = status.get("creator") or {}
    match = re.fullmatch(r"Trusted proof v2; sha256=([0-9a-f]{64})", str(status.get("description") or ""))
    target = urlparse(str(status.get("target_url") or ""))
    prefix = f"/{repository}/actions/runs/"
    if (
        status.get("state") != "success"
        or not isinstance(creator, dict)
        or creator.get("login") != TRUSTED_STATUS_CREATOR
        or creator.get("type") != "Bot"
        or match is None
        or target.scheme != "https"
        or target.netloc != "github.com"
        or not target.path.startswith(prefix)
        or not target.path[len(prefix) :].isdigit()
        or target.params
        or target.query
        or target.fragment
    ):
        raise ValueError("canonical full-input status provenance")
    run_id = int(target.path[len(prefix) :])
    run = request_json(repository, token, "GET", f"actions/runs/{run_id}")
    if not isinstance(run, dict) or type(run.get("run_attempt")) is not int:
        raise ValueError("canonical full-input run attempt unavailable")
    record = load_bound_outcome(
        repository, token, run_id=run_id, attempt=run["run_attempt"], expected_binding=expected_binding
    )
    binding = record["binding"]
    if binding["head_sha"] != head_sha or binding["pr"] != pr_number or _canonical_digest(record) != match.group(1):
        raise ValueError("canonical full-input status digest or target mismatch")
    if require_live:
        live = capture_bound_pr(repository, token, pr_number, head_sha, binding["control_sha"])
        if any(binding[key] != value for key, value in live.items()):
            raise ValueError("live HEAD/Base/test-merge moved after validation")
        if _live_bound_contract(binding, token) != binding["contract_identity"]:
            raise ValueError("live contract moved after validation")
    return record


def read_bound_trusted_outcome(
    repository: str,
    token: str,
    head_sha: str,
    pr_number: int,
    *,
    expected_binding: dict[str, Any] | None = None,
    require_live: bool = True,
) -> dict[str, Any]:
    statuses = request_json(repository, token, "GET", f"commits/{head_sha}/statuses?per_page=100")
    if not isinstance(statuses, list):
        raise ValueError("canonical status list malformed")
    matching = [
        row for row in statuses if isinstance(row, dict) and row.get("context") == _upgrade_status_context(pr_number)
    ]
    if not matching or any(type(row.get("id")) is not int for row in matching):
        raise ValueError("canonical full-input status unavailable")
    latest = max(matching, key=lambda row: row["id"])
    return _bound_outcome_from_status(
        repository, token, head_sha, pr_number, latest, expected_binding=expected_binding, require_live=require_live
    )


def bound_reuse_source(binding: dict[str, Any], candidate_root: Path, token: str) -> dict[str, Any] | None:
    """Existing canonical equivalence is the sole cross-HEAD reuse adjudicator."""
    from dataclasses import asdict

    import hunter_validation_reuse as reuse

    repository = binding["repository"]
    pr = binding["pr"]
    try:
        previous = read_bound_trusted_outcome(repository, token, binding["head_sha"], pr, expected_binding=binding)
        if previous["proof_mode"] == "full-execution":
            return {
                "run_id": previous["run_id"],
                "run_attempt": previous["run_attempt"],
                "sha256": _canonical_digest(previous),
                "head_sha": binding["head_sha"],
                "equivalence": None,
            }
    except (ValueError, transport.GitHubRequestError, transport.GitHubUnavailable):
        pass
    decision = reuse.verify_for_candidate(
        candidate_root,
        repository=repository,
        pr_number=pr,
        current_head=binding["head_sha"],
        base_sha=binding["base_sha"],
        token=token,
    )
    if not decision.equivalent or decision.binding is None:
        return None
    try:
        previous = read_bound_trusted_outcome(
            repository, token, decision.binding.source_proof_head, pr, require_live=False
        )
        equivalence = asdict(decision.binding)
        if previous["proof_mode"] != "full-execution":
            return None
        _verify_bound_reuse(binding, previous["binding"], equivalence, repository, token)
        return {
            "run_id": previous["run_id"],
            "run_attempt": previous["run_attempt"],
            "sha256": _canonical_digest(previous),
            "head_sha": previous["binding"]["head_sha"],
            "equivalence": equivalence,
        }
    except (ValueError, transport.GitHubRequestError, transport.GitHubUnavailable):
        return None


def verify_bound_validation_inputs(binding: dict[str, Any], candidate_root: Path, token: str) -> None:
    snapshot = {
        key: binding[key]
        for key in (
            "repository",
            "pr",
            "head_sha",
            "base_sha",
            "merge_sha",
            "merge_tree",
            "merge_parents",
            "control_sha",
        )
    }
    measured = complete_bound_inputs(snapshot, candidate_root, token=token)
    if measured != binding:
        raise ValueError("validation inputs changed from trusted capture")
    live = capture_bound_pr(binding["repository"], token, binding["pr"], binding["head_sha"], binding["control_sha"])
    if live != snapshot:
        raise ValueError("live validation tuple changed")


def verify_bound_source(binding: dict[str, Any], source: dict[str, Any], token: str) -> None:
    original = load_bound_outcome(
        binding["repository"],
        token,
        run_id=source["run_id"],
        attempt=source["run_attempt"],
        expected_binding=None,
        allow_reuse=False,
    )
    if _canonical_digest(original) != source["sha256"] or original["binding"]["head_sha"] != source["head_sha"]:
        raise ValueError("immutable source proof changed")
    _verify_bound_reuse(binding, original["binding"], source["equivalence"], binding["repository"], token)


def prepare_bound_outcome(
    binding: dict[str, Any],
    token: str,
    *,
    run_id: int,
    attempt: int,
    validation_result: str,
    source: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """The existing producer reads actual GitHub outcomes, never worker claims."""
    repository = binding["repository"]
    bound_inputs_digest(binding)
    run = request_json(repository, token, "GET", f"actions/runs/{run_id}")
    if (
        not isinstance(run, dict)
        or run.get("id") != run_id
        or run.get("run_attempt") != attempt
        or not is_trusted_upgrade_run(run, binding["head_sha"])
        or not is_trusted_upgrade_run_bound_to(run, binding["head_sha"], binding["pr"])
    ):
        raise ValueError("producer run is not the trusted exact candidate")
    required_jobs = (
        "Capture Canonical Validation Inputs",
        "Trusted Candidate Preflight Validation",
        "Publish Exact-Head Trusted Upgrade Proof",
    )
    observed: dict[str, dict[str, Any]] = {}
    for observation in range(5):
        jobs = _bound_jobs(repository, token, run_id, attempt)
        # GitHub can temporarily return only prior-attempt jobs. Missing current
        # evidence permits bounded reads only; duplicates still fail immediately.
        observed = {
            name: _bound_job(jobs, name) for name in required_jobs if any(job.get("name") == name for job in jobs)
        }
        validation = observed.get("Trusted Candidate Preflight Validation", {})
        if (
            len(observed) == len(required_jobs)
            and validation.get("status") == "completed"
            and validation.get("conclusion")
        ):
            break
        if observation == 4:
            raise ValueError("terminal canonical validation job unavailable")
        time.sleep(5)
    capture = observed["Capture Canonical Validation Inputs"]
    publisher = observed["Publish Exact-Head Trusted Upgrade Proof"]
    if capture.get("status") != "completed" or capture.get("conclusion") != "success":
        raise ValueError("trusted capture job did not succeed")
    actual = validation.get("conclusion")
    if (validation_result == "success") != (actual == "success"):
        raise ValueError("reported validation result contradicts GitHub outcome")
    if actual == "success":
        expected_step = (
            "Verify exact bound source proof"
            if source
            else "Execute immutable trusted gate chain against exact candidate"
        )
        steps = validation.get("steps")
        matched = (
            [item for item in steps if isinstance(item, dict) and item.get("name") == expected_step]
            if isinstance(steps, list)
            else []
        )
        if len(matched) != 1 or matched[0].get("conclusion") != "success":
            raise ValueError("canonical validation execution mode is unproven")
        if source is not None:
            verify_bound_source(binding, source, token)
    outcome = "success" if actual == "success" else "timeout" if actual == "timed_out" else "failure"
    return build_bound_outcome(
        binding,
        run_id=run_id,
        run_attempt=attempt,
        job_id=validation["id"],
        binding_job_id=capture["id"],
        publisher_job_id=publisher["id"],
        conclusion=outcome,
        source_proof=source,
    )


def publish_bound_outcome(record: dict[str, Any], token: str) -> None:
    """Publish the same canonical status only after its artifact upload succeeded."""
    binding = record["binding"]
    repository = binding["repository"]
    verify_bound_outcome(record, expected_binding=binding)
    live = capture_bound_pr(repository, token, binding["pr"], binding["head_sha"], binding["control_sha"])
    if any(binding[key] != value for key, value in live.items()):
        raise ValueError("live HEAD/Base/test-merge moved before outcome publication")
    if _live_bound_contract(binding, token) != binding["contract_identity"]:
        raise ValueError("live contract moved before outcome publication")
    if record["source_proof"] is not None:
        verify_bound_source(binding, record["source_proof"], token)
    payload = {
        "context": _upgrade_status_context(binding["pr"]),
        "state": "success" if record["conclusion"] == "success" else "failure",
        "description": "Trusted proof v2; sha256=" + _canonical_digest(record),
        "target_url": f"https://github.com/{repository}/actions/runs/{record['run_id']}",
    }
    # Reads use the shared bounded transport. A status mutation is never blindly
    # retried after an unknown result. The immutable artifact remains available.
    response = transport.request_rest_json(
        url=f"https://api.github.com/repos/{repository}/statuses/{binding['head_sha']}",
        method="POST",
        headers={},
        data=json.dumps(payload).encode(),
        token=token,
        what="POST canonical bound outcome status",
        policy=transport.RetryPolicy(attempts=1),
    )
    if (
        not isinstance(response, dict)
        or type(response.get("id")) is not int
        or any(response.get(key) != value for key, value in payload.items())
    ):
        raise ValueError("canonical outcome status acknowledgement unavailable")


def read_trusted_upgrade_status(
    repository: str,
    token: str,
    head_sha: str,
    pr_number: int,
) -> tuple[str, str]:
    encoded_sha = quote(head_sha, safe="")
    payload = request_json(repository, token, "GET", f"commits/{encoded_sha}/statuses?per_page=100")
    if not isinstance(payload, list):
        return "failure", "Candidate admission blocked: trusted upgrade status evidence is malformed."

    context = _upgrade_status_context(pr_number)
    matching = [
        status for status in payload if isinstance(status, dict) and str(status.get("context") or "") == context
    ]
    if not matching:
        # Issue #417: no status yet is not the same fact as no proof path. The
        # trusted workflow publishes its status last, so an eligible run that is
        # still executing is a dependency wait, and only a genuinely absent run
        # is the missing-proof failure this branch reports.
        active_state, active_description = read_active_trusted_upgrade_run(repository, token, head_sha, pr_number)
        if active_state == "active":
            return "pending", active_description
        if active_state == "failure":
            return "failure", active_description
        return "missing", "Candidate admission blocked: exact-head trusted preflight upgrade status is missing."

    latest = max(matching, key=lambda status: int(status.get("id") or 0))
    state = str(latest.get("state") or "").strip()
    if state == "pending":
        return "pending", "Waiting for exact-head trusted candidate preflight validation."
    if state != "success":
        return "failure", f"Candidate admission blocked: trusted candidate preflight validation={state or 'unknown'}."

    creator = latest.get("creator")
    creator_login = str((creator or {}).get("login") or "").strip().lower()
    creator_type = str((creator or {}).get("type") or "").strip()
    if creator_login != TRUSTED_STATUS_CREATOR or creator_type != "Bot":
        return "failure", "Candidate admission blocked: trusted preflight status has an untrusted publisher."

    target_url = str(latest.get("target_url") or "").strip()
    parsed = urlparse(target_url)
    expected_prefix = f"/{repository}/actions/runs/"
    if parsed.scheme != "https" or parsed.netloc != "github.com" or not parsed.path.startswith(expected_prefix):
        return "failure", "Candidate admission blocked: trusted preflight status has no canonical workflow run."
    run_text = parsed.path.removeprefix(expected_prefix)
    if parsed.params or parsed.query or parsed.fragment or not run_text.isdigit() or "/" in run_text:
        return "failure", "Candidate admission blocked: trusted preflight status workflow target is malformed."
    run_id = int(run_text)
    try:
        run = request_json(repository, token, "GET", f"actions/runs/{run_id}")
    except Exception as exc:
        return (
            "failure",
            f"Candidate admission blocked: trusted workflow run is unavailable ({type(exc).__name__}: {exc}).",
        )
    if not isinstance(run, dict):
        return "failure", "Candidate admission blocked: trusted workflow run evidence is malformed."
    if int(run.get("id") or 0) != run_id or not is_trusted_upgrade_run(run, head_sha):
        return "failure", "Candidate admission blocked: status does not identify the trusted exact-head workflow."
    run_status = str(run.get("status") or "")
    run_conclusion = str(run.get("conclusion") or "")
    if run_status != "completed":
        return "pending", "Waiting for exact-head trusted candidate preflight workflow to complete."
    if run_conclusion != "success":
        return "failure", f"Candidate admission blocked: trusted workflow conclusion={run_conclusion or 'unknown'}."
    if not is_trusted_upgrade_run_bound_to(run, head_sha, pr_number):
        return "failure", "Candidate admission blocked: trusted workflow run is not bound to this exact PR and head."
    if str(latest.get("description") or "").startswith("Trusted proof v2;"):
        try:
            _bound_outcome_from_status(repository, token, head_sha, pr_number, latest)
        except (ValueError, transport.GitHubRequestError, transport.GitHubUnavailable) as exc:
            return "failure", f"Canonical full-input proof unavailable ({type(exc).__name__})."
        return "success", "Canonical full-input trusted candidate validation passed."
    # During the trusted default-branch cutover older status records retain
    # their legacy description. New receipts must match the live attempt/job
    # rather than trusting their status text as proof authority.
    description = str(latest.get("description") or "")
    if description.startswith("Trusted proof "):
        import hashlib

        match = re.fullmatch(
            r"Trusted proof (success|failure|timeout); attempt=([1-9][0-9]*); validation=([1-9][0-9]*); job=([1-9][0-9]*); sha256=([0-9a-f]{64})",
            description,
        )
        if match is None:
            return "failure", "Candidate admission blocked: malformed trusted proof receipt."
        receipt_outcome, attempt_text, validation_text, job_text, digest_prefix = match.groups()
        attempt = int(attempt_text)
        if attempt != int(run.get("run_attempt", 1)):
            return "failure", "Candidate admission blocked: trusted proof receipt uses a stale attempt."
        validation_attempt = int(validation_text)
        if validation_attempt > attempt:
            return "failure", "Candidate admission blocked: trusted validation attempt is in the future."
        try:
            jobs_payload = request_json(repository, token, "GET", f"actions/runs/{run_id}/jobs?per_page=100&filter=all")
        except Exception as exc:
            return "failure", f"Candidate admission blocked: trusted proof job unavailable ({type(exc).__name__})."
        if (
            not isinstance(jobs_payload, dict)
            or not isinstance(jobs_payload.get("jobs"), list)
            or not isinstance(jobs_payload.get("total_count"), int)
            or jobs_payload["total_count"] > 100
        ):
            return "failure", "Candidate admission blocked: trusted proof jobs malformed or incomplete."
        all_validation_jobs = [
            job
            for job in jobs_payload["jobs"]
            if isinstance(job, dict)
            and job.get("name") == "Trusted Candidate Preflight Validation"
            and isinstance(job.get("run_attempt"), int)
            and 0 < job["run_attempt"] <= attempt
        ]
        if not all_validation_jobs or max(job["run_attempt"] for job in all_validation_jobs) != validation_attempt:
            return "failure", "Candidate admission blocked: trusted proof validation attempt is stale."
        jobs = [job for job in all_validation_jobs if job["run_attempt"] == validation_attempt]
        if len(jobs) != 1 or str(jobs[0].get("id")) != job_text or jobs[0].get("run_id") != run_id:
            return "failure", "Candidate admission blocked: trusted proof job identity mismatch."
        job = jobs[0]
        if job.get("status") != "completed" or job.get("conclusion") != "success" or receipt_outcome != "success":
            return "failure", "Candidate admission blocked: trusted proof job outcome mismatch."
        claims = {
            "schema": "hunter.trusted-candidate-outcome/1",
            "repository": repository,
            "pr": pr_number,
            "head_sha": head_sha,
            "workflow": TRUSTED_UPGRADE_WORKFLOW_PATH,
            "run_id": run_id,
            "run_attempt": attempt,
            "validation_attempt": validation_attempt,
            "job_id": int(job_text),
            "conclusion": receipt_outcome,
            "provenance": "github-actions-api",
        }
        actual_digest = hashlib.sha256(json.dumps(claims, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        if actual_digest != digest_prefix:
            return "failure", "Candidate admission blocked: trusted proof receipt digest mismatch."
    return "success", "Exact-head trusted candidate preflight validation passed."


def read_head_pre_ready_review(repository: str, token: str, head_sha: str) -> tuple[str, Any, str | None]:
    """Read the exact-head pre-ready hostile review artifact from trusted evidence."""

    encoded_sha = quote(head_sha, safe="")
    encoded_path = quote(pre_ready.REVIEW_RELATIVE_PATH, safe="/")
    try:
        payload = request_json(repository, token, "GET", f"contents/{encoded_path}?ref={encoded_sha}")
    except transport.GitHubRequestError as exc:
        if exc.status_code == 404:
            return "absent", None, None
        return "unavailable", None, f"GitHub request error: {exc}"
    except Exception as exc:
        return "unavailable", None, f"unexpected error: {type(exc).__name__}: {exc}"
    if not isinstance(payload, dict) or payload.get("encoding") not in (None, "base64"):
        return "unavailable", None, "pre-ready hostile review content evidence is malformed"
    raw = payload.get("content")
    if not isinstance(raw, str):
        return "unavailable", None, "pre-ready hostile review content evidence is malformed"
    try:
        document = json.loads(base64.b64decode(raw).decode("utf-8"))
    except Exception as exc:
        return "invalid", None, f"pre-ready hostile review is not readable JSON ({type(exc).__name__}: {exc})"
    return "present", document, None


#: An ordinary feature branch that names the Issue it implements. The connector
#: namespace has its own binding in the grant; this covers the clone-capable
#: naming the repository actually uses (`issue-412-...`, `claude/issue-409-...`).
_BRANCH_ISSUE = re.compile(r"(?:\A|/)issue-([1-9][0-9]{0,9})(?:-|\Z)")


def issue_for_branch(head_ref: str) -> str | None:
    """The Issue a branch name binds, or None when it binds none."""

    match = _BRANCH_ISSUE.search(head_ref.strip())
    return match.group(1) if match is not None else None


def read_issue_acceptance_criteria(repository: str, token: str, issue_number: str) -> tuple[str, tuple[str, ...], str]:
    """The governing Issue's acceptance criteria, from trusted GitHub evidence.

    Returns ``(state, criteria, error)`` where state is ``present`` (the Issue was
    read; criteria may be empty if it defines none) or ``unavailable``. The Issue
    body is owner-authored and read from the API rather than from the candidate,
    so a candidate cannot supply the criteria it will then be measured against.
    """

    try:
        payload = request_json(repository, token, "GET", f"issues/{quote(issue_number, safe='')}")
    except Exception as exc:
        return "unavailable", (), f"{type(exc).__name__}: {exc}"
    if not isinstance(payload, dict):
        return "unavailable", (), "issue payload is malformed"
    if payload.get("pull_request") is not None:
        return "unavailable", (), f"#{issue_number} is a pull request, not the governing Issue"
    body = payload.get("body")
    if body is None:
        return "present", (), ""
    if not isinstance(body, str):
        return "unavailable", (), "issue body evidence is malformed"
    return "present", pre_ready.parse_issue_acceptance_criteria(body), ""


def valid_current_review_request(
    repository: str,
    token: str,
    pr_number: int,
    head_sha: str,
    document: Any,
) -> tuple[bool, str]:
    """Verify request claims before the trusted collector spends reviewer capacity."""

    # The caller may have read a candidate HEAD before an external writer pushed.
    # Bind the entire verification to the live PR HEAD, not just the caller's SHA.
    try:
        initial = request_json(repository, token, "GET", f"pulls/{pr_number}")
        if not isinstance(initial, dict) or not isinstance(initial.get("head"), dict):
            return False, "exact-head review request initial PR evidence is malformed"
        if str(initial["head"].get("sha") or "").strip() != head_sha:
            return False, "exact-head review request PR head differs from requested head"
    except Exception as exc:
        return False, f"exact-head review request initial PR evidence unavailable ({type(exc).__name__}: {exc})"
    # The document must be committed to this immutable HEAD, never supplied
    # solely by an untrusted caller or a connector's out-of-band metadata.
    state, committed, evidence_error = read_head_pre_ready_review(repository, token, head_sha)
    if state != "present" or committed != document:
        return (
            False,
            f"exact-head review request committed evidence mismatch ({state}: {evidence_error or 'different content'})",
        )
    ok_refs, _head_ref, base_ref, refs_error = read_pr_refs(repository, token, pr_number)
    if not ok_refs:
        return False, f"pull-request ref evidence is unavailable ({refs_error})"
    ok_base, merge_base, base_error = read_merge_base(repository, token, base_ref, head_sha)
    if not ok_base:
        return False, f"base provenance evidence is unavailable ({base_error})"
    ok_files, changed_files, files_error = read_pr_changed_files(repository, token, pr_number)
    if not ok_files:
        return False, f"changed-file evidence is unavailable ({files_error})"
    canonical: list[ingress.ConnectorFileChange] = []
    for item in changed_files:
        status = pre_ready.canonical_status(item.status)
        if status is None:
            return False, f"changed file {item.path!r} carries unrecognised status {item.status!r}"
        canonical.append(
            ingress.ConnectorFileChange(
                status, item.path, item.previous_path if status == "renamed" else "", item.blob_sha
            )
        )
    changes = ingress.normalize_changes(tuple(canonical))
    if changes is None:
        return False, "changed-file operation/content evidence is malformed or ambiguous"
    families, families_error = pre_ready.load_families()
    if families_error:
        return False, families_error
    claims = document.get("claims") if isinstance(document, dict) else None
    issue = str((claims or {}).get("issue") or "").strip().lstrip("#")
    issue_criteria: tuple[str, ...] | None = None
    if issue.isdigit():
        criteria_state, issue_criteria, criteria_error = read_issue_acceptance_criteria(repository, token, issue)
        if criteria_state != "present":
            return False, f"governing Issue #{issue} acceptance-criteria evidence is unavailable ({criteria_error})"
    coverage_scopes, scopes_error = pre_ready.load_coverage_scopes()
    if scopes_error or coverage_scopes is None:
        return False, f"owner coverage authorizations are unavailable ({scopes_error})"
    eligibility_facts = None
    trusted_review_policy = None
    pending_deployment = any(
        isinstance(item, dict) and item.get("verdict") == "pending-deployment"
        for item in (claims or {}).get("acceptance_criteria", [])
    )
    if pending_deployment:
        try:
            # This module executes from the default-branch checkout. Candidate
            # policy fields are never read as authorization, even if present.
            policy = json.loads(pre_ready.CODE_WRITE_POLICY_PATH.read_text(encoding="utf-8"))
            trusted_review_policy = policy["review_progression"]["review_authority"].get(
                "automatic_predeployment_review"
            )
            bound_issue = issue_for_branch(str((initial.get("head") or {}).get("ref") or ""))
            # Issue-agent branches carry an additional binding. Authorized clone
            # writers also use ordinary branches; those remain bound by the
            # trusted dependency's Issue/path selection and ingress provenance.
            if (bound_issue is not None and str(bound_issue) != issue) or not issue_criteria:
                return False, "pre-deployment review requires a genuine branch-bound governing Issue"
            repo = (initial.get("base") or {}).get("repo")
            if (
                not isinstance(repo, dict)
                or repo.get("full_name") != repository
                or type(repo.get("id")) is not int
                or repo["id"] <= 0
                or initial.get("number") != pr_number
                or base_ref != repo.get("default_branch")
                or (claims or {}).get("base_ref") != base_ref
            ):
                return False, "repository identity is unavailable"
            if ((initial.get("head") or {}).get("repo") or {}).get("id") != repo.get("id"):
                return False, "pre-deployment review refuses a foreign head repository"
            preflight_state, _ = read_trusted_upgrade_status(repository, token, head_sha, pr_number)
            ingress_state, _ = verify_code_write_ingress_provenance(repository, token, head_sha, pr_number)
            closed = []
            for stop in (trusted_review_policy or {}).get("stop_work_issues", []):
                if type(stop) is not int or stop <= 0:
                    return False, "malformed trusted STOP-WORK policy"
                evidence = request_json(
                    repository,
                    token,
                    "GET",
                    f"issues/{stop}",
                    diagnostic_operation="GET security STOP-WORK Issue state",
                )
                if (
                    isinstance(evidence, dict)
                    and evidence.get("state") == "closed"
                    and (evidence.get("closed_by") or {}).get("login")
                    == (trusted_review_policy or {}).get("authorized_by")
                ):
                    closed.append(stop)
            eligibility_facts = {
                "repository": repository,
                "pr_number": pr_number,
                "head_sha": head_sha,
                "base_sha": merge_base,
                "issue": issue,
                "preflight_state": preflight_state,
                "ingress_state": ingress_state,
                "closed_stop_work_issues": closed,
            }
        except Exception as exc:
            return False, f"trusted pre-deployment eligibility is unavailable ({type(exc).__name__}: {exc})"
    verdict = pre_ready.verify_review_request(
        document,
        base_sha=merge_base,
        changes=changes,
        families=families,
        issue_criteria=issue_criteria,
        coverage_scopes=coverage_scopes,
        head_sha=head_sha,
        eligibility_facts=eligibility_facts,
        trusted_review_policy=trusted_review_policy,
        trusted_root=pre_ready.ROOT,
    )
    if not (verdict.ok or verdict.state in {pre_ready.SCOPED_STATE, "predeployment-review-eligible"}):
        return False, verdict.reason
    # GitHub PR file listings are mutable. Recheck after validation so a push
    # from a remote/API writer cannot authorize review of a superseded head.
    try:
        current = request_json(repository, token, "GET", f"pulls/{pr_number}")
        if not isinstance(current, dict) or not isinstance(current.get("head"), dict):
            return False, "exact-head review request PR recheck is malformed"
        current_head = str(current["head"].get("sha") or "").strip()
        if current_head != head_sha:
            return False, "exact-head review request PR head changed during verification"
        if pending_deployment and (current.get("base") or {}).get("sha") != (initial.get("base") or {}).get("sha"):
            return False, "pre-deployment review base moved during verification"
    except Exception as exc:
        return False, f"exact-head review request PR recheck unavailable ({type(exc).__name__}: {exc})"
    return True, verdict.reason


def review_orchestration_state(repository: str, token: str, pr_number: int, head_sha: str) -> tuple[str, str]:
    """Read the trusted exact-head orchestration state used by merge readiness."""

    import hunter_review_orchestrator as orchestration

    state, cycle, error = orchestration.read_cycle(repository, token, pr_number, head_sha)
    if state == "present" and cycle is not None:
        detail = f"provider={cycle.provider_id or 'unassigned'} trigger={cycle.trigger_id or 0}"
        if cycle.generation_id:
            detail += f" generation={cycle.generation_id}"
        return cycle.state, detail
    if state == "absent":
        return "WAITING_FOR_REVIEWER", "no trusted exact-head orchestration cycle has been published"
    raise RuntimeError(error or f"invalid review orchestration state: {state}")


def pending_review_authority_state(repository: str, token: str, pr_number: int, head_sha: str) -> tuple[str, str]:
    """Distinguish live exact-head review from missing or terminal authority."""

    cycle_state, detail = review_orchestration_state(repository, token, pr_number, head_sha)
    if cycle_state in {"REVIEW_IN_PROGRESS", "FAILOVER_IN_PROGRESS"}:
        return "pending", f"{cycle_state}: {detail}"
    if cycle_state == "WAITING_FOR_REVIEWER":
        # The privileged reconcile/collector path is asynchronous and is woken by
        # trusted-preflight completion. Absence of a cycle before that dispatch
        # settles is waiting, not failed authority. Merge readiness remains closed
        # until authenticated exact-head authority is actually published.
        return "pending", f"{cycle_state}: {detail}"
    return "failure", f"MISSING_REVIEW_AUTHORITY: {cycle_state}: {detail}"


def verify_pre_ready_hostile_review(
    repository: str,
    token: str,
    head_sha: str,
    pr_number: int | None,
) -> tuple[str, str]:
    """Require a complete base->HEAD hostile review bound to this exact content.

    Issue #412. Admission is what lets a candidate stand as Ready, so this is the
    boundary at which "marking Ready must not be the first time a full hostile
    review runs" is actually enforced: an unreviewed, stale, incomplete, or
    still-contested candidate is not admitted, and the candidate-admission
    controller returns it to Draft.

    Nothing here trusts the review's own account of the candidate. The base and
    the exact change set are re-derived from trusted pull-request evidence, and
    the review has to agree with them; the applicable recurring-defect families
    are re-derived from the trusted changed paths, so a review cannot narrow its
    own applicability; and the acceptance criteria are re-derived from the
    owner-authored governing Issue, so a review cannot measure itself against
    criteria it wrote for itself. Unavailable evidence fails closed rather than
    passing for want of proof.
    """

    if pr_number is None:
        return "failure", "Candidate admission blocked: pre-ready hostile review requires PR-bound range evidence."

    families, families_error = pre_ready.load_families()
    if families_error:
        return "failure", f"Candidate admission blocked: {families_error}."

    ok_refs, head_ref, base_ref, refs_error = read_pr_refs(repository, token, pr_number)
    if not ok_refs:
        return "failure", f"Candidate admission blocked: pull-request ref evidence is unavailable ({refs_error})."
    ok_base, merge_base, base_error = read_merge_base(repository, token, base_ref, head_sha)
    if not ok_base:
        return "failure", f"Candidate admission blocked: base provenance evidence is unavailable ({base_error})."

    ok_files, changed_files, files_error = read_pr_changed_files(repository, token, pr_number)
    if not ok_files:
        return "failure", f"Candidate admission blocked: changed-file evidence is unavailable ({files_error})."
    canonical: list[ingress.ConnectorFileChange] = []
    for item in changed_files:
        status = pre_ready.canonical_status(item.status)
        if status is None:
            return (
                "failure",
                f"Candidate admission blocked: changed file {item.path!r} carries unrecognised status "
                f"{item.status!r}, so the pre-ready hostile review cannot be bound to this candidate.",
            )
        # `previous_path` is meaningful only for a rename. GitHub also reports it
        # for a copy, which canonicalises to an addition, and an addition that
        # carried a source would be rejected as malformed -- a false-positive
        # block on a perfectly ordinary change.
        previous_path = item.previous_path if status == "renamed" else ""
        canonical.append(ingress.ConnectorFileChange(status, item.path, previous_path, item.blob_sha))
    changes = ingress.normalize_changes(tuple(canonical))
    if changes is None:
        return (
            "failure",
            "Candidate admission blocked: changed-file operation/content evidence is malformed or ambiguous, "
            "so the pre-ready hostile review cannot be bound to this candidate.",
        )

    state, document, read_error = read_head_pre_ready_review(repository, token, head_sha)
    review_artifact_changed = any(
        item.path == pre_ready.REVIEW_RELATIVE_PATH and pre_ready.canonical_status(item.status) in {"added", "modified"}
        for item in changed_files
    )
    document_from_committed_artifact = state == "present"
    if state == "unavailable":
        return (
            "failure",
            f"Candidate admission blocked: pre-ready hostile review evidence is unavailable ({read_error}).",
        )
    if state == "invalid":
        return "failure", f"Candidate admission blocked: {read_error}."
    if document_from_committed_artifact and not review_artifact_changed:
        # Review evidence inherited unchanged from the base is historical state,
        # never authority for this candidate. This is independent of Issue number:
        # same-Issue follow-up slices and unbound branch names must not inherit an
        # earlier PR's stale/malformed review outcome either.
        document = None
        document_from_committed_artifact = False

    pool, pool_error = pre_ready.load_reviewer_pool()
    if pool_error or pool is None:
        return "failure", f"Candidate admission blocked: reviewer pool unavailable ({pool_error})."
    coverage_scopes, scopes_error = pre_ready.load_coverage_scopes()
    if scopes_error or coverage_scopes is None:
        return (
            "failure",
            f"Candidate admission blocked: owner coverage authorizations unavailable ({scopes_error}).",
        )
    reviews, reviews_error = read_pr_pool_review_comments(repository, token, pr_number, pool, head_sha)
    if reviews_error:
        return "failure", f"Candidate admission blocked: {reviews_error}"
    latest_by_reviewer: dict[str, dict[str, Any]] = {}
    for r in reviews:
        login = str(r.get("login") or "")
        previous = latest_by_reviewer.get(login)
        if previous is None or (str(r.get("submitted_at") or ""), int(r.get("id") or 0)) > (
            str(previous.get("submitted_at") or ""),
            int(previous.get("id") or 0),
        ):
            latest_by_reviewer[login] = r
    enabled_ids = {str(a["id"]) for a in pre_ready.enabled_pool_reviewers(pool)} | {str(pool["last_resort"])}
    enabled = reviewer_identity_map(pool)
    exact_reviews = [
        r
        for r in latest_by_reviewer.values()
        if r.get("commit_id") == head_sha
        and r.get("state") in {"APPROVED", "COMMENTED"}
        and r.get("agent_id") in enabled_ids
        and (
            enabled.get(str(r.get("login") or "")) == r.get("agent_id")
            or (
                str(r.get("login") or "") == "github-actions[bot]"
                and review_acknowledgement(str(r.get("body") or "")) is not None
            )
        )
        and (
            _substantive_review_body(str(r.get("body") or ""))
            or (
                r.get("agent_id") == "copilot"
                and native_copilot_verdict(str(r.get("body") or ""), int(r.get("inline_comment_count") or 0))
                != "unknown"
            )
        )
    ]
    # An out-of-band structured review avoids a self-referential artifact commit.
    # Only a document emitted by the authenticated exact-head reviewer is eligible.
    for review in exact_reviews:
        try:
            external = json.loads(review["body"])
        except (ValueError, TypeError):
            continue
        if isinstance(external, dict) and external.get("schema") == pre_ready.REVIEW_SCHEMA:
            authority = external.get("authority")
            if not isinstance(authority, dict) or authority.get("type") != review.get("agent_id"):
                return (
                    "failure",
                    "Candidate admission blocked: external review authority differs from its authenticated emitter.",
                )
            document = external
            document_from_committed_artifact = False
            break
    actionable: dict[str, dict[str, Any]] = {}
    for r in reviews:
        if r.get("source_kind") != "issue_comment" and r.get("state") in {"APPROVED", "CHANGES_REQUESTED", "DISMISSED"}:
            login = str(r.get("login") or "")
            if login not in actionable or int(r.get("id") or 0) > int(actionable[login].get("id") or 0):
                actionable[login] = r
    if any(r.get("state") == "CHANGES_REQUESTED" for r in actionable.values()):
        return "failure", "Candidate admission blocked: BLOCKING_FINDINGS: changes requested."

    if isinstance(document, dict) and "review_request" in document:
        request = document["review_request"]
        claims = document.get("claims")
        if (
            not isinstance(request, dict)
            or request.get("schema") != "hunter.review-request.v1"
            or not isinstance(claims, dict)
        ):
            return "failure", "MALFORMED_REVIEW: invalid review request"
        claims_id = pre_ready.review_id(claims)
        if request.get("claims_id") != claims_id or document.get("review_id") != claims_id:
            return "failure", "MALFORMED_REVIEW: request digest mismatch"
        adopted = []
        for observation in exact_reviews:
            ack = review_adoption_acknowledgement(observation, head_sha, claims_id)
            if ack and ack["head_sha"] == head_sha and ack["claims_id"] == claims_id:
                adopted.append((observation, ack))
            if (
                observation.get("agent_id") == "copilot"
                and observation.get("source_kind") == "review"
                and observation.get("trigger_claims_id") == claims_id
                and observation.get("state") == "COMMENTED"
                and native_copilot_verdict(
                    str(observation.get("body") or ""), int(observation.get("inline_comment_count") or 0)
                )
                == "clear"
            ):
                adopted.append(
                    (
                        observation,
                        {
                            "head_sha": head_sha,
                            "claims_id": claims_id,
                            "collector_run_id": observation.get("trigger_collector_run_id"),
                            "verdict": "clear",
                        },
                    )
                )
        if not adopted:
            if pr_number is not None:
                pending_state, pending_detail = pending_review_authority_state(repository, token, pr_number, head_sha)
                if pending_state == "pending":
                    return pending_state, pending_detail
            return "failure", "MISSING_REVIEW_AUTHORITY: no authenticated exact-head adoption of the review request"
        priorities = {str(a["id"]): int(a["priority"]) for a in pre_ready.authority_pool_reviewers(pool)}
        observation, ack = min(adopted, key=lambda item: priorities.get(item[0]["agent_id"], 10**9))
        authority = {
            "type": observation["agent_id"],
            "tool": "authenticated-github-review",
            "head_sha": observation["commit_id"],
            "reviewed_at": observation.get("submitted_at") or "GitHub review observation",
            "artifact": observation.get("html_url") or f"GitHub review {observation['id']}",
        }
        if priorities.get(authority["type"], 10**9) > min(priorities.values()):
            from hunter_reviewer_collector import load_exhaustion

            try:
                authority.update(
                    load_exhaustion(
                        repository, token, pr_number, head_sha, pool, ack.get("collector_run_id"), authority["type"]
                    )
                )
            except Exception as exc:
                return "failure", f"EXHAUSTION_UNPROVEN: {exc}"
        # This is NEW authority from the current reviewer; the historical record is unchanged.
        request_coverage_scope = document.get("coverage_scope") if isinstance(document, dict) else None
        document = pre_ready.document_for(
            claims,
            authority=authority,
            coverage_scope=request_coverage_scope,
        )

    # The Issue the review claims must be the Issue the branch binds, when the
    # branch binds one, so a review cannot be measured against a conveniently
    # chosen Issue instead of the one this candidate implements.
    claimed_issue = str(((document or {}).get("claims") or {}).get("issue") or "").strip().lstrip("#")
    branch_issue = issue_for_branch(head_ref)
    if branch_issue is not None and claimed_issue and claimed_issue != branch_issue:
        return "failure", (
            f"Candidate admission blocked: the pre-ready hostile review claims Issue #{claimed_issue}, but branch "
            f"{head_ref} binds Issue #{branch_issue}."
        )

    issue_criteria: tuple[str, ...] | None = None
    if claimed_issue.isdigit():
        state_criteria, issue_criteria, criteria_error = read_issue_acceptance_criteria(
            repository, token, claimed_issue
        )
        if state_criteria != "present":
            return "failure", (
                f"Candidate admission blocked: governing Issue #{claimed_issue} acceptance-criteria evidence is "
                f"unavailable ({criteria_error})."
            )

    if document is None:
        # A substantive exact-head comment proves that a reviewer looked at this
        # head, but it does not manufacture structured review claims or authority.
        # Authority must come from an authenticated structured review document or
        # an explicit adoption of the candidate's exact review request.
        return (
            "failure",
            "Candidate admission blocked: MISSING_REVIEW_AUTHORITY: no authenticated structured exact-head hostile review authority.",
        )

    resolution_corrections: frozenset[str] | None = None
    if isinstance(document, dict):
        # Issue #467: the commit list is trusted PR evidence and doubles as the
        # resolution-correction scope for a resolved finding: a correction commit
        # must be part of the candidate's own commit range, so a resolution cannot
        # claim a fix that was never made on this candidate.
        ok_commits, commits, commits_error = read_pr_commits(repository, token, pr_number)
        if not ok_commits:
            return (
                "failure",
                f"Candidate admission blocked: pull-request commit-range evidence is unavailable ({commits_error}).",
            )
        commit_ancestry = frozenset(
            str(commit.get("sha") or "")
            for commit in commits
            if isinstance(commit, dict) and str(commit.get("sha") or "").strip()
        )
        findings = ((document or {}).get("claims") or {}).get("findings")
        if findings is not None and any(
            isinstance(item, dict) and item.get("resolution") == "resolved" for item in findings
        ):
            resolution_corrections = commit_ancestry

    verdict = pre_ready.verify_claims(
        document,
        base_sha=merge_base,
        changes=changes,
        families=families,
        issue_criteria=issue_criteria,
        coverage_scopes=coverage_scopes,
        resolution_corrections=resolution_corrections,
        head_sha=head_sha,
    )

    scoped_detail = ""
    if verdict.state == pre_ready.SCOPED_STATE:
        # A bounded correction owes a subset of the Issue's criteria, and is
        # admitted for exactly that subset. Every check below still runs: this
        # relaxes the coverage obligation and nothing else, and it is reported
        # under its own kind so it is never read as Issue completion.
        scoped_detail = verdict.reason
    elif not verdict.ok:
        kind = "STALE_REVIEW" if verdict.state == "stale" else "MALFORMED_REVIEW"
        authority = document.get("authority", {}) if isinstance(document, dict) else {}
        if isinstance(authority, dict):
            exhaustion_kind = pre_ready.exhaustion_failure_kind(pool, authority, str(authority.get("type")))
            if exhaustion_kind:
                kind = exhaustion_kind
        return "failure", f"{kind}: Candidate admission blocked: {verdict.reason}."
    if not exact_reviews:
        return (
            "failure",
            "Candidate admission blocked: MISSING_REVIEW_AUTHORITY: no substantive exact-head hostile review.",
        )
    threads, thread_error = read_unresolved_review_threads(repository, token, pr_number)
    if thread_error or threads:
        return "failure", f"BLOCKING_FINDINGS: {thread_error or 'unresolved review threads'}"
    dispositions_ok, disposition_error = check_reviewer_dispositions()
    if not dispositions_ok:
        return "failure", f"BLOCKING_FINDINGS: {disposition_error}"
    authority = document["authority"]
    if not any(r.get("agent_id") == authority.get("type") for r in exact_reviews):
        return "failure", "Candidate admission blocked: review author does not match structured authority."
    exhaustion_state, exhaustion_detail = verify_trusted_exhaustion(
        repository, token, pr_number, head_sha, pool, authority
    )
    if exhaustion_state != "success":
        return "failure", exhaustion_detail
    claimed_base_ref = str(((document or {}).get("claims") or {}).get("base_ref") or "")
    if claimed_base_ref != base_ref:
        return "failure", (
            f"Candidate admission blocked: the pre-ready hostile review was taken against base branch "
            f"{claimed_base_ref!r}, not this pull request's {base_ref!r}."
        )
    if scoped_detail:
        return "success", f"VALID_SCOPED_CORRECTION: {scoped_detail}"
    kind = "VALID_LAST_RESORT_GUARD" if authority["type"] == pool["last_resort"] else "VALID_AGENT_REVIEW"
    return (
        "success",
        f"{kind}: complete base->HEAD hostile review; substantive exact-head review and structured evidence verified.",
    )


# --- Issue acceptance before merge (owner-registered Issues only) ---------------------------------------------
#
# The registry (`CODE_WRITE_POLICY ... acceptance_requirements`, read from the trusted default branch) only names
# which already-trusted evidence producer must have succeeded at the exact head for a governed Issue. This
# evaluator proves nothing itself: PR prose, branch names, committed claims, reviewer/LLM verdicts, a generic CI
# check and Issue closure are never inputs. A pull request is bound to an Issue only by the trusted changed-file
# evidence matching the registry's governed paths.

ACCEPTANCE_NOT_GOVERNED = "ACCEPTANCE_NOT_GOVERNED"
ACCEPTANCE_PROVEN = "ACCEPTANCE_PROVEN"
ACCEPTANCE_PRODUCTION_ONLY_PENDING = "ACCEPTANCE_PRODUCTION_ONLY_PENDING"
ACCEPTANCE_MISSING = "ACCEPTANCE_MISSING"
ACCEPTANCE_STALE = "ACCEPTANCE_STALE"
ACCEPTANCE_AMBIGUOUS = "ACCEPTANCE_AMBIGUOUS"
ACCEPTANCE_UNRESOLVED = "ACCEPTANCE_UNRESOLVED"


def _utc_instant(value: str) -> datetime | None:
    try:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
    except ValueError:
        return None


def _evidence_status(spec: pre_ready.EvidenceSpec, runs: list[dict[str, Any]] | None, head_sha: str) -> tuple[str, str]:
    """``proven`` / ``missing`` / ``stale`` / ``unavailable`` for one producer at the exact head."""

    if runs is None:
        return "unavailable", f"{spec.id}: producer runs are unavailable"
    ours = [r for r in runs if r.get("path") == spec.workflow and r.get("event") == spec.event]
    exact = [r for r in ours if r.get("head_sha") == head_sha]
    if exact:
        # The LATEST exact-head run decides, whatever its status: an older success must never mask a newer run that is
        # still queued or in progress (or that failed), so completion is required of that latest run itself.
        latest = max(exact, key=lambda r: (int(r.get("run_number", 0)), int(r.get("id", 0))))
        if latest.get("status") != "completed":
            return "missing", f"{spec.id}: the producer's latest run at the exact head has not completed"
        if latest.get("conclusion") == "success":
            return "proven", f"{spec.id}: run {latest.get('id')} succeeded at the exact head"
        return "missing", f"{spec.id}: the producer's latest run at the exact head did not succeed"
    if any(r.get("conclusion") == "success" and r.get("head_sha") != head_sha for r in ours):
        return "stale", f"{spec.id}: evidence exists only for a different head"
    return "missing", f"{spec.id}: no completed producer run at the exact head"


def evaluate_issue_acceptance(
    registry: tuple[pre_ready.AcceptanceRequirement, ...],
    changed_paths: tuple[str, ...],
    head_sha: str,
    *,
    runs_for: Any,
    trust_root_sha256: Any,
    now: datetime,
) -> tuple[str, str]:
    """Pure decision. ``runs_for(spec)`` -> producer runs or None; ``trust_root_sha256(path)`` -> hex or None."""

    from hunter_workflow_state import path_matches_scope_entry

    bound = [
        entry
        for entry in registry
        if any(path_matches_scope_entry(path, g) for path in changed_paths for g in entry.governed_paths)
    ]
    if not bound:
        return "success", f"{ACCEPTANCE_NOT_GOVERNED}: no registered Issue governs this change."
    if len(bound) > 1:
        issues = ", ".join(f"#{e.issue}" for e in sorted(bound, key=lambda e: int(e.issue)))
        return "failure", f"{ACCEPTANCE_AMBIGUOUS}: the change binds more than one governed Issue ({issues})."
    entry = bound[0]
    label = f"Issue #{entry.issue}"
    producers = {spec.workflow for spec in entry.evidence}
    touched = sorted(producers & set(changed_paths))
    if touched:
        return (
            "failure",
            f"{ACCEPTANCE_UNRESOLVED}: {label} evidence producer is modified by this change ({', '.join(touched)}); "
            "it cannot vouch for itself.",
        )

    results = {spec.id: _evidence_status(spec, runs_for(spec), head_sha) for spec in entry.evidence}
    exception = entry.production_only
    deferred_ids: frozenset[str] = exception.deferred_evidence if exception is not None else frozenset()
    unavailable = sorted(i for i, (state, _) in results.items() if state == "unavailable")
    if unavailable:
        return "pending", f"{ACCEPTANCE_UNRESOLVED}: {label} evidence is unavailable ({', '.join(unavailable)})."
    required = {i: r for i, r in results.items() if i not in deferred_ids}
    stale = sorted(i for i, (state, _) in required.items() if state == "stale")
    missing = sorted(i for i, (state, _) in required.items() if state == "missing")
    if stale:
        return "pending", f"{ACCEPTANCE_STALE}: {label} evidence does not match the current head ({', '.join(stale)})."
    if missing:
        return "pending", f"{ACCEPTANCE_MISSING}: {label} required evidence is absent ({', '.join(missing)})."
    outstanding = sorted(entry.unverifiable_criteria - (exception.deferred_criteria if exception else frozenset()))
    if outstanding:
        return (
            "failure",
            f"{ACCEPTANCE_UNRESOLVED}: {label} has {len(outstanding)} criterion/criteria that cannot be verified "
            "mechanically and are not covered by an owner production-only exception.",
        )
    pending_post_merge = sorted(deferred_ids) + sorted(
        entry.unverifiable_criteria & (exception.deferred_criteria if exception else frozenset())
    )
    unproven_deferred = [i for i in deferred_ids if results.get(i, ("missing", ""))[0] != "proven"]
    if exception is None or not (unproven_deferred or entry.unverifiable_criteria):
        return "success", f"{ACCEPTANCE_PROVEN}: {label} required acceptance evidence is valid at the exact head."
    # Production-only exception: every condition must hold, and the result is never "completed acceptance".
    if exception.head_sha != head_sha:
        return "pending", f"{ACCEPTANCE_STALE}: the {label} production-only exception is bound to a different head."
    root_digest = trust_root_sha256(exception.trust_root_path)
    if root_digest is None:
        return "pending", f"{ACCEPTANCE_UNRESOLVED}: the {label} trust root is unavailable."
    if root_digest != exception.trust_root_sha256:
        return "pending", f"{ACCEPTANCE_STALE}: the {label} exception no longer matches the current trust root."
    expires = _utc_instant(exception.expires_at)
    if expires is None or now > expires:
        return "pending", f"{ACCEPTANCE_MISSING}: the {label} production-only exception has expired."
    return (
        "success",
        f"{ACCEPTANCE_PRODUCTION_ONLY_PENDING}: {label} acceptance is NOT complete; owner-authorized "
        f"({exception.authorized_by}) production-only exception, post-merge verification due by "
        f"{exception.expires_at}; outstanding: {', '.join(pending_post_merge) or 'criteria'}.",
    )


def issue_acceptance_state(
    repository: str, token: str, head_sha: str, pr_number: int | None, *, now: datetime | None = None
) -> tuple[str, str]:
    """Live adapter over the trusted default-branch registry and trusted GitHub observations.

    Unregistered change sets cost no network reads and keep the existing behaviour. A malformed registry or an
    unreadable change set fails closed.
    """

    registry, problem = pre_ready.load_acceptance_registry()
    if registry is None:
        return "failure", f"{ACCEPTANCE_UNRESOLVED}: the acceptance registry is unreadable ({problem})."
    if not registry:
        return "success", f"{ACCEPTANCE_NOT_GOVERNED}: no Issue is registered."
    if pr_number is None:
        return "failure", f"{ACCEPTANCE_UNRESOLVED}: acceptance requires pull-request-bound change evidence."
    ok_files, files, files_error = read_pr_changed_files(repository, token, pr_number)
    if not ok_files:
        return "pending", f"{ACCEPTANCE_UNRESOLVED}: changed-file evidence is unavailable ({files_error})."
    paths = tuple(sorted({path for item in files for path in item.affected_paths() if path}))
    ok_refs, head_ref, base_ref, refs_error = read_pr_refs(repository, token, pr_number)
    if not ok_refs:
        return "pending", f"{ACCEPTANCE_UNRESOLVED}: pull-request ref evidence is unavailable ({refs_error})."

    def runs_for(spec: pre_ready.EvidenceSpec) -> list[dict[str, Any]] | None:
        name = quote(Path(spec.workflow).name, safe="")
        collected: dict[int, dict[str, Any]] = {}
        try:
            for query in (f"head_sha={head_sha}", f"branch={quote(head_ref, safe='')}&status=success"):
                payload = request_json(repository, token, "GET", f"actions/workflows/{name}/runs?{query}&per_page=100")
                if not isinstance(payload, dict) or not isinstance(payload.get("workflow_runs"), list):
                    return None
                for run in payload["workflow_runs"]:
                    head_repo = (run.get("head_repository") or {}).get("full_name") if isinstance(run, dict) else None
                    if isinstance(run, dict) and head_repo == repository and isinstance(run.get("id"), int):
                        collected[run["id"]] = run
        except Exception:
            return None
        return list(collected.values())

    def trust_root_sha256(path: str) -> str | None:
        try:
            payload = request_json(repository, token, "GET", f"contents/{quote(path, safe='/')}?ref={quote(base_ref)}")
            if not isinstance(payload, dict) or payload.get("encoding") != "base64":
                return None
            return hashlib.sha256(base64.b64decode(str(payload.get("content") or ""))).hexdigest()
        except Exception:
            return None

    return evaluate_issue_acceptance(
        registry,
        paths,
        head_sha,
        runs_for=runs_for,
        trust_root_sha256=trust_root_sha256,
        now=now or datetime.now(UTC),
    )


def candidate_admission(repository: str, token: str, head_sha: str, pr_number: int | None = None) -> tuple[str, str]:
    touches_protected_preflight = False
    if pr_number is not None:
        try:
            pr_payload = request_json(repository, token, "GET", f"pulls/{pr_number}")
            if not isinstance(pr_payload, dict):
                return "failure", "Candidate admission blocked: PR payload is malformed."
            pr_head_sha = str(((pr_payload.get("head") or {}).get("sha")) or "").strip()
            if not pr_head_sha or pr_head_sha != head_sha:
                return (
                    "failure",
                    f"Candidate admission blocked: PR #{pr_number} current head SHA ({pr_head_sha[:8] if pr_head_sha else 'none'}) "
                    f"differs from evaluation HEAD ({head_sha[:8]}).",
                )
        except Exception as exc:
            return (
                "failure",
                f"Candidate admission blocked: PR head SHA verification failed ({type(exc).__name__}: {exc}).",
            )

        ok, changed_paths, error = read_pr_changed_paths(repository, token, pr_number)
        if not ok:
            return "failure", f"Candidate admission blocked: changed-file evidence is unavailable ({error})."
        # Share the trusted definition classifier with hosted proof-reuse routing.
        from hunter_preflight_reuse_decision import is_trusted_definition_path

        touches_protected_preflight = any(is_trusted_definition_path(path) for path in changed_paths)

    head_mode, mode_error = read_head_preflight_mode(repository, token, head_sha)
    if head_mode == "unavailable":
        return "failure", f"Candidate admission blocked: preflight mode evidence is unavailable ({mode_error})."
    if head_mode == "invalid":
        return "failure", f"Candidate admission blocked: invalid .hunter-preflight-mode content ({mode_error})."
    if head_mode == "tests-first-red":
        return "failure", "Candidate admission blocked: tests-first-red work must remain Draft-only."

    ingress_state, ingress_message = verify_code_write_ingress_provenance(repository, token, head_sha, pr_number)
    if ingress_state != "success":
        return ingress_state, ingress_message

    # DFF-053: unresolved GitHub review threads are authoritative blocking
    # findings regardless of whether the candidate uses the protected trusted
    # preflight path. This check must happen before the protected-preflight
    # success shortcut below; otherwise a green exact-head proof can mask live
    # reviewer findings. Outdated is not resolved -- GitHub's isResolved bit is
    # the lifecycle authority. Evidence unavailability also fails closed.
    if pr_number is not None:
        unresolved_threads, thread_error = read_unresolved_review_threads(repository, token, pr_number)
        if thread_error:
            return "failure", f"BLOCKING_FINDINGS: {thread_error}"
        if unresolved_threads:
            return "failure", f"BLOCKING_FINDINGS: {len(unresolved_threads)} unresolved review thread(s) remain"

    # External LLM review is optional defense-in-depth. Candidate admission is
    # governed by deterministic exact-head provenance/preflight evidence. Review
    # findings remain blockers through canonical dispositions/threads, but
    # provider quota, outage, or absence must never deadlock admission.
    review_state, review_message = verify_pre_ready_hostile_review(repository, token, head_sha, pr_number)
    if review_state != "success":
        blocking_review = review_state == "failure" and (
            "BLOCKING_FINDINGS" in review_message or "MALFORMED_REVIEW" in review_message
        )
        if blocking_review:
            return review_state, review_message

    if pr_number is not None:
        try:
            recheck = request_json(repository, token, "GET", f"pulls/{pr_number}")
            if not isinstance(recheck, dict) or not isinstance(recheck.get("head"), dict):
                return "failure", "Candidate admission blocked: PR payload recheck is malformed."
            recheck_head = str(recheck["head"].get("sha") or "").strip()
            if recheck_head != head_sha:
                return "failure", f"Candidate admission blocked: PR #{pr_number} head changed during validation."
        except Exception as exc:
            return "failure", f"Candidate admission blocked: PR head SHA recheck failed ({type(exc).__name__}: {exc})."

    if touches_protected_preflight:
        if pr_number is None:
            return "failure", "Candidate admission blocked: protected preflight changes require PR-bound proof."
        proof_state, proof_description = read_trusted_upgrade_status(repository, token, head_sha, pr_number)
        if proof_state == "missing":
            return "failure", proof_description
        if pr_number is not None:
            try:
                final_pr = request_json(repository, token, "GET", f"pulls/{pr_number}")
                if not isinstance(final_pr, dict) or not isinstance(final_pr.get("head"), dict):
                    return "failure", "Candidate admission blocked: final PR payload is malformed."
                if str(final_pr["head"].get("sha") or "").strip() != head_sha:
                    return (
                        "failure",
                        f"Candidate admission blocked: PR #{pr_number} head changed during trusted proof validation.",
                    )
            except Exception as exc:
                return (
                    "failure",
                    f"Candidate admission blocked: final PR head recheck failed ({type(exc).__name__}: {exc}).",
                )
        return proof_state, proof_description

    encoded_sha = quote(head_sha, safe="")
    payload = request_json(
        repository,
        token,
        "GET",
        f"actions/runs?head_sha={encoded_sha}&event=push&per_page=100",
    )
    if not isinstance(payload, dict):
        return "failure", "Candidate admission blocked: branch preflight run evidence is malformed."

    workflow_runs = payload.get("workflow_runs")
    if not isinstance(workflow_runs, list):
        return "failure", "Candidate admission blocked: workflow_runs payload is malformed."

    matching = [
        run
        for run in workflow_runs
        if isinstance(run, dict)
        and str(run.get("head_sha") or "") == head_sha
        and str(run.get("name") or "") == PRE_PR_WORKFLOW_NAME
        and str(run.get("path") or "") == PRE_PR_WORKFLOW_PATH
        and str(run.get("event") or "") == "push"
    ]
    if not matching:
        return "failure", "Candidate admission blocked: exact-head branch preflight is missing."

    latest = max(matching, key=lambda run: int(run.get("id") or 0))
    status = str(latest.get("status") or "")
    conclusion = str(latest.get("conclusion") or "")
    if status != "completed":
        return "pending", "Waiting for exact-head branch preflight to complete."
    if conclusion != "success":
        return "failure", f"Candidate admission blocked: exact-head branch preflight={conclusion or 'unknown'}."

    if pr_number is not None:
        try:
            recheck = request_json(repository, token, "GET", f"pulls/{pr_number}")
            if not isinstance(recheck, dict):
                return "failure", "Candidate admission blocked: PR payload recheck is malformed."
            recheck_head = str(((recheck.get("head") or {}).get("sha")) or "").strip()
            if not recheck_head or recheck_head != head_sha:
                return (
                    "failure",
                    f"Candidate admission blocked: PR #{pr_number} head changed during validation "
                    f"({recheck_head[:8] if recheck_head else 'none'} != {head_sha[:8]}).",
                )
        except Exception as exc:
            return "failure", f"Candidate admission blocked: PR head SHA recheck failed ({type(exc).__name__}: {exc})."

    return "success", "Exact-head branch preflight passed before review progression."


class ReconcileHeadChanged(RuntimeError):
    """Trusted reconcile invocation no longer matches the controller's PR head."""


def review(repository: str, token: str, pr_number: int, expected_head: str | None = None) -> int:
    pr = read_mergeability(repository, token, pr_number)
    if pr.get("state") != "open":
        print(f"PR #{pr_number} is not open; no governance status published.")
        return 0

    base_ref = str((pr.get("base") or {}).get("ref") or "").strip()
    if base_ref != "main":
        print(f"PR #{pr_number} targets {base_ref or 'an unavailable base'}; no governance status published.")
        return 0

    head_sha = str((pr.get("head") or {}).get("sha") or "").strip()
    if not head_sha:
        raise RuntimeError(f"PR #{pr_number} head SHA is unavailable")
    if expected_head is not None and (not re.fullmatch(r"[0-9a-f]{40}", expected_head) or head_sha != expected_head):
        raise ReconcileHeadChanged(
            f"PR #{pr_number} head changed during reconcile; expected {expected_head}, got {head_sha}"
        )

    disp_ok, disp_msg = check_reviewer_dispositions()
    if not disp_ok:
        publish(repository, token, head_sha, "failure", f"Blocking governance finding: {disp_msg}")
        return 0

    if pr.get("mergeable") is False:
        publish(
            repository, token, head_sha, "failure", "Blocking governance finding: pull request has merge conflicts."
        )
        return 0
    if pr.get("mergeable") is None:
        publish(repository, token, head_sha, "pending", "Waiting for GitHub to resolve current mergeability.")
        return 0

    admission_state, admission_description = candidate_admission(repository, token, head_sha, pr_number)
    if admission_state != "success":
        status_state = "pending" if admission_state == "pending" else "failure"
        publish(repository, token, head_sha, status_state, admission_description)
        return 0

    publish(
        repository,
        token,
        head_sha,
        "success",
        "Exact-head candidate admission and current merge-state governance checks passed.",
    )
    return 0


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(description="Hunter lightweight governance sanity review")
    result.add_argument("--pr", type=int, required=True)
    result.add_argument("--repository", required=True)
    return result


def main() -> int:
    args = parser().parse_args()
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or ""
    try:
        return review(args.repository, token, args.pr)
    except transport.GitHubUnavailable as exc:
        print(f"Governance review infrastructure unavailable: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"Governance review failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
